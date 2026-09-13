"""异步任务队列（T38：任务提交→队列→Runner 隔离执行→状态实时可查）。

- 内存 asyncio 队列 + 后台 worker 线程池（避免阻塞事件循环）
- 任务状态流转：pending → running → done / failed
- 提交接口返回任务 ID，前端轮询状态；也提供同步等待（供测试）
"""
from __future__ import annotations

import asyncio
import threading
import traceback
from datetime import datetime
from typing import Callable

from sqlalchemy.orm import Session

from .db import SessionLocal
from .models import Task

_QUEUE: asyncio.Queue[tuple[int, str | None, str | None, str | None]] | None = None
_WORKER: asyncio.Task | None = None
_executor = None


def _get_executor():
    global _executor
    if _executor is None:
        _executor = __import__("concurrent.futures").futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="task-runner")
    return _executor


def start_worker() -> None:
    """应用启动时调用：创建队列并启动消费循环。"""
    global _QUEUE, _WORKER
    if _WORKER is not None and not _WORKER.done():
        return
    _QUEUE = asyncio.Queue()

    async def _loop():
        assert _QUEUE is not None
        while True:
            task_id, llm_api_key, llm_base_url, llm_model = await _QUEUE.get()
            loop = asyncio.get_running_loop()
            loop.run_in_executor(_get_executor(), _execute_task,
                                 task_id, llm_api_key, llm_base_url, llm_model)

    _WORKER = asyncio.create_task(_loop())


def enqueue(task_row_id: int, llm_api_key: str | None = None,
            llm_base_url: str | None = None, llm_model: str | None = None) -> None:
    """把 DB 中的任务提交进队列（worker 未启动则直接线程执行，保证单测可跑）。
    llm_api_key/base_url/model 为用户自填配置，仅本次执行有效、不入库。"""
    if _QUEUE is None or _WORKER is None or _WORKER.done():
        threading.Thread(target=_execute_task,
                         args=(task_row_id, llm_api_key, llm_base_url, llm_model),
                         daemon=True).start()
        return
    _QUEUE.put_nowait((task_row_id, llm_api_key, llm_base_url, llm_model))


def _execute_task(task_row_id: int, llm_api_key: str | None = None,
                  llm_base_url: str | None = None, llm_model: str | None = None) -> None:
    """独立线程执行：读任务 → runner.run_task → 回写状态/报告/指标/Trace。"""
    from . import runner

    db: Session = SessionLocal()
    trace_id = ""
    worktree_path: str | None = None
    repo_row = None
    try:
        task_row = db.get(Task, task_row_id)
        if task_row is None:
            return
        trace_id = task_row.trace_id or f"task_{task_row.id}"
        task_row.trace_id = trace_id
        task_row.status = "running"
        task_row.started_at = datetime.now()
        db.commit()

        from eval.trace import trace_log

        trace_log(db, trace_id, "queue", "任务进入执行队列", "info", input_=task_row.title)

        meta = dict(task_row.meta or {})

        # ①② 白盒仓库接入：按 repo_id 解析仓库；填了 base/target commit 则建隔离 worktree
        if task_row.repo_id:
            from .git_service import GitRepoError, cleanup_worktree, prepare_worktree
            from .models import Repository

            repo_row = db.get(Repository, task_row.repo_id)
            base_commit = meta.get("base_commit")
            target_commit = meta.get("target_commit")
            if repo_row and base_commit and target_commit:
                try:
                    worktree_path = prepare_worktree(repo_row, task_row.id, str(target_commit))
                    meta["repo_path"] = worktree_path
                    meta["base_commit"] = str(base_commit)
                    meta["target_commit"] = str(target_commit)
                    trace_log(db, trace_id, "runner",
                              f"已在隔离 worktree 准备仓库：{worktree_path}", "info")
                except GitRepoError as e:
                    task_row.status = "failed"
                    task_row.error = f"仓库/worktree 准备失败：{e}"
                    task_row.finished_at = datetime.now()
                    db.commit()
                    return

        normalized = runner.run_task(
            requirement=task_row.requirement or "测试任务",
            task_type=task_row.task_type,
            meta=meta,
            llm_api_key=llm_api_key,
            llm_base_url=llm_base_url,
            llm_model=llm_model,
        )
        runner.persist_report(db, task_row, normalized, report_type=task_row.task_type)
        trace_log(db, trace_id, "runner", f"{task_row.task_type} 执行完成",
                  "info" if normalized["status"] == "done" else "error",
                  output=f"通过 {normalized.get('passed', 0)} / {normalized.get('total', 0)}",
                  latency_ms=0)
        db.commit()
    except Exception as e:  # noqa: BLE001
        db.rollback()
        task_row = db.get(Task, task_row_id)
        if task_row is not None:
            task_row.status = "failed"
            task_row.error = f"{e}\n{traceback.format_exc()[-800:]}"
            task_row.finished_at = datetime.now()
            db.commit()
            try:
                from eval.trace import trace_log

                trace_log(db, trace_id or f"task_{task_row.id}", "runner", "执行失败", "error", output=str(e)[:500])
            except Exception:  # noqa: BLE001
                pass
    finally:
        if worktree_path:
            try:
                from .git_service import cleanup_worktree

                cleanup_worktree(repo_row, worktree_path)
            except Exception:  # noqa: BLE001
                pass
        db.close()
