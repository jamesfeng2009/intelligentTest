"""B3 置信人工审核路由：低置信/无出处断言靶向审核队列。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..db import get_session
from .. import review_service as svc
from .auth import require_role
from .. import api_assets

router = APIRouter()


@router.get("/reviews/assertions")
def list_assertion_reviews(project_id: int | None = None, db: Session = Depends(get_session),
                           user: dict = Depends(require_role("knowledge", "r"))):
    """靶向审核页：只列当前可访问项目的待确认低置信断言项。"""
    from .. import api_assets
    if project_id:
        api_assets.get_project(db, project_id, user=user)
    allowed = set(api_assets.accessible_project_ids(db, user) or [])
    if user.get("role") == "admin":
        allowed.add(0)  # 无法推导归属的历史记录仅管理员可见
    # project_id 过滤必须在旧记录归属推导之后进行，否则无 project_id 的历史项会被提前丢掉。
    rows = svc.list_pending(db, None)
    out = []
    for row in rows:
        rt = svc.get_review(db, int(row["id"]))
        pid = svc.review_project_id(db, rt)
        if pid in allowed and (not project_id or pid == project_id):
            row["project_id"] = pid
            out.append(row)
    return out


@router.post("/reviews/assertions/enqueue", status_code=201)
def enqueue_assertions(body: dict, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("knowledge", "w"))):
    """生成链路回灌：把每条断言的 confidence/source_ref 入队（低置信自动进人工）。

    body = {project_id, items:[{case_id, case_type, assertion_ref, confidence, source_ref}]}
    """
    project_id = api_assets.body_int(body, "project_id")
    api_assets.get_project(db, project_id, user=user, write=True)
    items = body.get("items", []) or []
    created = svc.enqueue_low_confidence(db, project_id, items)
    return {"queued": len(created), "ids": [r.id for r in created]}


@router.post("/reviews/assertions/{review_id}/resolve")
def resolve_assertion(review_id: int, body: dict, db: Session = Depends(get_session),
                      user: dict = Depends(require_role("knowledge", "w"))):
    try:
        rt = svc.get_review(db, review_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    from .. import api_assets
    pid = svc.review_project_id(db, rt)
    if not pid and user.get("role") != "admin":
        raise HTTPException(404, "审核项缺少可识别的项目归属")
    if pid:
        api_assets.get_project(db, pid, user=user, write=True)
    try:
        rt = svc.resolve_review(db, review_id, str(body.get("decision", "")),
                                note=str(body.get("note", "")))
    except ValueError as e:
        raise HTTPException(422, str(e))
    return {"id": rt.id, "status": rt.status}
