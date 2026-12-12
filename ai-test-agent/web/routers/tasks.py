"""任务与报告路由（T33/T34/T38）：创建向导提交 / 列表 / 详情 / 报告。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import queue
from ..db import get_session
from ..models import Report, Repository, Task
from ..schemas import ReportOut, TaskIn, TaskOut
from .auth import require_role

router = APIRouter()


def _freeze_task_input(db, project_id: int, meta: dict, user: dict) -> dict:
    """校验并物化 API 输入；创建和显式覆盖重试共用，避免旧快照残留。"""
    if not meta.get("spec_id"):
        return meta
    from web import api_assets, models as m
    from web.api_assets import get_owned, validate_auth, validate_environment
    from web.api_specs import content_hash, normalize_endpoints
    from pathlib import Path
    from core.config import get_settings
    import json

    spec = get_owned(db, m.ApiSpec, int(meta["spec_id"]), project_id, "规格", user=user)
    environment_id = int(meta.get("environment_id") or 0)
    env = validate_environment(db, project_id, environment_id, user=user)
    validate_auth(db, project_id, int(meta.get("auth_id") or 0), user=user)
    endpoints = normalize_endpoints(spec.content or {}, meta.get("endpoint_keys") or None)
    if not endpoints:
        raise HTTPException(400, "所选接口范围为空")
    if any(ep["method"] in ("POST", "PUT", "PATCH", "DELETE") for ep in endpoints) \
            and meta.get("confirm_write_scope") is not True:
        raise HTTPException(409, "范围包含写接口，请确认仅在授权测试环境执行（confirm_write_scope=true）")
    artifact_dir = Path(get_settings().artifacts_dir) / "task_inputs"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    input_path = artifact_dir / f"spec_{spec.id}_{content_hash(spec.content or {})[:12]}.json"
    if not input_path.exists():
        input_path.write_text(json.dumps(spec.content, ensure_ascii=False, indent=2), encoding="utf-8")
    meta["openapi_path"] = str(input_path)
    meta["spec_hash"] = spec.content_hash
    meta["input_snapshot"] = {
        "spec_id": spec.id, "spec_hash": spec.content_hash, "spec_version": spec.version,
        "openapi_path": str(input_path), "environment_id": environment_id,
        "base_url": meta.get("base_url") or (env.base_url if env else ""),
        "auth_id": int(meta.get("auth_id") or 0),
        "endpoint_keys": [x["endpoint_id"] for x in endpoints],
        "variables": api_assets.freeze_variables((env.variables if env else {}) or {},
                                                  "environment", environment_id),
        "project_variables": {
            row.key: (f"secret://pool/{row.id}/{row.key}" if api_assets.is_secret_key(row.key)
                      else row.value)
            for row in db.query(m.ApiVariablePool).filter_by(project_id=project_id).all()
            if not row.environment_id
        },
        "gate": meta.get("gate") or {"version": "p0-v1", "min_pass_rate": 100,
                                      "max_failed": 0, "allow_skipped": False},
        "generation_options": meta.get("generation_options") or {},
    }
    if not meta.get("base_url") and env:
        meta["base_url"] = env.base_url or ""
    return meta


@router.post("/tasks", response_model=TaskOut, status_code=201)
def create_task(body: TaskIn, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "w"))):
    meta = dict(body.meta or {})
    # P0-04/05/06：规格物化为任务输入快照；不把密钥写入 meta。
    from web import api_assets
    project_id = int(body.project_id or 0)
    api_assets.get_project(db, project_id, user=user, write=True)
    if body.repo_id:
        api_assets.get_owned(db, Repository, int(body.repo_id), project_id,
                             label="仓库", write=True, user=user)
    meta = _freeze_task_input(db, project_id, meta, user)
    t = Task(
        project_id=body.project_id,
        repo_id=body.repo_id,
        title=body.title,
        task_type=body.task_type,
        requirement=body.requirement,
        scope=body.scope,
        status="pending",
        meta=meta,
    )
    db.add(t)
    db.commit()
    db.refresh(t)
    # 入队执行（返回后异步跑，前端轮询状态）；用户自填 LLM 配置仅随任务传递，不入库
    queue.enqueue(t.id, llm_api_key=body.llm_api_key,
                  llm_base_url=body.llm_base_url, llm_model=body.llm_model)
    return t


@router.get("/tasks", response_model=list[TaskOut])
def list_tasks(project_id: int | None = None, status_: str | None = None, limit: int = 50,
               db: Session = Depends(get_session), user: dict = Depends(require_role("task", "r"))):
    from web import api_assets
    allowed = api_assets.accessible_project_ids(db, user)
    if project_id:
        api_assets.get_project(db, project_id, user=user)
        allowed = [project_id]
    q = db.query(Task).filter(Task.project_id.in_(allowed or [-1])).order_by(Task.id.desc())
    if project_id:
        q = q.filter_by(project_id=project_id)
    if status_:
        q = q.filter_by(status=status_)
    return q.limit(limit).all()


@router.get("/tasks/{task_id}", response_model=TaskOut)
def get_task(task_id: int, db: Session = Depends(get_session),
             user: dict = Depends(require_role("task", "r"))):
    t = db.get(Task, task_id)
    if t is None:
        raise HTTPException(404, "任务不存在")
    from web import api_assets
    api_assets.get_project(db, t.project_id, user=user)
    return t


@router.post("/tasks/{task_id}/retry", response_model=TaskOut)
def retry_task(task_id: int, body: dict | None = None, db: Session = Depends(get_session),
               user: dict = Depends(require_role("task", "w"))):
    t = db.get(Task, task_id)
    if t is None:
        raise HTTPException(404, "任务不存在")
    from web import api_assets
    api_assets.get_project(db, t.project_id, user=user, write=True)
    if t.status in {"pending", "running"}:
        raise HTTPException(409, "任务仍在排队或执行，不能并发重试；请等待终态")
    # 默认原样复用输入快照；只有显式 override_input=true 才允许重建配置。
    overrides = (body or {}).get("meta") if isinstance(body, dict) else None
    if overrides and (body or {}).get("override_input"):
        merged = {**(t.meta or {}), **overrides}
        # 显式覆盖必须重新校验并生成新快照；删除旧 input_snapshot 防止静默沿用旧规格。
        merged.pop("input_snapshot", None)
        t.meta = _freeze_task_input(db, t.project_id, merged, user)
    from sqlalchemy import update
    claimed = db.execute(update(Task).where(
        Task.id == t.id,
        Task.status.notin_(["pending", "running"]),
        Task.run_generation == t.run_generation,
    ).values(status="pending", error="", result={}, review_status="none",
             run_generation=Task.run_generation + 1, worker_owner="",
             started_at=None, finished_at=None,
             **({"meta": t.meta} if overrides and (body or {}).get("override_input") else {})))
    db.commit()
    if claimed.rowcount != 1:
        raise HTTPException(409, "任务状态已被其他请求变更，请刷新后重试")
    db.expire_all()
    t = db.get(Task, task_id)
    key = (body or {}).get("llm_api_key") if isinstance(body, dict) else None
    base_url = (body or {}).get("llm_base_url") if isinstance(body, dict) else None
    model = (body or {}).get("llm_model") if isinstance(body, dict) else None
    queue.enqueue(t.id, llm_api_key=key, llm_base_url=base_url, llm_model=model)
    return t


@router.get("/tasks/{task_id}/reports", response_model=list[ReportOut])
def task_reports(task_id: int, db: Session = Depends(get_session),
                 user: dict = Depends(require_role("report", "r"))):
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    from web import api_assets
    api_assets.get_project(db, task.project_id, user=user)
    return db.query(Report).filter_by(task_id=task_id).order_by(Report.id).all()


@router.get("/tasks/{task_id}/delivery")
def task_delivery(task_id: int, db: Session = Depends(get_session),
                  user: dict = Depends(require_role("task", "r"))):
    """交付链路证据视图（Inspector 借鉴 A）：Intent→Process→Output 一次交付聚合。

    返回需求(Intent)、状态机/审批/Trace(Process)、报告/失败分类/缺陷(Output)，
    并标注 linked / candidate 证据（证据不足时保留候选，不自动补全链路）。
    """
    from eval.delivery import build_delivery

    t = db.get(Task, task_id)
    if t is None:
        raise HTTPException(404, "任务不存在")
    from web import api_assets
    api_assets.get_project(db, t.project_id, user=user)
    return build_delivery(db, t)


@router.get("/reports", response_model=list[ReportOut])
def list_reports(project_id: int | None = None, limit: int = 50,
                 db: Session = Depends(get_session),
                 user: dict = Depends(require_role("report", "r"))):
    from web import api_assets
    allowed = api_assets.accessible_project_ids(db, user)
    if project_id:
        api_assets.get_project(db, project_id, user=user)
        allowed = [project_id]
    task_ids = [row[0] for row in db.query(Task.id).filter(
        Task.project_id.in_(allowed + [0] if allowed else [0, -1])).all()]
    if not task_ids:
        return []
    q = db.query(Report).filter(Report.task_id.in_(task_ids))
    return q.order_by(Report.id.desc()).limit(limit).all()


@router.get("/reports/{report_id}", response_model=ReportOut)
def get_report(report_id: int, db: Session = Depends(get_session),
               user: dict = Depends(require_role("report", "r"))):
    r = db.get(Report, report_id)
    if r is None:
        raise HTTPException(404, "报告不存在")
    task = db.get(Task, r.task_id) if r.task_id else None
    if task is None:
        raise HTTPException(404, "报告关联任务不存在或不可访问")
    from web import api_assets
    api_assets.get_project(db, task.project_id, user=user)
    return r
