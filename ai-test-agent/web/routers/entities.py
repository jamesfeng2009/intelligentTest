"""B1 业务实体血缘路由：实体 CRUD / 文档抽取 / 复核 / 血缘反查 / 改版影响面。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..db import get_session
from .. import entity_service as svc
from .auth import require_role

router = APIRouter()


@router.get("/business-entities")
def list_entities(project_id: int, status: str | None = None, db: Session = Depends(get_session),
                  user: dict = Depends(require_role("knowledge", "r"))):
    rows = svc.list_entities(db, project_id, status)
    return [svc.entity_to_dict(r) for r in rows]


@router.post("/business-entities", status_code=201)
def create_entity(body: dict, db: Session = Depends(get_session),
                  user: dict = Depends(require_role("knowledge", "w"))):
    ent = svc.create_entity(
        db, project_id=int(body["project_id"]), name=str(body.get("name", "")),
        etype=str(body.get("etype", "entity")), relations=body.get("relations") or [],
        confidence=float(body.get("confidence", 1.0)),
        source_doc_id=int(body.get("source_doc_id", 0)),
        source_chunk_id=int(body.get("source_chunk_id", 0)),
        status=str(body.get("status", "draft")),
    )
    return svc.entity_to_dict(ent)


@router.get("/business-entities/{entity_id}")
def get_entity(entity_id: int, db: Session = Depends(get_session),
               user: dict = Depends(require_role("knowledge", "r"))):
    ent = svc.get_entity(db, entity_id)
    if ent is None:
        raise HTTPException(404, "实体不存在")
    d = svc.entity_to_dict(ent)
    d["lineage"] = [svc.lineage_to_dict(r) for r in svc.lineage_for_entity(db, entity_id)]
    return d


@router.post("/business-entities/extract")
def extract_entities(body: dict, db: Session = Depends(get_session),
                     user: dict = Depends(require_role("knowledge", "w"))):
    """从知识文档 LLM 抽取实体与关系（无 key 走确定性 mock 兜底，结果默认 draft）。"""
    from core.llm import create_llm

    project_id = int(body["project_id"])
    doc_id = int(body["doc_id"])
    llm = create_llm()
    try:
        ents = svc.extract_entities_from_doc(db, project_id, doc_id, llm=llm)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"count": len(ents), "entities": [svc.entity_to_dict(e) for e in ents]}


@router.post("/business-entities/{entity_id}/review")
def review_entity(entity_id: int, body: dict, db: Session = Depends(get_session),
                  user: dict = Depends(require_role("knowledge", "w"))):
    """复核：approve→published；reject→deprecated。"""
    try:
        ent = svc.review_entity(db, entity_id, str(body.get("decision", "")))
    except ValueError as e:
        raise HTTPException(422, str(e))
    return svc.entity_to_dict(ent)


@router.get("/business-entities/{entity_id}/lineage")
def entity_lineage(entity_id: int, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("knowledge", "r"))):
    """实体详情一键反查受影响用例（断言血缘）。"""
    rows = svc.lineage_for_entity(db, entity_id)
    return [svc.lineage_to_dict(r) for r in rows]


@router.post("/business-entities/{entity_id}/touch")
def touch_entity(entity_id: int, body: dict, db: Session = Depends(get_session),
                 user: dict = Depends(require_role("knowledge", "w"))):
    """实体改版：批量把受影响用例的血缘置 pending_review（影响面平移白盒思路）。"""
    try:
        n = svc.touch_entity(db, entity_id, reason=str(body.get("reason", "实体改版")))
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"affected": n}


@router.get("/business-context")
def business_context(project_id: int, requirement: str = "", db: Session = Depends(get_session),
                     user: dict = Depends(require_role("knowledge", "r"))):
    """Context Bundle 预览：只有 published 实体进事实，待确认实体仅探索。"""
    bundle = svc.build_context_bundle(db, project_id, requirement)
    bundle["prompt_supplement"] = svc.context_prompt_supplement(bundle)
    return bundle
