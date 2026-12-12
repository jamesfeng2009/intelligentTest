"""UI 编排与双引擎路由（UI 用例 / UI 套件 / 运行触发 / codegen 录制导入）。

- 结构化步骤模型：ui_cases.steps 为 JSON 数组，动作/断言/定位器类型见 web/uiengine.py
- 可视化编排前端：/ui-cases、/ui-suite（纯静态页面，本路由提供数据与运行）
- 步骤→脚本翻译：定位器/动作/断言翻译在 web/uiengine.py（离线可测）；
  执行时把结构化 steps 发给 ui_service 的 /api/ui/run_steps（Playwright / Selenium 双引擎）
- 运行证据：ui_service 返回每步截图/视频路径，本路由转存到对象存储后写入 asset_runs
- ui_service 地址读 AI_TEST_UI_SERVICE_URL（缺省 http://127.0.0.1:8399）；
  不可达时 run 接口返回 degraded 提示并落一条 degraded 运行记录，不抛 500
"""
from __future__ import annotations

import copy
import json
import logging
import math
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from .. import api_assets, models as m
from ..db import get_session
from ..storage import create_storage
from .. import uiengine
logger = logging.getLogger(__name__)

from ..execution import (CiWriteFenceLost, enforce_ci_asset_write,
                         ensure_strict_json_evidence, evaluate_gate,
                         parse_quality_options, parse_run_metadata)
from .auth import get_current_user, require_role

router = APIRouter()

UI_SERVICE_URL = os.environ.get("AI_TEST_UI_SERVICE_URL", "http://127.0.0.1:8399").rstrip("/")
_storage = create_storage()


# ---------------------------------------------------------------- 工具

def _case_content(c: m.UiCase) -> dict:
    return {"name": c.name, "description": c.description, "engine": c.engine,
            "browser": c.browser, "steps": c.steps or [], "variables": c.variables or {},
            "tags": c.tags or [], "critical": bool(c.critical),
            "requirement_ids": c.requirement_ids or [], "element_ids": c.element_ids or [],
            "api_setup_case_ids": c.api_setup_case_ids or [],
            "suite_id": c.suite_id, "source": c.source or {}}


def _hash_case(c: m.UiCase) -> str:
    return api_assets.content_hash(_case_content(c))


def _assert_version(c: m.UiCase, expected: Any) -> None:
    api_assets.assert_expected_version(c, expected)


def _case_snapshot(c: m.UiCase, *, redact: bool = False) -> dict:
    data = {**_case_content(c), "status": c.status, "version": c.version,
            "content_hash": c.content_hash, "review": c.review or {}}
    if redact:
        data["steps"] = api_assets.redact_evidence(data["steps"])
        data["variables"] = api_assets.sanitize_variables(data.get("variables") or {})
    return data


def _record_revision(db: Session, c: m.UiCase, before: dict, note: str, user: str) -> None:
    import difflib
    after = _case_snapshot(c, redact=True)
    before = api_assets.redact_evidence(before)
    if isinstance(before.get("variables"), dict):
        before["variables"] = api_assets.sanitize_variables(before["variables"])
    before_raw = json.dumps(before, ensure_ascii=False, sort_keys=True, indent=2, default=str).splitlines()
    after_raw = json.dumps(after, ensure_ascii=False, sort_keys=True, indent=2, default=str).splitlines()
    diff = "\n".join(difflib.unified_diff(before_raw, after_raw,
                                          fromfile=f"v{before.get('version', 0)}",
                                          tofile=f"v{c.version}", lineterm=""))[:20000]
    db.add(m.UiCaseRevision(case_id=c.id, version=c.version, before=before, after=after,
                             diff=diff, change_note=note[:500], changed_by=user))


def _review_enabled(c: m.UiCase) -> bool:
    review = c.review or {}
    return c.status == "enabled" and review.get("decision") == "approved" and \
        bool(review.get("reviewed_by")) and review.get("content_hash") == c.content_hash


def _case_dict(c: m.UiCase) -> dict:
    return {
        "id": c.id, "project_id": c.project_id, "suite_id": c.suite_id,
        "name": c.name, "description": c.description, "engine": c.engine,
        "browser": c.browser, "steps": api_assets.redact_evidence(c.steps or []),
        "variables": api_assets.sanitize_variables(c.variables or {}),
        "status": c.status, "tags": c.tags or [], "created_by": c.created_by,
        "version": int(c.version or 1), "content_hash": c.content_hash or "",
        "review": c.review or {}, "source": c.source or {}, "critical": bool(c.critical),
        "requirement_ids": c.requirement_ids or [], "element_ids": c.element_ids or [],
        "api_setup_case_ids": c.api_setup_case_ids or [],
        "reviewed": _review_enabled(c),
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }


def _suite_dict(s: m.UiSuite) -> dict:
    return {
        "id": s.id, "project_id": s.project_id, "name": s.name,
        "description": s.description, "case_ids": s.case_ids or [],
        "variables": api_assets.sanitize_variables(s.variables or {}),
        "pre_fail_skip": bool(s.pre_fail_skip),
        "engine": s.engine,
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
    }


async def _post_ui(path: str, payload: dict, timeout: float = 150.0) -> dict:
    """调用 ui_service；不可达时返回 degraded 结构（不抛异常）。"""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=2.0)) as cli:
            r = await cli.post(UI_SERVICE_URL + path, json=payload)
            try:
                return r.json()
            except Exception:  # noqa: BLE001
                return {"status": "error", "error": f"ui_service 返回非 JSON: {r.text[:200]}"}
    except Exception as e:  # noqa: BLE001  连接拒绝/超时/DNS 都走降级
        return {
            "status": "degraded", "degraded": True,
            "error": f"UI 执行服务不可达（{UI_SERVICE_URL}）：{type(e).__name__}: {e}",
        }


def _ingest_evidence(db: Session, project_id: int, step_results: list[dict],
                     run_id: int | None = None) -> None:
    """转存截图/视频/GIF 并登记 RunArtifact，改写为可下载 /storage 链接。"""
    for st in step_results or []:
        for key in ("screenshot", "video", "gif", "trace"):
            p = st.get(key)
            if not isinstance(p, str) or not p:
                continue
            if p.startswith("/storage/"):
                storage_path = p[len("/storage/"):]
                data = None
            elif os.path.isfile(p):
                try:
                    if Path(p).stat().st_size > 50 * 1024 * 1024:
                        continue
                    data = Path(p).read_bytes()
                    ext = Path(p).suffix or ".png"
                    storage_path = _storage.put(
                        f"ui-evidence/{run_id or 'unbound'}/{uuid.uuid4().hex[:12]}{ext}", data)
                    st[key] = "/storage/" + storage_path
                except Exception:  # noqa: BLE001 转存失败保留原路径，不能伪造成功
                    continue
            else:
                continue
            if run_id is None:
                continue
            exists = db.query(m.RunArtifact).filter_by(
                run_id=run_id, storage_path=storage_path).first()
            if exists is not None:
                continue
            if data is None:
                raw = _storage.get(storage_path) or b""
                size = len(raw)
            else:
                size = len(data)
            ext = Path(storage_path).suffix.lower()
            content_type = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                            ".webm": "video/webm", ".gif": "image/gif",
                            ".mp4": "video/mp4", ".zip": "application/zip"}.get(
                                ext, "application/octet-stream")
            db.add(m.RunArtifact(project_id=project_id, run_id=run_id, kind=key,
                                 filename=Path(storage_path).name, storage_path=storage_path,
                                 content_type=content_type, size_bytes=size))
    db.flush()


def _preserve_masked(old, new):
    return api_assets.restore_masked_secrets(old, new)


def _check_case_ids(db: Session, project_id: int, case_ids: list, user: dict) -> list[int]:
    if case_ids is not None and not isinstance(case_ids, list):
        raise HTTPException(400, "case_ids 必须是数组")
    ids = [api_assets.parse_int(x, "case_id") for x in (case_ids or [])]
    for case_id in ids:
        api_assets.get_owned(db, m.UiCase, case_id, project_id, "UI 用例",
                             write=True, user=user)
    return ids


def _derive_base_url(case: m.UiCase) -> str:
    """从用例 variables.base_url 或首个 goto 步骤推断 base_url。"""
    v = case.variables or {}
    if isinstance(v, dict) and v.get("base_url"):
        return str(v["base_url"])
    for s in case.steps or []:
        if isinstance(s, dict) and s.get("action") == "goto":
            url = (s.get("params") or {}).get("url") or ""
            if url:
                return str(url)
    return ""


