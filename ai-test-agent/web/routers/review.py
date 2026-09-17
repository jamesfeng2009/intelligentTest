"""B3 置信人工审核路由：低置信/无出处断言靶向审核队列。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..db import get_session
from .. import review_service as svc
from .auth import require_role

router = APIRouter()


@router.get("/reviews/assertions")
def list_assertion_reviews(project_id: int | None = None, db: Session = Depends(get_session),
                           user: dict = Depends(require_role("knowledge", "r"))):
    """靶向审核页：只列待确认（pending）的低置信断言项。"""
    return svc.list_pending(db, project_id)


@router.post("/reviews/assertions/enqueue", status_code=201)
def enqueue_assertions(body: dict, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("knowledge", "w"))):
    """生成链路回灌：把每条断言的 confidence/source_ref 入队（低置信自动进人工）。

    body = {project_id, items:[{case_id, case_type, assertion_ref, confidence, source_ref}]}
    """
    project_id = int(body["project_id"])
    items = body.get("items", []) or []
    created = svc.enqueue_low_confidence(db, project_id, items)
    return {"queued": len(created), "ids": [r.id for r in created]}


@router.post("/reviews/assertions/{review_id}/resolve")
def resolve_assertion(review_id: int, body: dict, db: Session = Depends(get_session),
                      user: dict = Depends(require_role("knowledge", "w"))):
    try:
        rt = svc.resolve_review(db, review_id, str(body.get("decision", "")),
                                note=str(body.get("note", "")))
    except ValueError as e:
        raise HTTPException(422, str(e))
    return {"id": rt.id, "status": rt.status}
