"""异步任务队列（T38：任务提交→队列→Runner 隔离执行→状态实时可查）。

- 内存 asyncio 队列 + 后台 worker 线程池（避免阻塞事件循环）
- 任务状态流转：pending → running → done / failed
- 提交接口返回任务 ID，前端轮询状态；也提供同步等待（供测试）
"""
from __future__ import annotations

import asyncio
import multiprocessing
import os
import signal
import threading
import traceback
import uuid
from datetime import datetime

from sqlalchemy import update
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
            await loop.run_in_executor(_get_executor(), _execute_with_timeout,
                                       task_id, llm_api_key, llm_base_url, llm_model)

    _WORKER = asyncio.create_task(_loop())


def enqueue(task_row_id: int, llm_api_key: str | None = None,
            llm_base_url: str | None = None, llm_model: str | None = None) -> None:
    """把 DB 中的任务提交进队列（worker 未启动则直接线程执行，保证单测可跑）。
    llm_api_key/base_url/model 为用户自填配置，仅本次执行有效、不入库。"""
    if _QUEUE is None or _WORKER is None or _WORKER.done():
        threading.Thread(target=_execute_with_timeout,
                         args=(task_row_id, llm_api_key, llm_base_url, llm_model),
                         daemon=True).start()
        return
    _QUEUE.put_nowait((task_row_id, llm_api_key, llm_base_url, llm_model))


def _task_timeout(meta: dict | None = None) -> float:
    try:
        return max(1.0, float((meta or {}).get("timeout_seconds")
                              or os.environ.get("AI_TEST_TASK_TIMEOUT", "900")))
    except (TypeError, ValueError):
        return 900.0


def _run_isolated(task_row_id: int, llm_api_key: str | None,
                  llm_base_url: str | None, llm_model: str | None) -> None:
    """子进程入口：任何 Agent/pytest/浏览器卡死都可由父进程按进程组终止。"""
    try:
        _execute_task(task_row_id, llm_api_key, llm_base_url, llm_model)
    except BaseException:
        # 顶层导入/数据库故障不能只留下 multiprocessing 的 stderr。
        traceback.print_exc()
        raise


def _execute_with_timeout(task_row_id: int, llm_api_key: str | None = None,
                         llm_base_url: str | None = None, llm_model: str | None = None) -> None:
    db = SessionLocal()
    try:
        row = db.get(Task, task_row_id)
        timeout = _task_timeout(dict(row.meta or {}) if row else {})
    finally:
        db.close()
    # spawn 避免多线程 Web 进程 fork 后继承 SQLAlchemy 连接池/锁。
    ctx = multiprocessing.get_context("spawn")
    proc = ctx.Process(target=_run_isolated,
                       args=(task_row_id, llm_api_key, llm_base_url, llm_model),
                       name=f"task-run-{task_row_id}", daemon=False)
    proc.start()
    try:
        proc.join(timeout)
        if proc.is_alive():
            _kill_process_tree(proc.pid)
            proc.join(10)
            if proc.is_alive():
                proc.kill()
                proc.join(5)
            _mark_task_timeout(task_row_id, timeout)
        elif proc.exitcode not in (0, None):
            # 子进程被信号杀死且来不及落库时，不能把 running 留给前端。
            _mark_worker_crash(task_row_id, proc.exitcode)
    finally:
        if proc.is_alive():
            _kill_process_tree(proc.pid)
            proc.join(5)
        proc.close()


def _kill_process_tree(pid: int | None) -> None:
    if not pid:
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except Exception:  # noqa: BLE001 非组长/已退出时回退到单进程
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception:  # noqa: BLE001
            pass


def _mark_task_timeout(task_row_id: int, timeout: float) -> None:
    from web.execution import apply_gate, summarize, sanitize_error
    db = SessionLocal()
    try:
        row = db.get(Task, task_row_id)
        if row is None or row.status in ("done", "failed"):
            return
        gate_config = ((row.meta or {}).get("input_snapshot") or {}).get("gate") or (row.meta or {}).get("gate")
        normalized = apply_gate(summarize([], fatal_error=f"任务超过 {timeout:g}s 总时限，已终止进程组",
                                          cancelled=True), config=gate_config)
        normalized["summary"] = f"任务执行超时（>{timeout:g}s），已终止，结果阻断"
        normalized["detail"] = {"reason_code": "task_timeout", "timeout_seconds": timeout}
        generation = int(row.run_generation or 0)
        row = _claim_task_terminal(db, task_row_id, generation, None, normalized,
                                   error=sanitize_error(normalized["summary"]))
        if row is None:
            return
        try:
            from . import runner
            runner.persist_report(db, row, normalized, report_type=row.task_type)
        except Exception:  # noqa: BLE001
            db.rollback()
            row = _claim_task_terminal(db, task_row_id, generation, None, normalized,
                                       error=normalized["summary"])
            if row is None:
                return
        db.commit()
    finally:
        db.close()