def _ui_runtime(db: Session, project_id: int, case: m.UiCase, body: dict,
                suite_variables: dict | None = None) -> tuple[dict, dict]:
    """统一解析环境/变量/浏览器；返回执行变量与脱敏运行快照。"""
    from .api_core import _resolve_api_runtime
    env, variables, env_id, api_snapshot = _resolve_api_runtime(
        db, project_id, int(body.get("environment_id") or 0),
        str(body.get("base_url") or ""), int(body.get("auth_id") or 0),
        body.get("variables") or {}, suite_variables=suite_variables or {},
        case=None, user={"username": "ui-runtime", "role": "admin", "_access": "r"},
        case_variables=copy.deepcopy(case.variables or {}))
    browser = str(body.get("browser") or case.browser or "chromium").lower()
    if browser not in ("chromium", "firefox", "webkit"):
        raise HTTPException(400, "browser 仅支持 chromium/firefox/webkit")
    trace = str(body.get("trace") or "retain-on-failure").lower()
    if trace not in ("retain-on-failure", "on", "off"):
        raise HTTPException(400, "trace 仅支持 retain-on-failure/on/off")
    snapshot = {**api_snapshot, "browser": browser, "trace": trace,
                "asset_version": int(case.version or 1),
                "case_content_hash": case.content_hash or "",
                "requirement_ids": case.requirement_ids or [],
                "element_ids": case.element_ids or [],
                "api_setup_case_ids": case.api_setup_case_ids or [],
                "steps_digest": api_assets.content_hash(case.steps or []),
                "variable_sources": {"environment_id": env_id,
                                     "request_keys": sorted((body.get("variables") or {}).keys()),
                                     "suite_keys": sorted((suite_variables or {}).keys()),
                                     "case_keys": sorted((case.variables or {}).keys())}}
    return {"env": env, "variables": variables, "browser": browser, "trace": trace}, snapshot


def _preflight_ui_setup_write_scope(db: Session, cases: list[m.UiCase],
                                    body: dict, user: dict) -> None:
    """UI setup 会真实发 HTTP；执行任何 setup 前整批确认写范围。"""
    if body.get("confirm_write_scope") is True:
        return
    from ci.runner import _api_case_has_write, _api_setup_ids
    for ui_case in cases:
        for setup_id in _api_setup_ids(ui_case):
            setup = api_assets.get_owned(db, m.ApiCase, setup_id, ui_case.project_id,
                                         "API setup 用例", write=True, user=user)
            if _api_case_has_write(db, setup):
                raise HTTPException(409, {
                    "code": "write_scope_confirmation_required",
                    "message": f"UI 用例 #{ui_case.id} 的 API setup "
                               f"#{setup.id} 包含写接口，必须显式 confirm_write_scope=true",
                    "api_case_id": setup.id, "ui_case_id": ui_case.id})


def _run_api_setup(db: Session, case: m.UiCase, body: dict, user: dict) -> tuple[list[dict], dict]:
    """前置 API 用例必须成功；只把非掩码提取值交给后续 UI。"""
    from .api_core import run_api_case
    # 兜底所有内部调用；在第一个 setup 执行前检查完整列表，避免执行到第二个才拒绝。
    _preflight_ui_setup_write_scope(db, [case], body, user)
    setup_ids = [int(x) for x in (case.api_setup_case_ids or [])]
    results: list[dict] = []
    extracted_all: dict[str, Any] = {}
    for setup_id in setup_ids:
        setup = api_assets.get_owned(db, m.ApiCase, setup_id, case.project_id,
                                     "API setup 用例", write=True, user=user)
        setup_body = {**body, "trigger_type": body.get("trigger_type") or "manual",
                      "ci_run_id": body.get("ci_run_id"),
                      "ci_item_id": body.get("ci_item_id"),
                      "ci_attempt": body.get("ci_attempt"),
                      "ci_worker_owner": body.get("ci_worker_owner"),
                      "schedule_id": body.get("schedule_id"),
                      "schedule_run_id": body.get("schedule_run_id")}
        evidence = run_api_case(setup.id, setup_body, db=db, user=user)
        status = str(evidence.get("execution_status") or evidence.get("status") or "error")
        results.append({"api_case_id": setup.id, "run_id": evidence.get("run_id"),
                        "status": status, "name": setup.name})
        if status not in ("passed", "success"):
            raise HTTPException(409, {"code": "ui_api_setup_failed",
                                      "message": f"API setup #{setup.id} 未通过，UI 未启动",
                                      "setup": results})
        extracted = evidence.get("variables") or {}
        if isinstance(extracted, dict):
            extracted_all.update({k: v for k, v in extracted.items()
                                  if v not in (None, "", "********")})
    return results, extracted_all


def _ci_context(body: dict | None, user: dict | None = None) -> dict:
    body = body or {}
    context = {key: body.get(key) for key in
               ("ci_run_id", "ci_item_id", "ci_attempt", "schedule_id",
                "schedule_run_id", "task_id", "gate_policy")
               if body.get(key) is not None}
    if (user or {}).get("service_execution"):
        context["_ci_worker_owner"] = str(body.get("ci_worker_owner") or "")
    return context


def _fence_ui_write(db: Session, run: m.AssetRun, user: dict, body: dict | None = None) -> None:
    context = dict(run.context or {})
    if user.get("service_execution"):
        context["_ci_worker_owner"] = str((body or {}).get("ci_worker_owner") or
                                           getattr(run, "_ci_worker_owner", ""))
    enforce_ci_asset_write(db, context, user)


def _ui_run_options(body: dict) -> dict:
    """在创建 AssetRun/调用执行器前解析会影响控制流的参数。"""
    def number(field: str, default: float, integer: bool = False,
               minimum: float | None = None, maximum: float | None = None):
        raw = body.get(field, default)
        if raw in (None, ""):
            raw = default
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            raise HTTPException(400, f"{field} 必须是数字")
        try:
            numeric = float(raw)
            if not math.isfinite(numeric):
                raise ValueError("non-finite")
            if integer and not numeric.is_integer():
                raise ValueError("fractional integer")
            value = int(numeric) if integer else numeric
        except (TypeError, ValueError, OverflowError):
            raise HTTPException(400, f"{field} 必须是有限数字" +
                                 ("整数" if integer else ""))
        if minimum is not None and value < minimum:
            raise HTTPException(400, f"{field} 超出允许范围")
        if maximum is not None and value > maximum:
            raise HTTPException(400, f"{field} 超出允许范围")
        return value

    policy = body.get("gate_policy")
    if policy is None:
        policy = {}
    if not isinstance(policy, dict):
        raise HTTPException(400, "gate_policy 必须是对象")
    try:
        quality = parse_quality_options(body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "timeout": number("timeout_seconds", 120, integer=True, minimum=1, maximum=3600),
        "min_pass_rate": quality["min_pass_rate"],
        "max_failed": quality["max_failed"],
        "policy_revision": quality["policy_revision"],
        "allow_skipped": quality["allow_skipped"],
    }


def _safe_ui_error(exc: Exception) -> str:
    # DBAPI/SQLAlchemy 异常可能带 SQL、绑定参数和连接细节；客户端与 run 证据
    # 只保留通用类别，完整异常写服务端日志。
    from sqlalchemy.exc import DBAPIError, SQLAlchemyError
    if isinstance(exc, (DBAPIError, SQLAlchemyError)):
        logger.exception("UI run database error: %s", exc.__class__.__name__)
        return f"数据库写入/读取失败（{exc.__class__.__name__}）"
    text = str(exc) or exc.__class__.__name__
    return str(api_assets.redact_evidence(text, "error"))[:1000]


def _fail_open_ui_run(db: Session, run: m.AssetRun, exc: Exception, user: dict,
                      body: dict, *, parent: m.AssetRun | None = None) -> None:
    """执行服务异常/畸形响应也要收口；绝不把已创建 run 永久留在 running。"""
    # 证据 ingest/flush 可能已让当前事务进入 failed 状态（PG 对 JSON Infinity
    # 直接报 InvalidTextRepresentation）。先回滚并重载，否则下面的 error
    # 终态无法写入，还会被全局 DataError 处理器转成 400 + 永久 running。
    run_id = getattr(run, "id", None)
    parent_id = getattr(parent, "id", None) if parent is not None else None
    try:
        db.rollback()
        if run_id is not None:
            owner = getattr(run, "_ci_worker_owner", "")
            run = db.get(m.AssetRun, run_id) or run
            run._ci_worker_owner = owner
        if parent_id is not None:
            parent = db.get(m.AssetRun, parent_id) or parent
    except CiWriteFenceLost:
        raise
    except Exception:
        # 回滚/重载本身失败时，下面仍尝试用原对象写入；若数据库持续不可用，
        # 不伪称已收口，由调用方原异常传播。
        pass
    reason = _safe_ui_error(exc) or exc.__class__.__name__
    run.status = "error"
    run.error = max(int(run.error or 0), 1)
    run.blocked = int(run.blocked or 0)
    run.summary = f"UI 执行异常：{reason}"
    run.steps = list(run.steps or []) + [{
        "name": "ui-execution-error", "status": "error", "error": reason}]
    run.finished_at = datetime.now()
    run.context = {**(run.context or {}), "reason_code": "ui_execution_error",
                   "error": reason}
    # 先完成不依赖 gate 的终态字段；即使 evaluate_gate 自身故障，也不能让
    # 异常处理二次失败并留下 running。
    run.gate = run.gate or {
        "decision": "blocked", "passed": False, "exit_code": 4,
        "reason_code": "execution_error", "reasons": [reason],
        "thresholds": {"min_pass_rate": 100.0, "max_failed": 0,
                       "allow_skipped": False},
        "case_decisions": [], "immutable_snapshot": True}
    if parent is not None and parent.id != run.id and parent.status == "running":
        parent.status = "error"
        parent.error = max(int(parent.error or 0), 1)
        parent.summary = f"UI 子运行 #{run.id} 异常：{reason}"
        parent.finished_at = datetime.now()
        parent.gate = parent.gate or dict(run.gate)
        parent.context = {**(parent.context or {}),
                          "reason_code": "ui_child_execution_error",
                          "child_run_id": run.id}
    try:
        try:
            run.gate = evaluate_gate({"total": 0, "error": 1,
                                      "blocked": int(run.blocked or 0)})
        except Exception:
            # 保留上面的 fail-closed 最小 gate，不阻断终态落库。
            pass
        _fence_ui_write(db, run, user, body)
        if parent is not None and parent.id != run.id:
            _fence_ui_write(db, parent, user, body)
        db.commit()
    except CiWriteFenceLost:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def _validate_ui_result(result: Any) -> dict:
    if not isinstance(result, dict):
        raise ValueError("UI 执行服务响应必须是 JSON 对象，不能是数组或其他类型")
    steps = result.get("steps")
    if steps is not None and not isinstance(steps, list):
        raise ValueError("UI 执行服务 steps 必须是数组")
    if any(not isinstance(step, dict) for step in steps or []):
        raise ValueError("UI 执行服务 steps 中每项必须是对象")
    return result


