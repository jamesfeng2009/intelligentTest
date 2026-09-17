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

import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import models as m
from ..db import get_session
from ..storage import create_storage
from .. import uiengine
from .auth import get_current_user, require_role

router = APIRouter()

UI_SERVICE_URL = os.environ.get("AI_TEST_UI_SERVICE_URL", "http://127.0.0.1:8399").rstrip("/")
_storage = create_storage()


# ---------------------------------------------------------------- 工具

def _case_dict(c: m.UiCase) -> dict:
    return {
        "id": c.id, "project_id": c.project_id, "suite_id": c.suite_id,
        "name": c.name, "description": c.description, "engine": c.engine,
        "browser": c.browser, "steps": c.steps or [], "variables": c.variables or {},
        "status": c.status, "tags": c.tags or [], "created_by": c.created_by,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }


def _suite_dict(s: m.UiSuite) -> dict:
    return {
        "id": s.id, "project_id": s.project_id, "name": s.name,
        "description": s.description, "case_ids": s.case_ids or [],
        "variables": s.variables or {}, "pre_fail_skip": bool(s.pre_fail_skip),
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


def _ingest_evidence(step_results: list[dict], run_id: int) -> None:
    """把 ui_service 返回的本地截图/视频/GIF 文件转存到对象存储，改写为 /storage/ 链接。"""
    for st in step_results or []:
        for key in ("screenshot", "video", "gif"):
            p = st.get(key)
            if not (isinstance(p, str) and p and not p.startswith("/storage/") and os.path.isfile(p)):
                continue
            try:
                data = Path(p).read_bytes()
                ext = Path(p).suffix or ".png"
                k = _storage.put(f"ui-evidence/{run_id}/{uuid.uuid4().hex[:12]}{ext}", data)
                st[key] = "/storage/" + k
            except Exception:  # noqa: BLE001  转存失败保留原路径
                pass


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


def _new_run(db: Session, project_id: int, target_type: str, target_id: int,
             engine: str, browser: str, trigger_by: str) -> m.AssetRun:
    run = m.AssetRun(
        project_id=project_id, target_type=target_type, target_id=target_id,
        engine=engine, browser=browser, status="running",
        trigger_type="manual", trigger_by=trigger_by, started_at=datetime.now(),
    )
    db.add(run)
    db.commit()
    db.refresh(run)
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
    query = db.query(m.UiCase).order_by(m.UiCase.id.desc())
    if project_id:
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
    project_id = body.get("project_id")
    if not project_id or db.get(m.Project, project_id) is None:
        raise HTTPException(404, "项目不存在")
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "用例名称必填")
    steps = body.get("steps") or []
    errs = uiengine.validate_steps(steps)
    if errs:
        raise HTTPException(400, "步骤校验失败：" + "；".join(errs))
    c = m.UiCase(
        project_id=project_id, suite_id=int(body.get("suite_id") or 0),
        name=name, description=str(body.get("description") or ""),
        engine=str(body.get("engine") or "playwright"),
        browser=str(body.get("browser") or "chromium"),
        steps=steps, variables=body.get("variables") or {},
        status=str(body.get("status") or "draft"),
        tags=body.get("tags") or [], created_by=user.get("username", ""),
    )
    db.add(c)
    db.commit()
    db.refresh(c)
    return _case_dict(c)


@router.get("/ui-cases/{case_id}")
def get_ui_case(case_id: int, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "r"))):
    c = db.get(m.UiCase, case_id)
    if c is None:
        raise HTTPException(404, "用例不存在")
    return _case_dict(c)


@router.put("/ui-cases/{case_id}")
def update_ui_case(case_id: int, body: dict = Body(...), db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "w"))):
    c = db.get(m.UiCase, case_id)
    if c is None:
        raise HTTPException(404, "用例不存在")
    if "steps" in body:
        errs = uiengine.validate_steps(body["steps"])
        if errs:
            raise HTTPException(400, "步骤校验失败：" + "；".join(errs))
    fields = {"name", "description", "engine", "browser", "steps", "variables",
              "status", "tags", "suite_id"}
    for k, v in body.items():
        if k in fields:
            setattr(c, k, v)
    c.updated_at = datetime.now()
    db.commit()
    db.refresh(c)
    return _case_dict(c)


