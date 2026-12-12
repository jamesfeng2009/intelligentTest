"""P2-03 追溯矩阵、覆盖率和变更影响 API。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from web import api_assets, models as m, traceability as tr
from web.db import get_session
from web.routers.auth import require_role

router = APIRouter()


def _requirement_dict(row: m.RequirementItem) -> dict:
    return {"id": row.id, "project_id": row.project_id, "req_key": row.req_key,
            "title": row.title, "description": row.description,
            "source_doc_id": row.source_doc_id, "source_ref": row.source_ref,
            "version": row.version, "content_hash": row.content_hash,
            "status": row.status, "updated_at": str(row.updated_at)}


def _impact_dict(row: m.ChangeImpact, include_items: bool = True) -> dict:
    return {"id": row.id, "project_id": row.project_id, "kind": row.kind,
            "requirement_id": row.requirement_id, "base_spec_id": row.base_spec_id,
            "target_spec_id": row.target_spec_id, "base_hash": row.base_hash,
            "target_hash": row.target_hash, "changes": row.changes or [],
            "items": row.items or [] if include_items else [],
            "status": row.status, "created_by": row.created_by,
            "created_at": str(row.created_at), "confirmed_at": str(row.confirmed_at)}


@router.post("/trace/requirements", status_code=201)
def upsert_requirement(body: dict, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("task", "w"))):
    raw_project_id = body.get("project_id")
    project_id = api_assets.parse_int(0 if raw_project_id in (None, "") else raw_project_id,
                                      "project_id")
    api_assets.get_project(db, project_id, write=True, user=user)
    req_key = str(body.get("req_key") or body.get("requirement_id") or "").strip()
    if not req_key:
        raise HTTPException(400, "req_key 必填")
    row = db.query(m.RequirementItem).filter_by(project_id=project_id, req_key=req_key).first()
    if row is None:
        row = m.RequirementItem(project_id=project_id, req_key=req_key,
                                created_by=user.get("username", ""))
        db.add(row)
    for field in ("title", "description", "source_ref"):
        if field in body:
            setattr(row, field, str(body.get(field) or ""))
    if "source_doc_id" in body:
        raw_doc_id = body.get("source_doc_id")
        source_doc_id = api_assets.parse_int(0 if raw_doc_id in (None, "") else raw_doc_id,
                                             "source_doc_id")
        if source_doc_id:
            doc = db.get(m.KnowledgeDoc, source_doc_id)
            if doc is None or doc.project_id != project_id:
                raise HTTPException(404, "来源文档不存在或不属于当前项目")
        row.source_doc_id = source_doc_id
    if "version" in body:
        row.version = str(body.get("version") or "1")
    row.content_hash = tr.stable_hash({"key": req_key, "title": row.title,
                                       "description": row.description, "version": row.version})
    # 先解析并验证全部关联，再 flush/commit；非法 case 不得留下已提交需求。
    endpoint_ids: list[int] = []
    if body.get("endpoint_ids") is not None:
        raw_endpoint_ids = body.get("endpoint_ids")
        if not isinstance(raw_endpoint_ids, list):
            raise HTTPException(400, "endpoint_ids 必须是数组")
        endpoint_ids = [api_assets.parse_int(x, "endpoint_id", minimum=1)
                        for x in raw_endpoint_ids]
    case_ids: list[int] = []
    if body.get("case_ids") is not None:
        raw_case_ids = body.get("case_ids")
        if not isinstance(raw_case_ids, list):
            raise HTTPException(400, "case_ids 必须是数组")
        case_ids = [api_assets.parse_int(x, "case_id", minimum=1) for x in raw_case_ids]
    valid_cases = db.query(m.ApiCase).filter(m.ApiCase.project_id == project_id,
                                             m.ApiCase.id.in_(case_ids)).all() if case_ids else []
    if case_ids and len(valid_cases) != len(set(case_ids)):
        raise HTTPException(404, "一个或多个用例不存在或不属于当前项目")
    db.flush()
    if endpoint_ids is not None and body.get("endpoint_ids") is not None:
        tr.sync_requirement_endpoints(db, row, endpoint_ids)
    if body.get("case_ids") is not None:
        if len(valid_cases) != len(set(case_ids)):
            raise HTTPException(404, "一个或多个用例不存在或不属于当前项目")
        for case in valid_cases:
            tr._upsert_link(db, project_id, "requirement_case",
                            {"requirement_id": row.id, "case_id": case.id},
                            requirement_id=row.id, case_id=case.id,
                            case_version=case.version, content_hash=case.content_hash,
                            is_current=True)
    db.commit()
    return _requirement_dict(row)


@router.get("/trace/requirements")
def list_requirements(project_id: int, db: Session = Depends(get_session),
                      user: dict = Depends(require_role("task", "r"))):
    api_assets.get_project(db, project_id, user=user)
    rows = db.query(m.RequirementItem).filter_by(project_id=project_id).order_by(
        m.RequirementItem.id.asc()).all()
    return [_requirement_dict(x) for x in rows]


@router.post("/trace/sync")
def sync_traceability(body: dict, db: Session = Depends(get_session),
                      user: dict = Depends(require_role("task", "w"))):
    project_id = api_assets.body_int(body, "project_id")
    api_assets.get_project(db, project_id, write=True, user=user)
    # 从 P2-01 批次补建需求条目；已有 req_key 不覆盖人工维护的标题/描述。
    batches = db.query(m.ScenarioBatch).filter_by(project_id=project_id).all()
    req_by_key = {x.req_key: x for x in db.query(m.RequirementItem).filter_by(project_id=project_id).all()}
    for batch in batches:
        for scenario in batch.scenarios or []:
            # 场景没有明确需求编号时只保留 scenario_case 边，不把“场景”
            # 伪装成一条已确认需求，避免需求覆盖率分母虚增/虚降。
            key = str(scenario.get("requirement_id") or "").strip()
            if not key:
                continue
            req = req_by_key.get(key)
            if req is None:
                req = m.RequirementItem(
                    project_id=project_id, req_key=key,
                    title=str(scenario.get("name") or batch.requirement or key)[:300],
                    description=batch.requirement or "", source_ref=f"scenario_batch:{batch.id}",
                    version=str((batch.retrieval or [{}])[0].get("version") if batch.retrieval else "1"),
                    content_hash=tr.stable_hash({"key": key, "description": batch.requirement}),
                    created_by=user.get("username", ""))
                db.add(req); db.flush(); req_by_key[key] = req
    cases = db.query(m.ApiCase).filter_by(project_id=project_id).all()
    for case in cases:
        source = case.source or {}
        req = None
        if source.get("requirement_db_id"):
            req = db.query(m.RequirementItem).filter_by(
                id=int(source["requirement_db_id"]), project_id=project_id).first()
        elif source.get("requirement_id"):
            req = req_by_key.get(str(source["requirement_id"]))
        if req is not None:
            case.source = {**source, "requirement_db_id": req.id}
        elif source.get("requirement_db_id"):
            case.source = {**source, "requirement_db_id": 0}
        tr.sync_case_links(db, case)
    db.commit()
    return {"project_id": project_id, "requirements": len(req_by_key), "cases": len(cases),
            "idempotent": True}


@router.get("/trace/coverage")
def get_coverage(project_id: int, db: Session = Depends(get_session),
                 user: dict = Depends(require_role("task", "r"))):
    api_assets.get_project(db, project_id, user=user)
    # 查询前同步当前用例；只更新派生 links，不改用例内容/hash。
    for case in db.query(m.ApiCase).filter_by(project_id=project_id).all():
        tr.sync_case_links(db, case)
    db.commit()
    return tr.coverage(db, project_id)


@router.get("/trace/matrix")
def get_matrix(project_id: int, requirement_id: int = 0, endpoint_id: int = 0,
               case_id: int = 0, run_id: int = 0, limit: int = 200,
               db: Session = Depends(get_session),
               user: dict = Depends(require_role("task", "r"))):
    api_assets.get_project(db, project_id, user=user)
    query = db.query(m.TraceLink).filter_by(project_id=project_id)
    if requirement_id:
        query = query.filter_by(requirement_id=requirement_id)
    if endpoint_id:
        query = query.filter_by(endpoint_id=endpoint_id)
    if case_id:
        query = query.filter_by(case_id=case_id)
    if run_id:
        query = query.filter_by(run_id=run_id)
    rows = query.order_by(m.TraceLink.id.desc()).limit(min(max(limit, 1), 1000)).all()
    case_ids = sorted({x.case_id for x in rows if x.case_id})
    req_ids = sorted({x.requirement_id for x in rows if x.requirement_id})
    run_ids = sorted({x.run_id for x in rows if x.run_id})
    cases = db.query(m.ApiCase).filter(m.ApiCase.project_id == project_id,
                                       m.ApiCase.id.in_(case_ids)).all() if case_ids else []
    reqs = db.query(m.RequirementItem).filter(m.RequirementItem.project_id == project_id,
                                              m.RequirementItem.id.in_(req_ids)).all() if req_ids else []
    runs = db.query(m.AssetRun).filter(m.AssetRun.project_id == project_id,
                                        m.AssetRun.id.in_(run_ids)).all() if run_ids else []
    suite_ids = sorted({x.suite_id for x in rows if x.suite_id})
    suites = db.query(m.ApiSuite).filter(m.ApiSuite.project_id == project_id,
                                         m.ApiSuite.id.in_(suite_ids)).all() if suite_ids else []
    return {
        "links": [{"id": x.id, "type": x.link_type, "requirement_id": x.requirement_id,
                   "endpoint_id": x.endpoint_id, "scenario_batch_id": x.scenario_batch_id,
                   "case_id": x.case_id, "case_version": x.case_version,
                   "content_hash": x.content_hash, "suite_id": x.suite_id, "run_id": x.run_id,
                   "defect_ref": x.defect_ref, "spec_id": x.spec_id, "spec_hash": x.spec_hash,
                   "is_current": x.is_current, "metadata": x.metadata_json or {}} for x in rows],
        "cases": [{"id": x.id, "name": x.name, "status": x.status, "version": x.version,
                   "content_hash": x.content_hash, "deleted": False} for x in cases],
        "deleted_case_ids": sorted(set(case_ids) - {x.id for x in cases}),
        "requirements": [_requirement_dict(x) for x in reqs],
        "suites": [{"id": x.id, "name": x.name, "status": x.status} for x in suites],
        "runs": [{"id": x.id, "status": x.status, "case_id": x.target_id,
                  "report_url": f"/api/asset-runs/{x.id}/report"} for x in runs],
    }


@router.get("/trace/cases/{case_id}")
def get_case_trace(case_id: int, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "r"))):
    case = db.get(m.ApiCase, case_id)
    if case is None:
        raise HTTPException(404, "用例不存在")
    api_assets.get_project(db, case.project_id, user=user)
    return tr.case_trace(db, case.project_id, case_id)


@router.post("/trace/defects", status_code=201)
def link_defect(body: dict, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "w"))):
    project_id = api_assets.body_int(body, "project_id")
    api_assets.get_project(db, project_id, write=True, user=user)
    case_id = api_assets.body_int(body, "case_id")
    defect_ref = str(body.get("defect_ref") or "").strip()
    case = db.query(m.ApiCase).filter_by(project_id=project_id, id=case_id).first()
    if case is None or not defect_ref:
        raise HTTPException(404 if case is None else 400, "用例不存在或 defect_ref 为空")
    source = {**(case.source or {}), "defect_refs": sorted(set(
        (case.source or {}).get("defect_refs") or []) | {defect_ref})}
    case.source = source
    tr.sync_case_links(db, case)
    if body.get("run_id"):
        run_id = api_assets.body_int(body, "run_id", minimum=1)
        run = db.query(m.AssetRun).filter_by(project_id=project_id, id=run_id).first()
        if run is None:
            raise HTTPException(404, "运行不存在")
        tr._upsert_link(db, project_id, "run_defect",
                        {"run_id": run.id, "defect": defect_ref}, run_id=run.id,
                        case_id=case.id, defect_ref=defect_ref, is_current=False)
    db.commit()
    return {"case_id": case.id, "defect_refs": source["defect_refs"]}


@router.post("/trace/impacts/spec", status_code=201)
def analyze_spec_impact(body: dict, db: Session = Depends(get_session),
                        user: dict = Depends(require_role("task", "w"))):
    project_id = api_assets.body_int(body, "project_id")
    api_assets.get_project(db, project_id, write=True, user=user)
    base = api_assets.get_owned(
        db, m.ApiSpec, api_assets.body_int(body, "base_spec_id"),
        project_id, "基准规格", write=True, user=user)
    target = api_assets.get_owned(
        db, m.ApiSpec, api_assets.body_int(body, "target_spec_id"),
        project_id, "目标规格", write=True, user=user)
    if base.id == target.id:
        raise HTTPException(400, "基准与目标规格不能相同")
    row = tr.analyze_spec_change(db, project_id, base, target, user.get("username", ""))
    return _impact_dict(row)


@router.post("/trace/impacts/requirement", status_code=201)
def analyze_requirement_impact(body: dict, db: Session = Depends(get_session),
                               user: dict = Depends(require_role("task", "w"))):
    project_id = api_assets.body_int(body, "project_id")
    api_assets.get_project(db, project_id, write=True, user=user)
    req = db.query(m.RequirementItem).filter_by(
        project_id=project_id,
        id=api_assets.body_int(body, "requirement_id")).first()
    if req is None:
        raise HTTPException(404, "需求不存在")
    old_hash = req.content_hash
    if body.get("content") is not None or body.get("title") is not None or body.get("version") is not None:
        if body.get("title") is not None:
            req.title = str(body["title"])
        if body.get("description") is not None:
            req.description = str(body["description"])
        if body.get("version") is not None:
            req.version = str(body["version"])
        req.content_hash = tr.stable_hash({"key": req.req_key, "title": req.title,
                                           "description": req.description, "version": req.version})
        req.status = "changed"
    if old_hash == req.content_hash and not body.get("force"):
        raise HTTPException(409, "需求内容未变化；如需重新分析请传 force=true")
    case_ids = {x.case_id for x in db.query(m.TraceLink).filter_by(
        project_id=project_id, requirement_id=req.id, is_current=True).all() if x.case_id}
    cases = db.query(m.ApiCase).filter(m.ApiCase.id.in_(case_ids)).all() if case_ids else []
    items = [{"case_id": c.id, "name": c.name, "version": c.version,
              "content_hash": c.content_hash, "status": tr.NEEDS_REVIEW,
              "affected": [{"requirement_id": req.id, "req_key": req.req_key}],
              "assertions": [], "confirmed_by": "", "confirmed_at": "", "note": ""} for c in cases]
    analysis_key = tr._key({"kind": "requirement", "req": req.id, "old": old_hash,
                            "new": req.content_hash})
    row = db.query(m.ChangeImpact).filter_by(project_id=project_id, analysis_key=analysis_key).first()
    if row is None:
        row = m.ChangeImpact(project_id=project_id, analysis_key=analysis_key,
                             kind="requirement", requirement_id=req.id, base_hash=old_hash,
                             target_hash=req.content_hash, created_by=user.get("username", ""))
        db.add(row)
    row.changes = [{"kind": "requirement_changed", "requirement_id": req.id,
                    "req_key": req.req_key, "before_hash": old_hash, "after_hash": req.content_hash}]
    row.items = items
    row.status = "pending" if items else "confirmed"
    db.commit(); db.refresh(row)
    return _impact_dict(row)


@router.get("/trace/impacts")
def list_impacts(project_id: int, status: str = "", db: Session = Depends(get_session),
                 user: dict = Depends(require_role("task", "r"))):
    api_assets.get_project(db, project_id, user=user)
    query = db.query(m.ChangeImpact).filter_by(project_id=project_id)
    if status:
        query = query.filter_by(status=status)
    rows = query.order_by(m.ChangeImpact.id.desc()).limit(200).all()
    return [_impact_dict(x, include_items=False) for x in rows]


@router.get("/trace/impacts/{impact_id}")
def get_impact(impact_id: int, db: Session = Depends(get_session),
               user: dict = Depends(require_role("task", "r"))):
    row = db.get(m.ChangeImpact, impact_id)
    if row is None:
        raise HTTPException(404, "影响分析不存在")
    api_assets.get_project(db, row.project_id, user=user)
    return _impact_dict(row)


@router.post("/trace/impacts/{impact_id}/confirm")
def confirm_impact(impact_id: int, body: dict, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "w"))):
    row = db.get(m.ChangeImpact, impact_id)
    if row is None:
        raise HTTPException(404, "影响分析不存在")
    api_assets.get_project(db, row.project_id, write=True, user=user)
    try:
        row = tr.confirm_impact(db, row.project_id, row,
                                api_assets.body_int(body, "case_id"),
                                user.get("username", ""), str(body.get("note") or ""))
    except KeyError:
        raise HTTPException(404, "影响项中不存在该用例")
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return _impact_dict(row)