def _new_run(db: Session, project_id: int, target_type: str, target_id: int,
             engine: str, browser: str, trigger_by: str,
             body: dict | None = None, user: dict | None = None) -> m.AssetRun:
    body = body or {}
    user = user or {}
    ci_context = _ci_context(body, user)
    ci_context = api_assets.bind_task_context(db, project_id, ci_context, None)
    enforce_ci_asset_write(db, ci_context, user)
    run = m.AssetRun(
        project_id=project_id, target_type=target_type, target_id=target_id,
        engine=engine, browser=browser, status="running",
        trigger_type=body.get("trigger_type") or "manual", trigger_by=trigger_by,
        context={**ci_context,
                 "case_version": body.get("case_version"),
                 "case_content_hash": body.get("case_content_hash"),
                 "engine_mode": body.get("engine_mode") or "playwright",
                 "simulated": bool(body.get("simulated") or False)},
        started_at=datetime.now(),
    )
    run.context.pop("_ci_worker_owner", None)
    try:
        ensure_strict_json_evidence(run.context)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(400, f"运行上下文不是严格 JSON: {exc}") from exc
    run._ci_worker_owner = ci_context.get("_ci_worker_owner", "")
    db.add(run)
    # flush 取得 run.id 后提交；expire_on_commit=False，无需再 refresh。
    # 初始 commit 成功后不得因 ORM 刷新失败把 running 遗留为不可引用状态。
    db.flush()
    db.commit()
    run._ci_worker_owner = ci_context.get("_ci_worker_owner", "")
    return run


# ---------------------------------------------------------------- 元素库（只读，供编排下拉选择）

@router.get("/ui-elements")
def list_ui_elements(project_id: int | None = None, page_id: int | None = None,
                     db: Session = Depends(get_session),
                     user: dict = Depends(require_role("task", "r"))):
    q = db.query(m.UiElement).order_by(m.UiElement.id.desc())
    if project_id:
        q = q.filter_by(project_id=project_id)
    if page_id is not None:
        q = q.filter_by(page_id=page_id)
    out = []
    for e in q.limit(500).all():
        out.append({
            "id": e.id, "project_id": e.project_id, "page_id": e.page_id,
            "name": e.name, "element_type": e.element_type,
            "locator_type": e.locator_type, "locator_value": e.locator_value,
            "timeout_ms": e.timeout_ms, "note": e.note,
        })
    return out


# ---------------------------------------------------------------- UI 用例 CRUD

@router.get("/ui-cases")
def list_ui_cases(project_id: int | None = None, suite_id: int | None = None,
                  q: str | None = None, db: Session = Depends(get_session),
                  user: dict = Depends(require_role("task", "r"))):
    allowed = api_assets.accessible_project_ids(db, user)
    query = db.query(m.UiCase).filter(m.UiCase.project_id.in_(allowed or [-1])) \
        .order_by(m.UiCase.id.desc())
    if project_id:
        api_assets.get_project(db, project_id, user=user)
        query = query.filter_by(project_id=project_id)
    if suite_id is not None:
        query = query.filter_by(suite_id=suite_id)
    if q:
        esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.filter(m.UiCase.name.like(f"%{esc}%", escape="\\"))
    return [_case_dict(c) for c in query.limit(300).all()]


@router.post("/ui-cases", status_code=201)
def create_ui_case(body: dict = Body(...), db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "w"))):
    project_id = api_assets.parse_int(body.get("project_id") or 0, "project_id")
    api_assets.get_project(db, project_id, user=user, write=True)
    raw_suite_id = body.get("suite_id")
    suite_id = api_assets.parse_int(0 if raw_suite_id in (None, "") else raw_suite_id,
                                    "suite_id")
    if suite_id:
        api_assets.get_owned(db, m.UiSuite, suite_id, project_id,
                             "UI 套件", write=True, user=user)
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "用例名称必填")
    if str(body.get("status") or "draft") == "enabled":
        raise HTTPException(409, "新用例必须通过 /ui-cases/{id}/review 审批后才能启用")
    if body.get("steps") is not None and not isinstance(body.get("steps"), list):
        raise HTTPException(400, "steps 必须是数组")
    if body.get("variables") is not None and not isinstance(body.get("variables"), dict):
        raise HTTPException(400, "variables 必须是对象")
    if body.get("api_setup_case_ids") is not None and not isinstance(body.get("api_setup_case_ids"), list):
        raise HTTPException(400, "api_setup_case_ids 必须是数组")
    api_assets.reject_unresolved_masks(body.get("variables") or {}, "variables")
    setup_ids = [api_assets.parse_int(x, "api_setup_case_id")
                 for x in (body.get("api_setup_case_ids") or [])]
    if setup_ids:
        owned = db.query(m.ApiCase.id).filter(
            m.ApiCase.project_id == project_id, m.ApiCase.id.in_(setup_ids)).all()
        if {x[0] for x in owned} != set(setup_ids):
            raise HTTPException(409, "api_setup_case_ids 引用了不存在或其他项目的 API 用例")
    steps = body.get("steps") or []
    errs = uiengine.validate_steps(steps)
    if errs:
        raise HTTPException(400, "步骤校验失败：" + "；".join(errs))
    c = m.UiCase(
        project_id=project_id, suite_id=suite_id,
        name=name, description=str(body.get("description") or ""),
        engine=str(body.get("engine") or "playwright"),
        browser=str(body.get("browser") or "chromium"),
        steps=steps, variables=body.get("variables") or {},
        status="draft" if body.get("status") == "enabled" else str(body.get("status") or "draft"),
        tags=body.get("tags") or [], source=body.get("source") or {},
        critical=bool(body.get("critical") or False),
        requirement_ids=body.get("requirement_ids") or [],
        element_ids=body.get("element_ids") or [],
        api_setup_case_ids=body.get("api_setup_case_ids") or [],
        version=1, review={},
        created_by=user.get("username", ""),
    )
    c.content_hash = _hash_case(c)
    db.add(c); db.flush()
    _record_revision(db, c, {"version": 0}, "创建 UI 用例", user.get("username", ""))
    db.commit(); db.refresh(c)
    return _case_dict(c)


@router.get("/ui-cases/{case_id}")
def get_ui_case(case_id: int, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "r"))):
    c = api_assets.get_owned(db, m.UiCase, case_id, None, "UI 用例", user=user)
    return _case_dict(c)


@router.put("/ui-cases/{case_id}")
def update_ui_case(case_id: int, body: dict = Body(...), db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "w"))):
    c = api_assets.get_owned(db, m.UiCase, case_id, None, "UI 用例",
                             write=True, user=user)
    _assert_version(c, body.get("version"))
    if "steps" in body and not isinstance(body["steps"], list):
        raise HTTPException(400, "steps 必须是数组")
    if "variables" in body and not isinstance(body["variables"], dict):
        raise HTTPException(400, "variables 必须是对象")
    for list_field in ("tags", "requirement_ids", "element_ids", "api_setup_case_ids"):
        if list_field in body and not isinstance(body[list_field], list):
            raise HTTPException(400, f"{list_field} 必须是数组")
    before = _case_snapshot(c)
    if "suite_id" in body:
        raw_suite_id = body.get("suite_id")
        suite_id = api_assets.parse_int(0 if raw_suite_id in (None, "") else raw_suite_id,
                                        "suite_id")
        if suite_id:
            api_assets.get_owned(db, m.UiSuite, suite_id, c.project_id,
                                 "UI 套件", write=True, user=user)
    body = dict(body)
    for field in ("variables", "steps"):
        if field in body:
            body[field] = _preserve_masked(getattr(c, field, None), body[field])
    if "variables" in body:
        api_assets.reject_unresolved_masks(body["variables"], "variables")
    if "api_setup_case_ids" in body:
        setup_ids = [api_assets.parse_int(x, "api_setup_case_id")
                     for x in (body["api_setup_case_ids"] or [])]
        owned = db.query(m.ApiCase.id).filter(
            m.ApiCase.project_id == c.project_id, m.ApiCase.id.in_(setup_ids)).all() if setup_ids else []
        if {x[0] for x in owned} != set(setup_ids):
            raise HTTPException(409, "api_setup_case_ids 引用了不存在或其他项目的 API 用例")
    if "steps" in body:
        errs = uiengine.validate_steps(body["steps"])
        if errs:
            raise HTTPException(400, "步骤校验失败：" + "；".join(errs))
    fields = {"name", "description", "engine", "browser", "steps", "variables",
              "tags", "suite_id", "source", "critical", "requirement_ids",
              "element_ids", "api_setup_case_ids"}
    from sqlalchemy.orm.attributes import flag_modified
    json_fields = {"steps", "variables", "tags", "source", "requirement_ids",
                   "element_ids", "api_setup_case_ids"}
    changed_json = {k for k in json_fields if k in body
                    and not api_assets.json_equal(body[k], getattr(c, k, None))}
    for k, v in body.items():
        if k in fields:
            setattr(c, k, v)
            if k in changed_json:
                flag_modified(c, k)
    new_hash = _hash_case(c)
    content_changed = new_hash != (c.content_hash or "")
    if content_changed:
        c.version = int(c.version or 1) + 1
        c.content_hash = new_hash
        c.review = {}
        # 内容变更后旧审批失效；status 单独变更（如停用）可保留历史评审记录。
        if c.status == "enabled":
            c.status = "draft"
    if "status" in body and not content_changed:
        requested = str(body.get("status") or "draft")
        if requested == "enabled" and not _review_enabled(c):
            raise HTTPException(409, "内容已变化或尚未评审；请调用 /ui-cases/{id}/review 批准当前版本")
        c.status = requested
    elif content_changed and str(body.get("status") or "") == "enabled":
        # 普通编辑器保存会回传旧 status=enabled；内容变化已自动回 draft，
        # 不能把“保存修改”误当成“要求立即启用”。明确启用请走 review。
        c.status = "draft"
    c.updated_at = datetime.now()
    if content_changed:
        _record_revision(db, c, before, str(body.get("change_note") or "更新 UI 用例"),
                         user.get("username", ""))
    try:
        db.commit()
    except StaleDataError:
        db.rollback()
        raise HTTPException(409, "用例已被其他请求修改，请刷新后基于最新版本重试")
    db.refresh(c)
    return _case_dict(c)