def _mark_worker_crash(task_row_id: int, exitcode: int) -> None:
    db = SessionLocal()
    try:
        row = db.get(Task, task_row_id)
        if row is None or row.status in ("done", "failed"):
            return
        from web.execution import apply_gate, summarize
        gate_config = ((row.meta or {}).get("input_snapshot") or {}).get("gate") or (row.meta or {}).get("gate")
        normalized = apply_gate(summarize([], fatal_error=f"任务执行进程异常退出 exit={exitcode}"),
                                config=gate_config)
        normalized["summary"] = f"执行器进程异常退出（{exitcode}），任务阻断"
        generation = int(row.run_generation or 0)
        row = _claim_task_terminal(db, task_row_id, generation, None, normalized,
                                   error=normalized["summary"])
        if row is not None:
            db.commit()
    finally:
        db.close()


def _claim_task_terminal(db: Session, task_id: int, generation: int, owner: str | None,
                         normalized: dict, error: str = "") -> Task | None:
    """只有当前代次/owner 的运行中 worker 能落终态；报告也仅在成功后写。

    owner=None 仅用于父进程在子进程被杀死后的超时/崩溃回收。
    """
    status = "done" if normalized.get("status") == "done" else "failed"
    conditions = [Task.id == task_id, Task.run_generation == generation,
                  Task.status == "running"]
    if owner is not None:
        conditions.append(Task.worker_owner == owner)
    result = db.execute(update(Task).where(*conditions).values(
        status=status, result=normalized, error=error, finished_at=datetime.now()))
    if result.rowcount != 1:
        db.rollback()
        return None
    db.flush()
    db.expire_all()
    return db.get(Task, task_id)


def _execute_task(task_row_id: int, llm_api_key: str | None = None,
                  llm_base_url: str | None = None, llm_model: str | None = None) -> None:
    """子进程内执行：读任务 → runner.run_task → 回写状态/报告/指标/Trace。"""
    from . import runner

    if os.name == "posix":
        try:
            os.setsid()
        except Exception:  # noqa: BLE001
            pass
    db: Session = SessionLocal()
    trace_id = ""
    worktree_path: str | None = None
    repo_row = None
    generation = -1
    owner = uuid.uuid4().hex
    try:
        task_row = db.get(Task, task_row_id)
        if task_row is None:
            return
        generation = int(task_row.run_generation or 0)
        trace_id = task_row.trace_id or f"task_{task_row.id}"
        claimed = db.execute(update(Task).where(
            Task.id == task_row_id,
            Task.run_generation == generation,
            Task.status == "pending",
        ).values(status="running", started_at=datetime.now(), finished_at=None,
                 worker_owner=owner, trace_id=trace_id))
        db.commit()
        if claimed.rowcount != 1:
            # 同代次重复队列消息/旧 worker 不得并发执行或覆盖已有结果。
            return
        db.expire_all()
        task_row = db.get(Task, task_row_id)

        from eval.trace import trace_log

        trace_log(db, trace_id, "queue", "任务进入执行队列", "info", input_=task_row.title)

        meta = dict(task_row.meta or {})
        meta["_project_id"] = task_row.project_id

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
                    from web.execution import apply_gate, summarize
                    normalized = apply_gate(summarize(
                        [], fatal_error=f"仓库/worktree 准备失败：{e}"), config={})
                    task_row = _claim_task_terminal(
                        db, task_row_id, generation, owner, normalized,
                        error=f"仓库/worktree 准备失败：{e}")
                    if task_row is not None:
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
        task_row = _claim_task_terminal(db, task_row_id, generation, owner, normalized)
        if task_row is None:
            return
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
            from web.execution import apply_gate, summarize

            gate_config = ((task_row.meta or {}).get("input_snapshot") or {}).get("gate") or (task_row.meta or {}).get("gate")
            normalized = apply_gate(summarize([], fatal_error=f"Runner 异常: {e}"), config=gate_config)
            normalized["summary"] = f"执行器异常，任务阻断：{type(e).__name__}"
            normalized["detail"] = {"exception": type(e).__name__}
            task_row = _claim_task_terminal(
                db, task_row_id, generation, owner, normalized,
                error=f"{e}\n{traceback.format_exc()[-800:]}")
            if task_row is None:
                return
            try:
                runner.persist_report(db, task_row, normalized, report_type=task_row.task_type)
            except Exception:  # noqa: BLE001 报告落库失败不能掩盖原始异常
                db.rollback()
                task_row = _claim_task_terminal(
                    db, task_row_id, generation, owner, normalized, error=str(e)[:2000])
                if task_row is None:
                    return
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