@router.delete("/ui-cases/{case_id}", status_code=204)
def delete_ui_case(case_id: int, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "w"))):
    c = db.get(m.UiCase, case_id)
    if c is None:
        raise HTTPException(404, "用例不存在")
    db.delete(c)
    db.commit()


# ---------------------------------------------------------------- UI 用例运行

@router.post("/ui-cases/{case_id}/run")
async def run_ui_case(case_id: int, db: Session = Depends(get_session),
                      user: dict = Depends(require_role("task", "w"))):
    c = db.get(m.UiCase, case_id)
    if c is None:
        raise HTTPException(404, "用例不存在")
    errs = uiengine.validate_steps(c.steps or [])
    if errs:
        raise HTTPException(400, "步骤校验失败：" + "；".join(errs))

    run = _new_run(db, c.project_id, "ui_case", c.id, c.engine, c.browser,
                   user.get("username", ""))

    variables = c.variables or {}
    steps = uiengine.apply_vars(c.steps or [], variables)
    base_url = uiengine.apply_vars(_derive_base_url(c), variables)

    result = await _post_ui("/api/ui/run_steps", {
        "task_id": f"ui-case-{c.id}",
        "base_url": base_url,
        "steps": steps,
        "engine": c.engine,
        "browser": c.browser,
        "timeout": 120000,
    })

    step_results = result.get("steps") or []
    _ingest_evidence(step_results, run.id)

    status = result.get("status") or "error"
    passed = sum(1 for s in step_results if s.get("status") == "passed")
    failed = sum(1 for s in step_results if s.get("status") == "failed")
    run.status = status
    run.total = len(step_results)
    run.passed = passed
    run.failed = failed
    run.steps = step_results
    run.summary = (result.get("error") or result.get("summary")
                   or f"{passed} 通过 / {failed} 失败")
    run.finished_at = datetime.now()
    db.commit()

    return {
        "run_id": run.id, "status": status, "degraded": bool(result.get("degraded")),
        "passed": passed, "failed": failed, "total": len(step_results),
        "steps": step_results, "logs": result.get("logs") or [],
        "error": result.get("error") or "", "engine": result.get("engine") or c.engine,
        "simulated": bool(result.get("simulated")),
    }


# ---------------------------------------------------------------- UI 套件 CRUD

@router.get("/ui-suites")
def list_ui_suites(project_id: int | None = None, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "r"))):
    q = db.query(m.UiSuite).order_by(m.UiSuite.id.desc())
    if project_id:
        q = q.filter_by(project_id=project_id)
    return [_suite_dict(s) for s in q.limit(200).all()]