@router.delete("/ui-cases/{case_id}", status_code=204)
def delete_ui_case(case_id: int, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "w"))):
    c = api_assets.get_owned(db, m.UiCase, case_id, None, "UI 用例",
                             write=True, user=user)
    referenced = [s for s in db.query(m.UiSuite).filter_by(project_id=c.project_id).all()
                  if c.id in (s.case_ids or [])]
    if referenced:
        raise HTTPException(409, "用例仍被 UI 套件引用：" + "、".join(s.name for s in referenced) +
                                 "；请先从套件移除")
    db.query(m.UiCaseRevision).filter_by(case_id=c.id).delete(synchronize_session=False)
    db.delete(c)
    db.commit()


@router.get("/ui-cases/{case_id}/trace")
def get_ui_case_trace(case_id: int, db: Session = Depends(get_session),
                      user: dict = Depends(require_role("task", "r"))):
    c = api_assets.get_owned(db, m.UiCase, case_id, None, "UI 用例", user=user)
    requirement_ids = [int(x) for x in (c.requirement_ids or [])]
    element_ids = [int(x) for x in (c.element_ids or [])]
    setup_ids = [int(x) for x in (c.api_setup_case_ids or [])]
    requirements = db.query(m.RequirementItem).filter(
        m.RequirementItem.project_id == c.project_id,
        m.RequirementItem.id.in_(requirement_ids)).all() if requirement_ids else []
    elements = db.query(m.UiElement).filter(
        m.UiElement.project_id == c.project_id, m.UiElement.id.in_(element_ids)).all() if element_ids else []
    setups = db.query(m.ApiCase).filter(
        m.ApiCase.project_id == c.project_id, m.ApiCase.id.in_(setup_ids)).all() if setup_ids else []
    runs = db.query(m.AssetRun).filter_by(project_id=c.project_id, target_type="ui_case",
                                         target_id=c.id).order_by(m.AssetRun.id.desc()).limit(20).all()
    return {"case_id": c.id, "version": c.version, "content_hash": c.content_hash,
            "requirements": [{"id": x.id, "req_key": x.req_key, "title": x.title,
                              "version": x.version} for x in requirements],
            "elements": [{"id": x.id, "name": x.name, "locator_type": x.locator_type,
                          "locator_value": x.locator_value} for x in elements],
            "api_setups": [{"id": x.id, "name": x.name, "status": x.status,
                            "version": x.version, "content_hash": x.content_hash}
                           for x in setups],
            "runs": [{"run_id": x.id, "status": x.status, "browser": x.browser,
                      "case_version": (x.context or {}).get("case_version"),
                      "case_content_hash": (x.context or {}).get("case_content_hash"),
                      "runtime_snapshot": (x.context or {}).get("runtime_snapshot") or {},
                      "api_setup_runs": (x.context or {}).get("api_setup_runs") or [],
                      "artifacts_url": f"/api/asset-runs/{x.id}/artifacts",
                      "report_url": f"/api/asset-runs/{x.id}/report"} for x in runs]}


@router.get("/ui-cases/{case_id}/revisions")
def list_ui_revisions(case_id: int, db: Session = Depends(get_session),
                      user: dict = Depends(require_role("task", "r"))):
    c = api_assets.get_owned(db, m.UiCase, case_id, None, "UI 用例", user=user)
    rows = db.query(m.UiCaseRevision).filter_by(case_id=c.id).order_by(
        m.UiCaseRevision.version.desc()).limit(100).all()
    return [{"id": x.id, "case_id": x.case_id, "version": x.version,
             "change_note": x.change_note, "changed_by": x.changed_by,
             "created_at": x.created_at.isoformat() if x.created_at else None,
             "content_hash": (x.after or {}).get("content_hash", ""),
             "diff": x.diff or ""} for x in rows]


@router.get("/ui-cases/{case_id}/revisions/{version}")
def get_ui_revision(case_id: int, version: int, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "r"))):
    c = api_assets.get_owned(db, m.UiCase, case_id, None, "UI 用例", user=user)
    row = db.query(m.UiCaseRevision).filter_by(case_id=c.id, version=version).first()
    if row is None:
        raise HTTPException(404, "版本不存在")
    return {"id": row.id, "case_id": row.case_id, "version": row.version,
            "before": row.before or {}, "after": row.after or {}, "diff": row.diff or "",
            "change_note": row.change_note, "changed_by": row.changed_by}


@router.post("/ui-cases/{case_id}/review")
def review_ui_case(case_id: int, body: dict = Body(...), db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "w"))):
    c = api_assets.get_owned(db, m.UiCase, case_id, None, "UI 用例", write=True, user=user)
    _assert_version(c, body.get("version"))
    decision = str(body.get("decision") or "approved")
    if decision not in ("approved", "rejected"):
        raise HTTPException(400, "decision 只能是 approved/rejected")
    content_hash = str(body.get("content_hash") or c.content_hash or "")
    if content_hash != c.content_hash:
        raise HTTPException(409, "用例内容已变化，请重新读取当前版本后评审")
    if decision == "approved" and not str(body.get("note") or "").strip():
        # 审批说明可选，但 reviewed_by 必须来自登录身份，不能由请求伪造。
        pass
    c.review = {"decision": decision, "reviewed_by": user.get("username", ""),
                "reviewed_at": datetime.now().isoformat(), "content_hash": c.content_hash,
                "note": str(body.get("note") or "")[:1000]}
    c.status = "enabled" if decision == "approved" else "rejected"
    c.updated_at = datetime.now()
    try:
        db.commit()
    except StaleDataError:
        db.rollback()
        raise HTTPException(409, "用例已被其他请求修改，请重新加载后评审")
    db.refresh(c)
    return _case_dict(c)


@router.post("/ui-cases/{case_id}/rollback")
def rollback_ui_case(case_id: int, body: dict = Body(...), db: Session = Depends(get_session),
                     user: dict = Depends(require_role("task", "w"))):
    c = api_assets.get_owned(db, m.UiCase, case_id, None, "UI 用例", write=True, user=user)
    _assert_version(c, body.get("version"))
    target_version = api_assets.parse_int(body.get("target_version") or 0, "target_version")
    revision = db.query(m.UiCaseRevision).filter_by(case_id=c.id, version=target_version).first()
    if revision is None or not revision.after:
        raise HTTPException(404, "目标版本不存在")
    before = _case_snapshot(c)
    snapshot = revision.after
    current_variables = copy.deepcopy(c.variables or {})
    current_steps = copy.deepcopy(c.steps or [])
    for field in ("name", "description", "engine", "browser",
                  "tags", "suite_id", "source", "critical", "requirement_ids",
                  "element_ids", "api_setup_case_ids"):
        if field in snapshot:
            setattr(c, field, copy.deepcopy(snapshot[field]))
    if "steps" in snapshot:
        restored_steps = api_assets.restore_masked_secrets(
            current_steps, copy.deepcopy(snapshot["steps"] or []))

        def has_mask(value):
            if value == "********":
                return True
            if isinstance(value, dict):
                return any(has_mask(v) for v in value.values())
            if isinstance(value, list):
                return any(has_mask(v) for v in value)
            return False

        if has_mask(restored_steps):
            raise HTTPException(409, "目标版本包含当前用例中不存在的步骤密钥，请重新输入后再回滚")
        c.steps = restored_steps
    if "variables" in snapshot:
        restored = copy.deepcopy(snapshot["variables"] or {})
        secret_keys = {k for k in restored if api_assets.is_secret_key(str(k))}
        for key in secret_keys:
            # 历史只存 ********，绝不能把遮罩值恢复成凭证。
            if current_variables.get(key) not in (None, "", "********"):
                restored[key] = current_variables[key]
            else:
                restored.pop(key, None)
        c.variables = restored
    new_hash = _hash_case(c)
    c.version = int(c.version or 1) + 1
    c.content_hash = new_hash
    c.review = {}
    c.status = "draft"
    c.updated_at = datetime.now()
    _record_revision(db, c, before, f"回滚自 v{target_version}：{body.get('note') or ''}",
                     user.get("username", ""))
    try:
        db.commit()
    except StaleDataError:
        db.rollback()
        raise HTTPException(409, "用例已被其他请求修改，请刷新后重新回滚")
    db.refresh(c)
    return _case_dict(c)


