"""任务执行 Runner（对齐 T38：提交→队列→Runner 隔离执行）。

- 按任务类型精确调度：api → APITester；ui → UITester；whitebox → WhiteboxTester；orchestrator → Orchestrator 全流程
- 服务生命周期管理：api demo 服务 / ui demo 页面 + ui_service 子进程按需拉起、随任务退出
- 结果写入 DB（Task.status / Report），产物（报告/截图）进对象存储
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent

# 任务类型 → 默认 scope / 策略 / 风险点
_TYPE_PLAN: dict[str, dict] = {
    "api": {"scope": ["api"], "strategy": "正常/异常/边界", "risk_points": ["接口契约", "参数校验"]},
    "ui": {"scope": ["ui"], "strategy": "端到端主链路", "risk_points": ["核心业务链路", "页面可用性"]},
    "whitebox": {"scope": ["whitebox"], "strategy": "增量分析", "risk_points": ["变更影响面", "登录/权限"]},
    "functional": {"scope": ["functional"], "strategy": "业务功能场景 + 接口契约", "risk_points": ["登录鉴权", "商品CRUD"]},
    "security": {"scope": ["security"], "strategy": "安全用例生成 + 鉴权缺口静态扫描", "risk_points": ["越权", "注入", "凭证安全"]},
    "orchestrator": {"scope": ["api", "ui", "whitebox", "functional", "security"], "strategy": "正常/异常/边界 + 变更增量 + 功能评审 + 安全审查",
                     "risk_points": ["核心链路回归", "变更影响面", "需求覆盖度", "鉴权缺口"]},
}


def _wait_ready(url: str, timeout: float = 20.0) -> bool:
    import requests

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if requests.get(url, timeout=2).ok:
                return True
        except Exception:  # noqa: BLE001
            time.sleep(0.4)
    return False


def _start_demo_api() -> subprocess.Popen | None:
    import os

    if os.environ.get("AI_TEST_API_BASE_URL"):
        return None  # 外部被测服务
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "examples.demo_api:app", "--port", "8100", "--log-level", "warning"],
        cwd=str(PROJECT),
        # 与任务 worker 同进程组：队列强杀 worker 时不会留下孤儿服务；
        # _stop 仅在子进程确实是组长时按组清理，避免误杀 worker 自身。
        start_new_session=False,
    )


def _start_demo_ui() -> subprocess.Popen | None:
    return subprocess.Popen(
        [sys.executable, "-m", "http.server", "8080", "--directory", "examples/demo_ui"],
        cwd=str(PROJECT),
        start_new_session=False,
    )


def _start_ui_service() -> subprocess.Popen | None:
    node = Path(PROJECT) / "ui_service"
    if not (node / "node_modules").exists():
        return None
    # 不覆盖 env：继承父进程 PATH（sandbox 下 node 在 PATH 中）
    return subprocess.Popen(
        ["node", "server.js"], cwd=str(node),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=False,
    )


def _stop(proc: subprocess.Popen | None) -> None:
    """按进程组终止被测服务：SIGTERM → 超时 SIGKILL，杜绝 uvicorn 子进程/孤儿残留。"""
    if proc is None:
        return
    import os

    pgid = None
    is_group_leader = False
    try:
        pgid = os.getpgid(proc.pid)
        is_group_leader = pgid == proc.pid
    except Exception:  # noqa: BLE001 进程已退出则无需清理
        pass
    try:
        if pgid is not None and is_group_leader:
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001 SIGTERM 超时 → 强杀服务本身/其独立组
        try:
            if pgid is not None and is_group_leader:
                os.killpg(pgid, signal.SIGKILL)
            else:
                proc.kill()
        except Exception:  # noqa: BLE001
            pass


def run_task(requirement: str, task_type: str, meta: dict | None = None,
             llm_api_key: str | None = None,
             llm_base_url: str | None = None,
             llm_model: str | None = None) -> dict:
    """同步执行一个任务，返回统一结果 dict。被 queue worker 在独立线程中调用。

    用户自填 LLM 配置（前端弹窗传入，不入库，仅本次任务生效）：
    llm_api_key / llm_base_url / llm_model。提供 Key 时走用户额度。"""
    from core.llm import create_llm
    from core.models import TestPlan, TestTask
    from harness.artifacts import ArtifactManager

    meta = meta or {}
    plan_spec = _TYPE_PLAN.get(task_type, _TYPE_PLAN["orchestrator"])

    api_proc = ui_proc = ui_service_proc = None
    try:
        input_snapshot = dict(meta.get("input_snapshot") or {})
        base_url = meta.get("base_url") or input_snapshot.get("base_url") or ""
        spec_path = meta.get("openapi_path") or input_snapshot.get("openapi_path") or ""
        use_demo_api = bool(meta.get("use_demo_api"))
        if task_type in ("api", "orchestrator") and not base_url and not spec_path and not use_demo_api:
            return _blocked_task("未提供 OpenAPI/Base URL，且未显式选择内置 demo；已阻断，避免误打默认地址", task_type)
        if task_type in ("api", "orchestrator") and spec_path and not base_url and not use_demo_api:
            return _blocked_task("已提供 OpenAPI，但未配置环境 Base URL；已阻断，请选择环境或填写被测地址", task_type)
        runtime_headers, runtime_variables = {}, {}
        if task_type in ("api", "orchestrator"):
            resolved = _resolve_task_runtime(meta, base_url)
            if resolved.get("blocked"):
                return _blocked_task(resolved["blocked"], task_type)
            base_url = resolved.get("base_url") or base_url
            runtime_headers = resolved.get("headers") or {}
            runtime_variables = resolved.get("variables") or {}
        if task_type in ("api", "orchestrator") and use_demo_api:
            api_proc = _start_demo_api()
            base_url = base_url or "http://127.0.0.1:8100"
            if api_proc:
                _wait_ready(f"{base_url}/healthz")

        # 仅故障注入验收使用：在被测服务启动后模拟 Agent 卡死，验证队列强杀不留孤儿。
        if os.environ.get("AI_TEST_FAULT_SLEEP"):
            time.sleep(float(os.environ["AI_TEST_FAULT_SLEEP"]))

        if task_type in ("ui", "orchestrator"):
            ui_proc = _start_demo_ui()
            ui_service_proc = _start_ui_service()
            ui_base = meta.get("ui_base_url") or "http://127.0.0.1:8080/index.html"
            meta["ui_base_url"] = ui_base

        task = TestTask(
            requirement=requirement,
            repo_path=meta.get("repo_path") or str(PROJECT / "examples" / "whitebox_demo"),
            base_commit=meta.get("base_commit"),
            target_commit=meta.get("target_commit"),
            meta={
                **meta,
                "base_url": base_url,
                "openapi_path": spec_path,
                "input_snapshot": input_snapshot,
                "auth_headers": runtime_headers,
                "runtime_variables": runtime_variables,
                "ui_base_url": meta.get("ui_base_url"),
            },
        )

        if task_type == "orchestrator":
            from agents.orchestrator import Orchestrator

            task.meta.update({
                "base_url": base_url, "openapi_path": spec_path,
                "environment_id": input_snapshot.get("environment_id"),
                "auth_id": input_snapshot.get("auth_id"),
                "endpoint_keys": input_snapshot.get("endpoint_keys") or meta.get("endpoint_keys") or [],
                "input_snapshot": input_snapshot,
            })
            out = Orchestrator(
                auto_approve=True,
                llm_overrides={"api_key": llm_api_key, "base_url": llm_base_url, "model": llm_model},
            ).run(task)
            return _normalize_orchestrator_out(out, task, meta)
        else:
            llm = create_llm(api_key_override=llm_api_key,
                             base_url_override=llm_base_url, model_override=llm_model)
            artifacts = ArtifactManager(task.task_id)
            plan = TestPlan(scope=plan_spec["scope"], strategy=plan_spec["strategy"],
                            risk_points=plan_spec["risk_points"], scenarios=[], estimates={})
            if task_type == "api":
                from agents.api_tester import APITester

                result = APITester(llm, artifacts).run(task, plan, spec_path=spec_path or None,
                                                       base_url=base_url)
            elif task_type == "ui":
                from agents.ui_tester import UITester

                result = UITester(llm, artifacts).run(task, plan, base_url=meta.get("ui_base_url"))
            elif task_type == "functional":
                from agents.api_tester import parse_openapi
                from agents.functional_reviewer import FunctionalReviewer
                from agents.functional_tester import FunctionalTester
                from core.llm import create_llm

                endpoints = parse_openapi(spec_path or str(PROJECT / "examples" / "openapi_demo.yaml"))
                gen = FunctionalTester(llm, artifacts).run(task, plan)
                review_llm = create_llm(role="review", api_key_override=llm_api_key,
                                        base_url_override=llm_base_url, model_override=llm_model)   # B 模型
                rev = FunctionalReviewer(review_llm, artifacts, generator_llm=llm).run(task, plan, gen["cases"], endpoints)
                result = {"summary": f"{gen['summary']}；{rev['summary']}", "results": [],
                          "cases": gen["cases"], "review": rev, "features": gen.get("features", [])}
            elif task_type == "security":
                from agents.security_tester import SecurityTester

                result = SecurityTester(llm, artifacts).run(task, plan,
                                                            spec_path=spec_path or str(PROJECT / "examples" / "openapi_demo.yaml"))
            else:  # whitebox
                from agents.whitebox_tester import WhiteboxTester

                result = WhiteboxTester(llm, artifacts).run(task, plan)
            return _normalize_tester_out(result, task, meta)
    finally:
        _stop(api_proc)
        _stop(ui_proc)
        _stop(ui_service_proc)


def _resolve_task_runtime(meta: dict, base_url: str) -> dict:
    """按任务项目解析环境/变量/鉴权；不修改或持久化 Task.meta。

    已有 input_snapshot 的重试复用冻结的环境 ID/Base URL；密钥仍按 auth_id
    从服务端当前密文解密，不把凭证写入快照。
    """
    from web.db import SessionLocal
    from web import api_assets, models as m

    snapshot = meta.get("input_snapshot") or {}
    if snapshot:
        base_url = snapshot.get("base_url") or base_url
    db = SessionLocal()
    try:
        project_id = int(meta.get("_project_id") or meta.get("project_id") or 0)
        env_id = int(snapshot.get("environment_id") or meta.get("environment_id") or 0)
        auth_id = int(snapshot.get("auth_id") or meta.get("auth_id") or 0)
        env_row = None
        if env_id:
            env_row = db.get(m.ApiEnvironment, env_id)
            if env_row is None or (project_id and env_row.project_id != project_id):
                return {"blocked": "任务引用的环境不存在或不属于当前项目"}
        elif project_id:
            env_row = db.query(m.ApiEnvironment).filter_by(project_id=project_id, is_default=True).first()
        if env_row and not base_url:
            base_url = env_row.base_url or ""
        if snapshot.get("project_variables") is not None:
            variables = dict(snapshot.get("project_variables") or {})
        elif project_id:
            pools = db.query(m.ApiVariablePool).filter_by(project_id=project_id).all()
            variables = {r.key: r.value for r in pools if not r.environment_id}
        if snapshot.get("variables") is not None:
            variables.update(snapshot["variables"])
        else:
            variables.update(dict((env_row.variables if env_row else {}) or {}))
        try:
            variables = api_assets.resolve_variable_refs(db, project_id, variables)
        except ValueError as exc:
            return {"blocked": f"任务变量引用无效：{exc}"}
        headers = dict((env_row.headers if env_row else {}) or {})
        if auth_id:
            auth = db.get(m.ApiAuthCredential, auth_id)
            if auth is None or (project_id and auth.project_id != project_id):
                return {"blocked": "任务引用的鉴权配置不存在或不属于当前项目"}
            auth_headers = api_assets.resolve_auth_headers(auth, base_url, variables)
            if auth_headers.get("error"):
                return {"blocked": f"鉴权初始化失败：{auth_headers['error']}"}
            headers.update(auth_headers.get("headers") or {})
        return {"base_url": base_url, "headers": headers, "variables": variables}
    finally:
        db.close()


def _blocked_task(message: str, task_type: str) -> dict:
    from web.execution import apply_gate, summarize
    normalized = apply_gate(summarize([{"name": "input_config", "status": "blocked", "error": message}]))
    normalized["summary"] = message
    normalized["detail"] = {"reason_code": "invalid_task_input", "task_type": task_type}
    return normalized


def _task_gate_config(meta: dict | None) -> dict:
    meta = meta or {}
    return ((meta.get("input_snapshot") or {}).get("gate") or meta.get("gate") or {})


def _normalize_tester_out(result: dict, task: TestTask, meta: dict | None = None) -> dict:
    """单线 Tester 结果 → 统一结构（error/timeout 不假绿）。"""
    from web.execution import apply_gate, summarize

    summary = summarize(result.get("results", []))
    display_results = result.get("results", [])
    if result.get("error") and not result.get("results"):
        summary = summarize([], fatal_error=str(result["error"]))
        display_results = summary["results"]
    if summary["execution_status"] == "passed":
        summary["summary"] = result.get("summary") or f"{summary['passed']}/{summary['total']} 通过"
    else:
        summary["summary"] = (
            f"{summary['passed']}/{summary['total']} 通过；"
            f"失败 {summary['failed']}、错误 {summary['error']}、超时 {summary['timeout']}、"
            f"跳过 {summary['skipped']}、阻断 {summary['blocked']}"
        )
    summary["results"] = display_results
    summary["detail"] = {k: v for k, v in result.items() if k not in ("results",)}
    summary["artifacts_dir"] = getattr(task, "artifacts_dir", "") or ""
    return apply_gate(summary, config=_task_gate_config(meta))


def _normalize_orchestrator_out(out: dict, task: TestTask, meta: dict | None = None) -> dict:
    """Orchestrator 结果 → 统一结构，保留按 Agent 分组的同时汇总异常。"""
    from web.execution import apply_gate, summarize

    raw_results = out.get("results", {})
    summary = summarize(raw_results)
    if str(out.get("status", "")).lower() in ("failed", "error", "timeout", "cancelled", "rejected"):
        if summary["execution_status"] == "passed":
            summary = summarize([], fatal_error=f"Orchestrator 终态为 {out.get('status')}",
                                cancelled=str(out.get("status")).lower() in ("timeout", "cancelled"))
    if summary["execution_status"] == "passed" and str(out.get("status", "")).lower() != "done":
        summary["status"] = "failed"
        summary["execution_status"] = "blocked"
    summary["summary"] = (
        f"api/ui/whitebox 共 {summary['passed']}/{summary['total']} 通过；"
        f"失败 {summary['failed']}、错误 {summary['error']}、超时 {summary['timeout']}、"
        f"跳过 {summary['skipped']}、阻断 {summary['blocked']}"
    )
    grouped_results: dict[str, dict] = {}
    for kind, value in raw_results.items():
        if isinstance(value, dict):
            grouped = dict(value)
            grouped["results"] = list(value.get("results") or [])
            grouped_results[str(kind)] = grouped
        else:
            grouped_results[str(kind)] = {"results": [], "value": value}
    for item in summary["results"]:
        if not item.get("synthetic"):
            continue
        kind = str(item.get("agent") or "_runner")
        grouped = grouped_results.setdefault(kind, {"results": []})
        grouped.setdefault("results", []).append(item)
    summary["results"] = grouped_results
    summary["detail"] = {"report": out.get("report", ""), "state": out.get("state", "")}
    summary["artifacts_dir"] = getattr(task, "artifacts_dir", "") or ""
    summary["trace"] = out.get("trace", [])
    summary["approvals"] = out.get("approvals", [])
    return apply_gate(summary, config=_task_gate_config(meta))


def persist_report(db, task_row, normalized: dict, report_type: str) -> None:
    """把执行结果写入 DB：任务状态 + 报告 + 指标。"""
    from sqlalchemy.orm import Session

    from .models import MetricSnapshot, Report

    task_row.status = "done" if normalized["status"] == "done" else "failed"
    task_row.result = normalized
    from datetime import datetime

    task_row.finished_at = datetime.now()

    report = Report(
        task_id=task_row.id,
        report_type=report_type,
        summary=normalized.get("summary", ""),
        passed=normalized.get("passed", 0),
        failed=normalized.get("failed", 0),
        total=normalized.get("total", 0),
        passed_rate=normalized.get("passed_rate", 0.0),
        detail={**(normalized.get("detail") or {}), "gate": normalized.get("gate") or {},
                "execution_status": normalized.get("status"), "result": normalized},
        artifact_paths=[normalized.get("artifacts_dir", "")],
    )
    db.add(report)

    # 指标快照：通过率 + 回归时长（分钟）
    from datetime import datetime as _dt

    if task_row.started_at:
        minutes = max(1, round((_dt.now() - task_row.started_at).total_seconds() / 60, 2))
        db.add(MetricSnapshot(project_id=task_row.project_id, name="回归时长", value=minutes, unit="min", period="task"))
    db.add(MetricSnapshot(project_id=task_row.project_id, name="通过率", value=normalized.get("passed_rate", 0.0), unit="%", period="task"))
    db.flush()