@router.post("/ui-suites", status_code=201)
def create_ui_suite(body: dict = Body(...), db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    project_id = body.get("project_id")
    if not project_id or db.get(m.Project, project_id) is None:
        raise HTTPException(404, "项目不存在")
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "套件名称必填")
    s = m.UiSuite(
        project_id=project_id, name=name,
        description=str(body.get("description") or ""),
        case_ids=[int(x) for x in (body.get("case_ids") or [])],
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
    s = db.get(m.UiSuite, suite_id)
    if s is None:
        raise HTTPException(404, "套件不存在")
    return _suite_dict(s)


@router.put("/ui-suites/{suite_id}")
def update_ui_suite(suite_id: int, body: dict = Body(...), db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    s = db.get(m.UiSuite, suite_id)
    if s is None:
        raise HTTPException(404, "套件不存在")
    fields = {"name", "description", "case_ids", "variables", "pre_fail_skip", "engine"}
    for k, v in body.items():
        if k in fields:
            if k == "case_ids":
                v = [int(x) for x in (v or [])]
            setattr(s, k, v)
    s.updated_at = datetime.now()
    db.commit()
    db.refresh(s)
    return _suite_dict(s)


@router.delete("/ui-suites/{suite_id}", status_code=204)
def delete_ui_suite(suite_id: int, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    s = db.get(m.UiSuite, suite_id)
    if s is None:
        raise HTTPException(404, "套件不存在")
    db.delete(s)
    db.commit()


# ---------------------------------------------------------------- UI 套件运行（按序 + 变量提取 + 前置失败跳过）

@router.post("/ui-suites/{suite_id}/run")
async def run_ui_suite(suite_id: int, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("task", "w"))):
    s = db.get(m.UiSuite, suite_id)
    if s is None:
        raise HTTPException(404, "套件不存在")

    run = _new_run(db, s.project_id, "ui_suite", s.id, s.engine, "chromium",
                   user.get("username", ""))

    pool: dict[str, Any] = dict(s.variables or {})
    case_results: list[dict] = []
    total = passed = failed = 0
    degraded = False
    stopped = False

    for cid in (s.case_ids or []):
        c = db.get(m.UiCase, int(cid))
        if c is None:
            case_results.append({"case_id": cid, "name": f"#{cid}", "status": "skipped",
                                  "error": "用例不存在"})
            continue
        merged = {**pool, **(c.variables or {})}
        steps = uiengine.apply_vars(c.steps or [], merged)
        base_url = uiengine.apply_vars(_derive_base_url(c), merged)

        result = await _post_ui("/api/ui/run_steps", {
            "task_id": f"ui-suite-{s.id}-case-{c.id}",
            "base_url": base_url, "steps": steps,
            "engine": s.engine or c.engine, "browser": c.browser, "timeout": 120000,
        })

        step_results = result.get("steps") or []
        _ingest_evidence(step_results, run.id)
        c_status = result.get("status") or "error"
        c_passed = sum(1 for x in step_results if x.get("status") == "passed")
        c_failed = sum(1 for x in step_results if x.get("status") == "failed")
        total += len(step_results)
        passed += c_passed
        failed += c_failed
        if result.get("degraded"):
            degraded = True

        # case 间变量提取：把步骤里 extract 出来的值并入变量池供后续用例引用
        for x in step_results:
            ext = x.get("extracted")
            if isinstance(ext, dict):
                pool.update({str(k): v for k, v in ext.items()})

        case_results.append({
            "case_id": c.id, "name": c.name, "status": c_status,
            "passed": c_passed, "failed": c_failed,
            "steps": step_results, "error": result.get("error") or "",
        })

        if c_status not in ("success", "passed") and s.pre_fail_skip:
            # 前置用例失败且开启 pre_fail_skip：后续用例整体跳过
            stopped = True
            case_results.append({"case_id": None, "name": "(后续用例因前置失败跳过)",
                                 "status": "skipped", "error": ""})
            break

    if degraded and failed == 0 and passed == 0:
        run.status = "degraded"
    elif failed > 0:
        run.status = "failed"
    else:
        run.status = "success"
    run.total = total
    run.passed = passed
    run.failed = failed
    run.steps = case_results
    run.summary = (f"套件 {s.name}：{passed} 通过 / {failed} 失败"
                  + ("；前置失败，后续跳过" if stopped else "")
                  + ("；UI 执行服务降级" if degraded else ""))
    run.finished_at = datetime.now()
    db.commit()

    return {
        "run_id": run.id, "status": run.status, "degraded": degraded,
        "passed": passed, "failed": failed, "total": total,
        "cases": case_results, "variables": pool,
    }


# ---------------------------------------------------------------- codegen 录制导入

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
    steps = uiengine.normalize_codegen_to_steps(codegen)
    if not steps:
        raise HTTPException(400, "未能从脚本中识别出可执行步骤（支持 goto/click/fill/select/hover）")

    saved_id = None
    if body.get("auto_save") and body.get("project_id"):
        project_id = int(body["project_id"])
        if db.get(m.Project, project_id) is None:
            raise HTTPException(404, "项目不存在")
        c = m.UiCase(
            project_id=project_id,
            name=str(body.get("name") or "录制导入用例"),
            description="由 Playwright codegen 录制归一化生成",
            engine="playwright", browser="chromium",
            steps=steps, variables={}, status="draft",
            tags=["recorded"], created_by=user.get("username", ""),
        )
        db.add(c)
        db.commit()
        db.refresh(c)
        saved_id = c.id

    return {"steps": steps, "count": len(steps), "case_id": saved_id}