# ---------------------------------------------------------------- UI 用例运行

@router.post("/ui-cases/{case_id}/run")
async def run_ui_case(case_id: int, body: dict | None = Body(default=None),
                      db: Session = Depends(get_session),
                      user: dict = Depends(require_role("task", "w"))):
    body = dict(body or {})
    try:
        metadata = parse_run_metadata(body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    for key, value in metadata.items():
        if key != "ci_worker_owner" or body.get(key) is not None:
            body[key] = value
    for key in ("case_content_hash", "engine_mode"):
        if body.get(key) is not None and not isinstance(body[key], str):
            raise HTTPException(400, f"{key} 必须是字符串")
    c = api_assets.get_owned(db, m.UiCase, case_id, None, "UI 用例",
                             write=True, user=user)
    errs = uiengine.validate_steps(c.steps or [])
    if errs:
        raise HTTPException(400, "步骤校验失败：" + "；".join(errs))
    _preflight_ui_setup_write_scope(db, [c], body, user)
    options = _ui_run_options(body)

    # 不用 deepcopy 复制 ORM 实例；只冻结执行需要的纯 JSON 字段。
    frozen_case = type("FrozenUiCase", (), {
        "id": c.id, "project_id": c.project_id, "name": c.name,
        "version": c.version, "content_hash": c.content_hash,
        "browser": c.browser, "steps": copy.deepcopy(c.steps or []),
        "variables": copy.deepcopy(c.variables or {}),
        "requirement_ids": list(c.requirement_ids or []),
        "element_ids": list(c.element_ids or []),
        "api_setup_case_ids": list(c.api_setup_case_ids or []),
    })()
    runtime, runtime_snapshot = _ui_runtime(db, c.project_id, frozen_case, body)
    run = _new_run(db, c.project_id, "ui_case", c.id, c.engine, runtime["browser"],
                   user.get("username", ""), {**body, "case_version": c.version,
                                               "case_content_hash": c.content_hash}, user=user)
    try:
        setup_links, setup_variables = _run_api_setup(db, c, body, user)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
        reason = detail.get("message") or "API setup 失败"
        run.status = "blocked"; run.blocked = 1; run.total = 1
        run.steps = [{"name": c.name, "status": "blocked", "error": reason}]
        run.summary = reason; run.finished_at = datetime.now()
        run.context = {**(run.context or {}), "runtime_snapshot": runtime_snapshot,
                       "api_setup_runs": detail.get("setup") or [],
                       "reason_code": "ui_api_setup_failed"}
        run.gate = evaluate_gate({"total": 1, "blocked": 1})
        _fence_ui_write(db, run, user, body)
        db.commit()
        raise HTTPException(409, {"code": "ui_api_setup_failed", "message": reason,
                                  "run_id": run.id, "status": "blocked",
                                  "setup": detail.get("setup") or []})
    except CiWriteFenceLost:
        db.rollback()
        raise
    except Exception as exc:
        # 非 HTTP 的 setup/运行时/变量渲染异常也必须收口；不能在进入执行 try 前逃逸。
        _fail_open_ui_run(db, run, exc, user, body)
        raise HTTPException(500, {"code": "ui_preparation_error",
                                  "message": _safe_ui_error(exc),
                                  "run_id": run.id}) from exc

    try:
        if setup_variables:
            runtime, runtime_snapshot = _ui_runtime(
                db, c.project_id, frozen_case,
                {**body, "variables": {**(body.get("variables") or {}), **setup_variables}})
        variables = runtime["variables"]
        run.context = {**(run.context or {}), "runtime_snapshot": runtime_snapshot,
                       "api_setup_runs": setup_links}
        db.commit()

        run_secrets = api_assets.collect_secret_values(
            {"variables": variables, "steps": frozen_case.steps or []})
        steps = uiengine.apply_vars(copy.deepcopy(frozen_case.steps or []), variables)
        base_url = (uiengine.apply_vars(_derive_base_url(frozen_case), variables)
                    or runtime["env"]["base_url"])
    except CiWriteFenceLost:
        db.rollback()
        raise
    except HTTPException as exc:
        _fail_open_ui_run(db, run, exc, user, body)
        raise
    except Exception as exc:
        _fail_open_ui_run(db, run, exc, user, body)
        raise HTTPException(500, {"code": "ui_preparation_error",
                                  "message": _safe_ui_error(exc),
                                  "run_id": run.id}) from exc

    try:
        result = _validate_ui_result(await _post_ui("/api/ui/run_steps", {
            "task_id": f"ui-case-{c.id}",
            "base_url": base_url,
            "steps": steps,
            "engine": c.engine,
            "browser": runtime["browser"],
            "trace": runtime["trace"],
            "timeout": options["timeout"],
        }))
    except Exception as exc:  # noqa: BLE001 外部执行服务/响应错误必须落终态
        _fail_open_ui_run(db, run, exc, user, body)
        if isinstance(exc, HTTPException):
            raise
        reason = _safe_ui_error(exc)
        return {"run_id": run.id, "status": "error", "degraded": True,
                "passed": 0, "failed": 0, "error_count": 1, "timeout": 0,
                "blocked": 0, "total": 0, "gate": run.gate or {},
                "steps": run.steps or [], "logs": [], "error": reason,
                "engine": c.engine, "simulated": False,
                "case_version": frozen_case.version,
                "content_hash": frozen_case.content_hash,
                "browser": runtime["browser"],
                "artifacts_url": f"/api/asset-runs/{run.id}/artifacts",
                "gate_passed": False}

    try:
        step_results = result.get("steps") or []
        run_secrets.update(api_assets.collect_secret_values(step_results))
        _ingest_evidence(db, c.project_id, step_results, run.id)

        status = result.get("status") or "error"
        if status == "success":
            status = "passed"
        if not step_results and len(steps) > 0 and not result.get("simulated"):
            status = "blocked"
            result["error"] = "执行服务未返回任何步骤证据，不能记为真实浏览器通过"
        passed = sum(1 for s in step_results if s.get("status") == "passed")
        failed = sum(1 for s in step_results if s.get("status") == "failed")
        errors = sum(1 for s in step_results if s.get("status") in ("error", "cancelled"))
        timeouts = sum(1 for s in step_results if s.get("status") == "timeout")
        blocked = sum(1 for s in step_results if s.get("status") == "blocked")
        if not step_results and status in ("success", "passed"):
            status = "blocked"
            blocked = 1
            step_results = [{"name": c.name, "status": "blocked",
                             "error": "执行器返回成功但没有步骤证据"}]
        elif not step_results and status not in ("skipped",):
            status = "blocked" if status == "blocked" else "error"
            errors = 1
            step_results = [{"name": c.name, "status": "error",
                             "error": result.get("error") or "无步骤执行证据"}]
        if timeouts:
            status = "timeout"
        elif errors:
            status = "error"
        elif blocked:
            status = "blocked"
        elif failed:
            status = "failed"
        total = passed + failed + errors + timeouts
        safe_steps = api_assets.redact_evidence(step_results, secrets=run_secrets)
        safe_error = api_assets.redact_evidence(result.get("error") or "", "error",
                                               secrets=run_secrets)
        run.status = status
        run.total = total
        run.passed = passed
        run.failed = failed
        run.error = errors
        run.timeout = timeouts
        run.blocked = blocked
        run.steps = safe_steps
        raw_summary = (result.get("error") or result.get("summary")
                       or f"{passed} 通过 / {failed} 失败 / {errors} 错误 / {timeouts} 超时")
        run.summary = api_assets.redact_evidence(raw_summary, "summary", secrets=run_secrets)
        run.context = {**(run.context or {}), "simulated": bool(result.get("simulated")),
                       "engine": result.get("engine") or c.engine,
                       "browser": runtime["browser"], "trace": runtime["trace"],
                       "case_version": frozen_case.version,
                       "case_content_hash": frozen_case.content_hash,
                       "runtime_snapshot": api_assets.redact_evidence(runtime_snapshot)}
        policy = body.get("gate_policy") or {}
        case_result = {"case_id": c.id, "name": c.name, "status": status,
                       "ref_type": "ui_case", "target_ref": {"target_type": "ui_case", "target_id": c.id},
                       "passed": passed, "failed": failed, "error": errors,
                       "timeout": timeouts, "blocked": blocked, "skipped": 0}
        gate = evaluate_gate({"passed": passed, "failed": failed, "error": errors,
                              "timeout": timeouts, "blocked": blocked, "skipped": 0,
                              "total": total, "passed_rate": round(100 * passed / total, 2) if total else 0,
                              "case_results": [case_result]},
                             min_pass_rate=options["min_pass_rate"],
                             max_failed=options["max_failed"],
                             allow_skipped=options["allow_skipped"],
                             expected_cases=body.get("expected_cases"),
                             required_cases=body.get("required_cases"),
                             policy_version=policy.get("version", "gate-v2"),
                             policy_fingerprint=policy.get("fingerprint", ""),
                             policy_revision=options["policy_revision"],
                             threshold_source=policy.get("source", "request"),
                             defer_quality_thresholds=bool(body.get("defer_quality_gate")))
        run.gate = gate
        run.finished_at = datetime.now()
        safe_logs = api_assets.redact_evidence(result.get("logs") or [], "logs",
                                               secrets=run_secrets)
        response = {
            "run_id": run.id, "status": status, "degraded": bool(result.get("degraded")),
            "passed": passed, "failed": failed, "error_count": errors, "timeout": timeouts,
            "blocked": blocked, "total": total, "gate": gate,
            "steps": safe_steps, "logs": safe_logs,
            "error": safe_error, "engine": result.get("engine") or c.engine,
            "simulated": bool(result.get("simulated")),
            "case_version": frozen_case.version, "content_hash": frozen_case.content_hash,
            "browser": runtime["browser"],
            "artifacts_url": f"/api/asset-runs/{run.id}/artifacts",
            "gate_passed": bool(gate["passed"]),
        }
        # 与 FastAPI 相同的严格 JSON 规则必须在最终 commit 前完成；提交后
        # 不再调用脱敏器或构造可能失败的新响应对象。
        ensure_strict_json_evidence(response)
        ensure_strict_json_evidence({"gate": run.gate, "context": run.context,
                                     "steps": run.steps})
        _fence_ui_write(db, run, user, body)
        db.commit()
    except CiWriteFenceLost:
        db.rollback()
        raise
    except Exception as exc:  # noqa: BLE001 结果处理/门禁异常同样不能留下 running
        _fail_open_ui_run(db, run, exc, user, body)
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(500, {"code": "ui_result_processing_error",
                                  "message": _safe_ui_error(exc),
                                  "run_id": run.id}) from exc

    return response


# ---------------------------------------------------------------- UI 套件 CRUD

@router.get("/ui-suites")
def list_ui_suites(project_id: int | None = None, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "r"))):
    allowed = api_assets.accessible_project_ids(db, user)
    q = db.query(m.UiSuite).filter(m.UiSuite.project_id.in_(allowed or [-1])) \
        .order_by(m.UiSuite.id.desc())
    if project_id:
        api_assets.get_project(db, project_id, user=user)
        q = q.filter_by(project_id=project_id)
    return [_suite_dict(s) for s in q.limit(200).all()]


@router.post("/ui-suites", status_code=201)
def create_ui_suite(body: dict = Body(...), db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    project_id = api_assets.parse_int(body.get("project_id") or 0, "project_id")
    api_assets.get_project(db, project_id, user=user, write=True)
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "套件名称必填")
    raw_case_ids = body.get("case_ids")
    case_ids = _check_case_ids(db, project_id, [] if raw_case_ids is None else raw_case_ids, user)
    if body.get("variables") is not None and not isinstance(body.get("variables"), dict):
        raise HTTPException(400, "variables 必须是对象")
    api_assets.reject_unresolved_masks(body.get("variables") or {}, "variables")
    s = m.UiSuite(
        project_id=project_id, name=name,
        description=str(body.get("description") or ""),
        case_ids=case_ids,
        variables=body.get("variables") or {},
        pre_fail_skip=bool(body.get("pre_fail_skip", True)),
        engine=str(body.get("engine") or "playwright"),
    )
    db.add(s)
    db.commit()
    db.refresh(s)
    return _suite_dict(s)


@router.get("/ui-suites/{suite_id}")
def get_ui_suite(suite_id: int, db: Session = Depends(get_session),
                 user: dict = Depends(require_role("task", "r"))):
    s = api_assets.get_owned(db, m.UiSuite, suite_id, None, "UI 套件", user=user)
    return _suite_dict(s)


@router.put("/ui-suites/{suite_id}")
def update_ui_suite(suite_id: int, body: dict = Body(...), db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    s = api_assets.get_owned(db, m.UiSuite, suite_id, None, "UI 套件",
                             write=True, user=user)
    fields = {"name", "description", "case_ids", "variables", "pre_fail_skip", "engine"}
    for k, v in body.items():
        if k in fields:
            if k == "case_ids":
                v = _check_case_ids(db, s.project_id, v or [], user)
            elif k == "variables":
                if not isinstance(v, dict):
                    raise HTTPException(400, "variables 必须是对象")
                v = _preserve_masked(s.variables or {}, v)
                api_assets.reject_unresolved_masks(v, "variables")
            setattr(s, k, v)
    s.updated_at = datetime.now()
    db.commit()
    db.refresh(s)
    return _suite_dict(s)


@router.delete("/ui-suites/{suite_id}", status_code=204)
def delete_ui_suite(suite_id: int, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    s = api_assets.get_owned(db, m.UiSuite, suite_id, None, "UI 套件",
                             write=True, user=user)
    db.delete(s)
    db.commit()


# ---------------------------------------------------------------- UI 套件运行（按序 + 变量提取 + 前置失败跳过）

@router.post("/ui-suites/{suite_id}/run")
async def run_ui_suite(suite_id: int, body: dict | None = Body(default=None),
                       db: Session = Depends(get_session),
                       user: dict = Depends(require_role("task", "w"))):
    body = dict(body or {})
    try:
        metadata = parse_run_metadata(body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    for key, value in metadata.items():
        if key != "ci_worker_owner" or body.get(key) is not None:
            body[key] = value
    for key in ("case_content_hash", "engine_mode"):
        if body.get(key) is not None and not isinstance(body[key], str):
            raise HTTPException(400, f"{key} 必须是字符串")
    s = api_assets.get_owned(db, m.UiSuite, suite_id, None, "UI 套件",
                             write=True, user=user)
    _check_case_ids(db, s.project_id, s.case_ids or [], user)
    preflight_cases = [db.get(m.UiCase, api_assets.parse_int(
        cid, "ui_suite.case_ids", minimum=1)) for cid in (s.case_ids or [])]
    preflight_cases = [c for c in preflight_cases if c is not None and
                       c.project_id == s.project_id]
    _preflight_ui_setup_write_scope(db, preflight_cases, body, user)
    options = _ui_run_options(body)

    suite_runtime, suite_snapshot = _ui_runtime(
        db, s.project_id, type("SuiteRuntimeCase", (), {
            "version": s.version, "content_hash": s.content_hash,
            "browser": "chromium", "steps": [], "variables": s.variables or {},
            "requirement_ids": [], "element_ids": [], "api_setup_case_ids": [],
        })(), body)
    run = _new_run(db, s.project_id, "ui_suite", s.id, s.engine, suite_runtime["browser"],
                   user.get("username", ""), body, user=user)
    run.context = {**(run.context or {}), "runtime_snapshot": suite_snapshot,
                   "suite_version": s.version, "suite_content_hash": s.content_hash}

    # 仅保存套件内 extract 的运行时变量；显式请求/环境/用例变量在统一解析器中合并。
    extracted_pool: dict[str, Any] = {}
    run_secrets = api_assets.collect_secret_values(s.variables or {})
    case_results: list[dict] = []
    not_run: list[dict] = []
    total = passed = failed = errors = timeouts = blocked = skipped = 0
    degraded = False
    stopped = False
    if not (s.case_ids or []):
        gate = evaluate_gate({"total": 0, "blocked": 0})
        run.status = "blocked"
        run.gate = gate
        run.summary = "UI 套件为空，未执行任何用例"
        run.finished_at = datetime.now()
        _fence_ui_write(db, run, user, body)
        db.commit()
        return {"run_id": run.id, "status": "blocked", "degraded": False,
                "passed": 0, "failed": 0, "error": 0, "timeout": 0, "blocked": 0,
                "total": 0, "cases": [], "gate": gate, "gate_passed": False}

    for case_index, cid in enumerate(s.case_ids or []):
        c = db.get(m.UiCase, int(cid))
        if c is None:
            blocked += 1
            case_results.append({"case_id": cid, "name": f"#{cid}", "status": "blocked",
                                  "error_message": "用例不存在"})
            continue
        if c.project_id != s.project_id:
            blocked += 1
            not_run.append({"case_id": c.id, "name": c.name, "status": "blocked",
                            "error": "用例不属于当前项目，请求前拒绝",
                            "ref_type": "ui_case", "content_hash": c.content_hash})
            continue
        child_run = _new_run(db, c.project_id, "ui_case", c.id, c.engine or s.engine,
                             suite_runtime["browser"], user.get("username", ""),
                             {**body, "ci_run_id": body.get("ci_run_id"),
                              "schedule_id": body.get("schedule_id"),
                              "schedule_run_id": body.get("schedule_run_id")}, user=user)
        child_run.parent_run_id = run.id
        if not _review_enabled(c):
            blocked += 1
            reason = ("用例内容在评审后已变化，需重新审批" if (c.review or {}).get("content_hash")
                      else "用例尚未审批通过，不能进入 UI 回归")
            child_run.status = "blocked"; child_run.blocked = 1
            child_run.steps = [{"name": c.name, "status": "blocked", "error": reason}]
            child_run.summary = reason; child_run.finished_at = datetime.now()
            child_run.context = {**(child_run.context or {}), "case_version": c.version,
                                 "case_content_hash": c.content_hash,
                                 "reason_code": "ui_review_required",
                                 "runtime_snapshot": suite_snapshot}
            child_run.gate = evaluate_gate({"total": 0, "blocked": 1})
            _fence_ui_write(db, child_run, user, body)
            db.commit()
            not_run.append({"case_id": c.id, "name": c.name, "status": "blocked",
                            "suite_item_id": f"ui_suite:{s.id}:item:{case_index}", "suite_index": case_index,
                            "error": reason, "reason_code": "ui_review_required",
                            "version": c.version, "content_hash": c.content_hash,
                            "run_id": child_run.id, "child_run_id": child_run.id,
                            "ref_type": "ui_case",
                            "target_ref": {"target_type": "ui_suite", "target_id": s.id}})
            case_results.append({"case_id": c.id, "name": c.name, "status": "blocked",
                                 "run_id": child_run.id, "child_run_id": child_run.id,
                                 "passed": 0, "failed": 0, "error": 0, "timeout": 0,
                                 "blocked": 1, "total": 0, "steps": [],
                                 "error_message": reason})
            continue
        frozen = {"version": c.version, "content_hash": c.content_hash,
                  "steps": copy.deepcopy(c.steps or []),
                  "variables": copy.deepcopy(c.variables or {}),
                  "requirement_ids": list(c.requirement_ids or []),
                  "element_ids": list(c.element_ids or []),
                  "api_setup_case_ids": list(c.api_setup_case_ids or [])}
        setup_links: list[dict] = []
        try:
            if c.api_setup_case_ids:
                setup_links, setup_vars = _run_api_setup(db, c, body, user)
                extracted_pool.update(setup_vars)
            run_secrets.update(api_assets.collect_secret_values(
                {"variables": c.variables or {}, "steps": frozen["steps"]}))
            case_runtime, _ = _ui_runtime(
                db, c.project_id,
                type("SuiteCaseRuntime", (), {
                    "version": frozen["version"], "content_hash": frozen["content_hash"],
                    "browser": suite_runtime["browser"], "steps": frozen["steps"],
                    "variables": frozen["variables"],
                    "requirement_ids": frozen["requirement_ids"],
                    "element_ids": frozen["element_ids"],
                    "api_setup_case_ids": frozen["api_setup_case_ids"]})(),
                {**body, "variables": {**extracted_pool, **(body.get("variables") or {})}},
                suite_variables=s.variables or {})
            merged = case_runtime["variables"]
            steps = uiengine.apply_vars(frozen["steps"], merged)
            base_url = uiengine.apply_vars(_derive_base_url(c), merged) or case_runtime["env"]["base_url"]
        except CiWriteFenceLost:
            db.rollback()
            raise
        except HTTPException as setup_exc:
            detail = setup_exc.detail if isinstance(setup_exc.detail, dict) else {}
            reason = detail.get("message") or "API setup 失败，UI 未启动"
            blocked += 1
            setup_links = detail.get("setup") or []
            child_run.status = "blocked"; child_run.blocked = 1; child_run.total = 0
            child_run.steps = [{"name": c.name, "status": "blocked", "error": reason}]
            child_run.summary = reason; child_run.finished_at = datetime.now()
            child_run.context = {**(child_run.context or {}), "case_version": c.version,
                                 "case_content_hash": c.content_hash,
                                 "api_setup_runs": setup_links,
                                 "reason_code": "ui_api_setup_failed",
                                 "runtime_snapshot": suite_snapshot}
            child_run.gate = evaluate_gate({"total": 0, "blocked": 1})
            _fence_ui_write(db, child_run, user, body)
            db.commit()
            not_run.append({"case_id": c.id, "name": c.name, "status": "blocked",
                            "error": reason, "reason_code": "ui_api_setup_failed",
                            "version": c.version, "content_hash": c.content_hash,
                            "run_id": child_run.id, "child_run_id": child_run.id,
                            "api_setup_runs": setup_links, "ref_type": "ui_case"})
            case_results.append({"case_id": c.id, "name": c.name, "status": "blocked",
                                 "passed": 0, "failed": 0, "error": 0, "timeout": 0,
                                 "blocked": 1, "total": 0, "steps": [],
                                 "api_setup_runs": setup_links, "error_message": reason})
            continue
        except Exception as exc:
            _fail_open_ui_run(db, child_run, exc, user, body)
            _fail_open_ui_run(db, run, exc, user, body)
            raise HTTPException(500, {"code": "ui_preparation_error",
                                      "message": _safe_ui_error(exc),
                                      "run_id": run.id,
                                      "child_run_id": child_run.id}) from exc

        try:
            result = _validate_ui_result(await _post_ui("/api/ui/run_steps", {
                "task_id": f"ui-suite-{s.id}-case-{c.id}",
                "base_url": base_url, "steps": steps,
                "engine": s.engine or c.engine, "browser": suite_runtime["browser"],
                "trace": suite_runtime["trace"],
                "timeout": options["timeout"],
            }))
        except Exception as exc:  # noqa: BLE001 执行服务异常形成真实 error 证据
            if isinstance(exc, HTTPException):
                raise
            reason = _safe_ui_error(exc)
            result = {"status": "error", "error": reason, "degraded": True,
                      "steps": [{"name": c.name, "status": "error", "error": reason}]}

        try:
            step_results = result.get("steps") or []
            run_secrets.update(api_assets.collect_secret_values(step_results))
            _ingest_evidence(db, c.project_id, step_results, child_run.id)
            c_status = result.get("status") or "error"
            if c_status == "success":
                c_status = "passed"
            c_passed = sum(1 for x in step_results if x.get("status") == "passed")
            c_failed = sum(1 for x in step_results if x.get("status") == "failed")
            c_errors = sum(1 for x in step_results if x.get("status") in ("error", "cancelled"))
            c_timeouts = sum(1 for x in step_results if x.get("status") == "timeout")
            c_blocked = sum(1 for x in step_results if x.get("status") == "blocked")
            # 执行器只给 case 级 error/degraded、没有步骤明细时，也必须形成有效异常项，禁止空结果通过。
            if not step_results and c_status not in ("success", "passed", "skipped"):
                c_errors = 1
                step_results = [{"name": c.name, "status": "error",
                                 "error": result.get("error") or f"UI 执行状态={c_status} 且无步骤证据"}]
            elif not step_results and c_status in ("success", "passed"):
                c_blocked = 1
                c_status = "blocked"
                step_results = [{"name": c.name, "status": "blocked",
                                 "error": "执行器返回成功但没有任何步骤证据，不能计为通过"}]
            if c_timeouts:
                c_status = "timeout"
            elif c_errors:
                c_status = "error"
            elif c_blocked:
                c_status = "blocked"
            elif c_failed:
                c_status = "failed"
            elif c_status in ("error", "timeout", "blocked") and not (c_errors or c_timeouts or c_blocked):
                if c_status == "timeout":
                    c_timeouts = 1
                elif c_status == "blocked":
                    c_blocked = 1
                else:
                    c_errors = 1
            c_total = c_passed + c_failed + c_errors + c_timeouts
            total += c_total
            passed += c_passed
            failed += c_failed
            errors += c_errors
            timeouts += c_timeouts
            blocked += c_blocked
            if result.get("degraded"):
                degraded = True

            # case 间变量提取：把步骤里 extract 出来的值并入变量池供后续用例引用
            for x in step_results:
                ext = x.get("extracted")
                if isinstance(ext, dict):
                    extracted_pool.update({str(k): v for k, v in ext.items()})

            child_run.status = c_status; child_run.total = c_total
            child_run.passed = c_passed; child_run.failed = c_failed
            child_run.error = c_errors; child_run.timeout = c_timeouts
            child_run.blocked = c_blocked; child_run.steps = step_results
            child_run.summary = f"{c_passed} passed / {c_failed} failed / {c_errors} error"
            child_run.finished_at = datetime.now()
            _, child_snapshot = _ui_runtime(
                db, c.project_id,
                type("ChildRuntimeCase", (), {
                    "version": frozen["version"], "content_hash": frozen["content_hash"],
                    "browser": suite_runtime["browser"], "steps": frozen["steps"],
                    "variables": frozen["variables"],
                    "requirement_ids": frozen["requirement_ids"],
                    "element_ids": frozen["element_ids"],
                    "api_setup_case_ids": frozen["api_setup_case_ids"]})(),
                {**body, "variables": {**extracted_pool, **(body.get("variables") or {})}},
                suite_variables=s.variables or {})
            child_run.context = {**(child_run.context or {}), "simulated": bool(result.get("simulated")),
                                 "engine": result.get("engine") or c.engine,
                                 "browser": suite_runtime["browser"], "trace": suite_runtime["trace"],
                                 "case_version": frozen["version"],
                                 "case_content_hash": frozen["content_hash"],
                                 "runtime_snapshot": child_snapshot,
                                 "api_setup_runs": setup_links}
            child_gate_policy = body.get("gate_policy") or {}
            child_run.gate = evaluate_gate(
                {"passed": c_passed, "failed": c_failed,
                 "error": c_errors, "timeout": c_timeouts,
                 "blocked": c_blocked, "total": c_total,
                 "passed_rate": round(100 * c_passed / c_total, 2) if c_total else 0},
                min_pass_rate=options["min_pass_rate"],
                max_failed=options["max_failed"],
                allow_skipped=options["allow_skipped"],
                policy_version=child_gate_policy.get("version", "gate-v2"),
                policy_fingerprint=child_gate_policy.get("fingerprint", ""),
                policy_revision=options["policy_revision"],
                threshold_source=child_gate_policy.get("source", "request"),
                defer_quality_thresholds=bool(body.get("defer_quality_gate")))
            _fence_ui_write(db, child_run, user, body)
            db.commit()
            case_results.append({
                "case_id": c.id, "name": c.name, "status": c_status,
                "suite_item_id": f"ui_suite:{s.id}:item:{case_index}", "suite_index": case_index,
                "run_id": child_run.id, "child_run_id": child_run.id,
                "passed": c_passed, "failed": c_failed, "error": c_errors,
                "timeout": c_timeouts, "blocked": c_blocked,
                "total": c_total,
                "steps": step_results,
                "error_message": result.get("error") or "",
            })
        except Exception as exc:  # noqa: BLE001 结果处理异常同样收口，不留下 running
            _fail_open_ui_run(db, child_run, exc, user, body)
            _fail_open_ui_run(db, run, exc, user, body)
            raise HTTPException(500, {"code": "ui_result_processing_error",
                                      "message": _safe_ui_error(exc),
                                      "run_id": run.id, "child_run_id": child_run.id}) from exc

        if c_status not in ("success", "passed") and s.pre_fail_skip:
            # 前置用例失败且开启 pre_fail_skip：后续真实用例逐个记录为 blocked，
            # 供关键/必须执行集合判定；通用展示节点仍保留一条 skipped 说明。
            stopped = True
            remaining_ids = [int(x) for x in (s.case_ids or [])[case_index + 1:]]
            for next_offset, next_id in enumerate(remaining_ids, start=case_index + 1):
                next_index = next_offset
                next_case = db.get(m.UiCase, next_id)
                not_run.append({"case_id": next_id, "name": next_case.name if next_case else f"#{next_id}",
                                "suite_item_id": f"ui_suite:{s.id}:item:{next_index}",
                            "suite_index": next_index,
                                "status": "blocked", "error": "前置用例失败，按 pre_fail_skip 未执行",
                                "ref_type": "ui_case",
                                "target_ref": {"target_type": "ui_suite", "target_id": s.id}})
            blocked += len(remaining_ids)
            case_results.append({"case_id": None, "name": "(后续用例因前置失败跳过)",
                                 "status": "skipped", "error": ""})
            break

    try:
        if timeouts:
            run.status = "timeout"
        elif errors or (degraded and not passed):
            run.status = "error"
        elif blocked:
            run.status = "blocked"
        elif failed:
            run.status = "failed"
        elif not total:
            run.status = "blocked"
        else:
            run.status = "passed"
        run.total = total
        run.passed = passed
        run.failed = failed
        run.error = errors
        run.timeout = timeouts
        run.blocked = blocked
        run.skipped = skipped
        policy = body.get("gate_policy") or {}
        observed_cases = [{**x, "ref_type": "ui_case",
                           "target_ref": {"target_type": "ui_suite", "target_id": s.id}}
                          for x in case_results if x.get("case_id") is not None] + not_run
        gate = evaluate_gate({"passed": passed, "failed": failed, "error": errors,
                              "timeout": timeouts, "blocked": blocked, "skipped": skipped,
                              "total": total, "passed_rate": round(100 * passed / total, 2) if total else 0,
                              "case_results": observed_cases},
                             min_pass_rate=options["min_pass_rate"],
                             max_failed=options["max_failed"],
                             allow_skipped=options["allow_skipped"],
                             expected_cases=body.get("expected_cases"),
                             required_cases=body.get("required_cases"),
                             policy_version=policy.get("version", "gate-v2"),
                             policy_fingerprint=policy.get("fingerprint", ""),
                             policy_revision=options["policy_revision"],
                             threshold_source=policy.get("source", "request"),
                             defer_quality_thresholds=bool(body.get("defer_quality_gate")))
        run.gate = gate
        safe_cases = api_assets.redact_evidence(case_results, secrets=run_secrets)
        safe_not_run = api_assets.redact_evidence(not_run, secrets=run_secrets)
        run.steps = safe_cases
        # not_run 是 case 级事实（含真实 case_id/名称/blocked 原因），必须持久化；
        # 否则 CI JUnit/历史下钻只能看到一条无 ID 的 skipped 占位。
        run.context = {**(run.context or {}), "not_run": safe_not_run,
                       "case_results": safe_cases,
                       "child_run_ids": [x.get("run_id") for x in case_results if x.get("run_id")]}
        run.summary = (f"套件 {s.name}：{passed} 通过 / {failed} 失败 / {errors} 错误 / "
                       f"{timeouts} 超时 / {blocked} 阻断"
                      + ("；前置失败，后续跳过" if stopped else "")
                      + ("；UI 执行服务降级" if degraded else ""))
        run.finished_at = datetime.now()
        response = {
            "run_id": run.id, "status": run.status, "degraded": degraded,
            "child_run_ids": [x.get("run_id") for x in case_results if x.get("run_id")],
            "passed": passed, "failed": failed, "error_count": errors, "error": errors,
            "timeout": timeouts, "blocked": blocked, "skipped": skipped, "total": total,
            "cases": safe_cases, "not_run": safe_not_run, "gate": gate,
            "gate_passed": bool(gate["passed"]),
        }
        ensure_strict_json_evidence(response)
        ensure_strict_json_evidence({"gate": run.gate, "context": run.context,
                                     "steps": run.steps})
        _fence_ui_write(db, run, user, body)
        db.commit()
    except CiWriteFenceLost:
        db.rollback()
        raise
    except Exception as exc:
        # gate/证据脱敏等异常可写 error 终态；若 commit 本身故障，不能假装
        # 已成功收口：回滚并返回 500，由恢复扫描处理数据库中可能的 running。
        db.rollback()
        try:
            _fail_open_ui_run(db, run, exc, user, body)
        except CiWriteFenceLost:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise HTTPException(500, {"code": "ui_final_persistence_error",
                                      "message": _safe_ui_error(exc),
                                      "run_id": run.id}) from exc
        raise HTTPException(500, {"code": "ui_result_processing_error",
                                  "message": _safe_ui_error(exc),
                                  "run_id": run.id}) from exc

    return response


# ---------------------------------------------------------------- 生成/录制导入

def _save_converted_draft(db: Session, *, project_id: int, name: str, description: str,
                          steps: list[dict], source: dict, user: dict) -> int:
    api_assets.get_project(db, project_id, write=True, user=user)
    c = m.UiCase(project_id=project_id, name=name, description=description,
                 engine="playwright", browser="chromium", steps=steps, variables={},
                 status="draft", tags=["generated"] if source.get("kind") == "natural_language" else ["recorded"],
                 source=source, created_by=user.get("username", ""))
    c.content_hash = _hash_case(c)
    db.add(c); db.flush()
    _record_revision(db, c, {"version": 0}, "转换为 UI 草稿", user.get("username", ""))
    db.commit(); db.refresh(c)
    return c.id


@router.post("/ui-import-natural")
def import_natural_steps(body: dict = Body(...), db: Session = Depends(get_session),
                         user: dict = Depends(require_role("task", "w"))):
    text = str(body.get("text") or body.get("steps_text") or "")
    if not text.strip():
        raise HTTPException(400, "自然语言步骤为空")
    report = uiengine.normalize_natural_language(text)
    if not report["steps"]:
        raise HTTPException(400, {"message": "未生成合法步骤；请修正逐行错误", **report})
    if report["errors"] and not body.get("allow_partial", False):
        raise HTTPException(422, {"message": "存在无法转换的指令；请补全或显式允许部分导入", **report})
    saved_id = None
    if body.get("auto_save"):
        project_id = api_assets.parse_int(body.get("project_id") or 0, "project_id")
        if not project_id:
            raise HTTPException(400, "auto_save 需要 project_id")
        saved_id = _save_converted_draft(
            db, project_id=project_id, name=str(body.get("name") or "自然语言生成 UI 草稿"),
            description="由确定性自然语言步骤生成；需人工补全/核对并评审",
            steps=report["steps"], source={"kind": "natural_language",
                                           "mode": report["mode"],
                                           "conversion": {"errors": report["errors"],
                                                          "status": report["status"],
                                                          "count": report["count"]}}, user=user)
    return {**report, "case_id": saved_id, "draft": bool(saved_id), "requires_review": True}


@router.post("/ui-import-record")
def import_record(body: dict = Body(...), db: Session = Depends(get_session),
                  user: dict = Depends(require_role("task", "w"))):
    """把 Playwright codegen 录制脚本归一化为结构化 steps。

    body: {codegen: "...", project_id?: int, name?: str, auto_save?: bool}
    auto_save=true 时直接落库为新用例。
    """
    codegen = str(body.get("codegen") or "")
    if not codegen.strip():
        raise HTTPException(400, "codegen 脚本为空")
    report = uiengine.normalize_codegen_report(codegen)
    steps = report["steps"]
    if not steps:
        raise HTTPException(400, {"message": "未能从脚本中识别出可执行步骤", **report})
    if report["errors"] and not body.get("allow_partial", False):
        raise HTTPException(422, {"message": "存在无法完整转换的录制行；请修正或显式允许部分导入",
                                 **report})

    saved_id = None
    if body.get("auto_save") and body.get("project_id"):
        saved_id = _save_converted_draft(
            db, project_id=int(body["project_id"]),
            name=str(body.get("name") or "录制导入用例"),
            description="由 Playwright codegen 录制归一化生成（草稿，需人工核对并评审）",
            steps=steps,
            source={"kind": "playwright_codegen",
                    "conversion": {k: report[k] for k in ("ignored", "errors", "status", "count")}},
            user=user)

    return {**report, "case_id": saved_id,
            "draft": bool(saved_id), "requires_review": bool(saved_id)}
