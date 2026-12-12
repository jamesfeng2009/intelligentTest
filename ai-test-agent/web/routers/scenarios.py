"""P2-01 场景生成、事实校验、评测和受控导入 API。"""
from __future__ import annotations

import copy
import re
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from agents import scenario_generator as gen
from web import api_assets
from web import models as m
from web.db import get_session
from web.routers.auth import require_role

router = APIRouter()


def _spec_and_facts(db: Session, project_id: int, spec_id: int, user: dict) -> tuple[m.ApiSpec, dict]:
    spec = api_assets.get_owned(db, m.ApiSpec, spec_id, project_id, "规格", write=True, user=user)
    facts = gen.spec_facts(spec.content or {})
    return spec, facts


def _batch_dict(row: m.ScenarioBatch) -> dict:
    return {
        "id": row.id, "project_id": row.project_id, "spec_id": row.spec_id,
        "requirement": row.requirement, "model": row.model, "model_kind": row.model_kind,
        "prompt_version": row.prompt_version, "prompt_hash": row.prompt_hash,
        "dataset_version": row.dataset_version, "spec_hash": row.spec_hash,
        "knowledge_snapshot_hash": row.knowledge_snapshot_hash,
        "retrieval": row.retrieval or [], "status": row.status,
        "scenarios": row.scenarios or [], "issues": row.issues or [],
        "created_by": row.created_by, "created_at": str(row.created_at),
    }


def _evaluation_dict(row: m.ScenarioEvaluation) -> dict:
    return {
        "id": row.id, "project_id": row.project_id,
        "dataset_version": row.dataset_version, "model": row.model,
        "model_kind": row.model_kind, "prompt_version": row.prompt_version,
        "spec_hash": row.spec_hash, "knowledge_snapshot_hash": row.knowledge_snapshot_hash,
        "metrics": row.metrics or {}, "results": row.results or [],
        "metadata": row.eval_metadata or {}, "created_by": row.created_by,
        "created_at": str(row.created_at),
    }


@router.post("/scenario-batches", status_code=201)
def create_scenario_batch(body: dict, db: Session = Depends(get_session),
                          user: dict = Depends(require_role("task", "w"))):
    raw_project_id = body.get("project_id")
    project_id = api_assets.parse_int(0 if raw_project_id in (None, "") else raw_project_id,
                                      "project_id")
    api_assets.get_project(db, project_id, write=True, user=user)
    raw_spec_id = body.get("spec_id")
    spec_id = api_assets.parse_int(0 if raw_spec_id in (None, "") else raw_spec_id, "spec_id")
    spec, facts = _spec_and_facts(db, project_id, spec_id, user)
    requirement = str(body.get("requirement") or "").strip()
    if not requirement:
        raise HTTPException(400, "需求/测试目标必填")
    dataset_version = str(body.get("dataset_version") or "")
    prompt_version = str(body.get("prompt_version") or gen.PROMPT_VERSION)
    model_kind = str(body.get("model_kind") or gen.MODEL_KIND)
    if model_kind not in ("mock", "real"):
        raise HTTPException(400, "model_kind 仅支持 mock/real")
    # 真实模型尚未接入；禁止把未知生成器标成 real。
    if model_kind == "real":
        raise HTTPException(501, "真实模型场景生成器未配置；本轮仅提供 mock-rule-v1 可复现基线")
    dataset = gen.load_dataset()
    sample = {"id": "ad-hoc", "requirement": requirement, "mutations": [],
              "external_variables": body.get("external_variables") or ["username", "password"]}
    scenario, issues, retrieval = gen.generate_sample(
        db, project_id, sample, {**dataset, "requirement": requirement}, facts)
    khash, _ = gen.knowledge_snapshot(db, project_id)
    all_issues = [{**i, "sample_id": scenario["sample_id"]} for i in issues]
    row = m.ScenarioBatch(
        project_id=project_id, spec_id=spec.id, requirement=requirement,
        model=gen.MODEL, model_kind="mock", prompt_version=prompt_version,
        prompt_hash=gen.stable_hash({"prompt_version": prompt_version, "requirement": requirement,
                                     "dataset_version": dataset_version}),
        dataset_version=dataset_version, spec_hash=spec.content_hash or gen.stable_hash(spec.content),
        knowledge_snapshot_hash=khash,
        retrieval=scenario["sources"], status="needs_confirmation" if issues else "draft",
        scenarios=[scenario], issues=all_issues, created_by=user.get("username", ""))
    db.add(row); db.commit(); db.refresh(row)
    return _batch_dict(row)


@router.get("/scenario-batches")
def list_scenario_batches(project_id: int, db: Session = Depends(get_session),
                          user: dict = Depends(require_role("task", "r"))):
    api_assets.get_project(db, project_id, user=user)
    rows = db.query(m.ScenarioBatch).filter_by(project_id=project_id).order_by(m.ScenarioBatch.id.desc()).limit(100).all()
    return [{"id": x.id, "spec_id": x.spec_id, "requirement": x.requirement,
             "model": x.model, "model_kind": x.model_kind, "status": x.status,
             "issue_count": len(x.issues or []), "dataset_version": x.dataset_version,
             "created_at": str(x.created_at)} for x in rows]


@router.get("/scenario-batches/{bid}")
def get_scenario_batch(bid: int, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("task", "r"))):
    row = api_assets.get_owned(db, m.ScenarioBatch, bid, label="场景批次", user=user)
    return _batch_dict(row)


@router.post("/scenario-batches/{bid}/import")
def import_scenario(bid: int, body: dict, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    """只允许导入已通过事实/依赖校验的场景，且永远为 draft。

    indexes 可选择同批次中的场景；当前每批一个场景，仍保留批量协议。
    """
    batch = api_assets.get_owned(db, m.ScenarioBatch, bid, label="场景批次", write=True, user=user)
    api_assets.validate_environment(db, batch.project_id, int(body.get("environment_id") or 0), user=user)
    indexes = body.get("indexes")
    selected = set(indexes if indexes is not None else [0])
    imported, rejected = [], []
    for index, scenario in enumerate(batch.scenarios or []):
        if index not in selected and scenario.get("sample_id") not in selected:
            continue
        issues = gen.validate_scenario(scenario, gen.spec_facts(
            (db.get(m.ApiSpec, batch.spec_id).content or {})),
            scenario.get("sources") or batch.retrieval or [], require_prd=True)
        if issues or not (scenario.get("validation") or {}).get("valid"):
            rejected.append({"index": index, "sample_id": scenario.get("sample_id"), "issues": issues})
            continue
        existing = db.query(m.ApiCase).filter_by(project_id=batch.project_id).all()
        source_key = gen.stable_hash({"batch_id": batch.id, "sample_id": scenario.get("sample_id"),
                                      "spec_hash": batch.spec_hash})
        duplicate = next((c for c in existing if (c.source or {}).get("scenario_key") == source_key), None)
        if duplicate is not None:
            imported.append(duplicate.id)
            continue
        steps = gen.scenario_to_steps(scenario)
        endpoint_row = db.query(m.ApiEndpoint).filter_by(project_id=batch.project_id,
                                                         method="POST", path="/api/v1/login").first()
        case = m.ApiCase(
            project_id=batch.project_id, name=str(scenario.get("name") or f"场景 #{batch.id}")[:200],
            description=batch.requirement, endpoint_id=endpoint_row.id if endpoint_row else 0,
            environment_id=int(body.get("environment_id") or 0), steps=steps,
            variables=body.get("variables") or {}, status="draft",
            tags=["ai-scenario", f"batch:{batch.id}"],
            source={"kind": "requirement_scenario", "scenario_batch_id": batch.id,
                    "scenario_key": source_key, "sample_id": scenario.get("sample_id"),
                    "requirement_id": scenario.get("requirement_id"),
                    "requirement_db_id": int(body.get("requirement_id") or 0) or None,
                    "spec_id": batch.spec_id, "spec_hash": batch.spec_hash,
                    "knowledge_snapshot_hash": batch.knowledge_snapshot_hash,
                    "sources": scenario.get("sources") or [],
                    "validation": scenario.get("validation") or {},
                    "validated_content_hash": ""},
            review={"decision": "pending", "reviewed_by": "", "reviewed_at": ""},
            created_by=user.get("username", ""), version=1)
        case.source["validated_content_hash"] = api_assets.content_hash({"steps": case.steps,
                                                                         "variables": case.variables})
        case.content_hash = api_assets.content_hash(api_assets.case_content(case))
        db.add(case); db.flush()
        from .api_core import _case_snapshot
        db.add(m.ApiCaseRevision(case_id=case.id, version=1, before={},
                                 after=_case_snapshot(case), diff="",
                                 change_note=f"scenario batch #{batch.id}",
                                 changed_by=user.get("username", "")))
        imported.append(case.id)
    db.commit()
    if rejected and not imported:
        raise HTTPException(409, detail={"message": "问题场景不能导入", "code": "scenario_unresolved",
                                         "rejected": rejected})
    return {"imported": imported, "rejected": rejected, "status": "draft"}


def scenario_from_case(case: m.ApiCase, template: dict) -> dict:
    """以当前 ApiCase.steps 为准重建待校验场景，不能只复核旧生成快照。"""
    scenario = copy.deepcopy(template)
    nodes = []
    for step in case.steps or []:
        path = re.sub(r"\{\{\s*([A-Za-z_][\w.]*)\s*\}\}", r"{\1}", str(step.get("path") or ""))
        node = {"id": step.get("scenario_node_id") or step.get("name"),
                "method": step.get("method"), "path": path,
                "depends_on": step.get("depends_on") or [],
                "body": step.get("body"), "assertions": step.get("assertions") or [],
                "extractors": step.get("extractors") or []}
        path_params = ((step.get("params") or {}).get("path") or {})
        if path_params:
            node["path_params"] = path_params
        nodes.append(node)
    scenario["nodes"] = nodes
    return scenario


def scenario_case_guard(db: Session, case: m.ApiCase, *, enabling: bool) -> None:
    """在创建/更新/启用入口复核场景来源；内容变更后旧校验立即失效。"""
    source = case.source or {}
    if source.get("kind") != "requirement_scenario" and not source.get("scenario_batch_id"):
        return
    current_hash = api_assets.content_hash({"steps": case.steps or [], "variables": case.variables or {}})
    if source.get("validated_content_hash") != current_hash:
        if enabling:
            raise HTTPException(409, detail={
                "message": "场景用例内容已变化，必须重新执行场景校验后才能启用",
                "code": "scenario_revalidation_required"})
        return
    batch_id = source.get("scenario_batch_id")
    batch = db.get(m.ScenarioBatch, int(batch_id or 0))
    if batch is None or batch.project_id != case.project_id:
        raise HTTPException(409, "场景来源不存在或跨项目，不能启用")
    spec = db.get(m.ApiSpec, int(batch.spec_id or 0))
    if spec is None or spec.project_id != case.project_id or spec.content_hash != batch.spec_hash:
        raise HTTPException(409, "场景所选规格版本不可用，不能启用")
    template = next((s for s in batch.scenarios or []
                     if s.get("sample_id") == source.get("sample_id")), None)
    if template is None:
        raise HTTPException(409, "场景快照缺失，不能启用")
    if not (source.get("validation") or {}).get("valid"):
        raise HTTPException(409, detail={"message": "场景尚未通过当前版本校验",
                                         "code": "scenario_revalidation_required"})
    scenario = scenario_from_case(case, template)
    issues = gen.validate_scenario(scenario, gen.spec_facts(spec.content or {}),
                                   scenario.get("sources") or batch.retrieval or [], require_prd=True)
    if issues:
        raise HTTPException(409, detail={"message": "场景存在未解决问题，不能启用",
                                         "code": "scenario_unresolved", "issues": issues})


def revalidate_case(db: Session, case: m.ApiCase, username: str = "system") -> dict:
    source = copy.deepcopy(case.source or {})
    batch = db.get(m.ScenarioBatch, int(source.get("scenario_batch_id") or 0))
    if batch is None or batch.project_id != case.project_id:
        raise HTTPException(404, "场景来源不存在")
    spec = db.get(m.ApiSpec, int(batch.spec_id or 0))
    scenario = next((copy.deepcopy(s) for s in batch.scenarios or []
                     if s.get("sample_id") == source.get("sample_id")), None)
    if scenario is None:
        raise HTTPException(404, "场景快照不存在")
    # 用当前可执行步骤重建节点事实；若人工改变了拓扑，也必须接受 DAG 检查。
    scenario = scenario_from_case(case, scenario)
    retrieval = [{"doc_type": s.get("doc_type"), "source": s.get("source", ""),
                  "chunk_id": s.get("chunk_id")} for s in batch.retrieval or []]
    issues = gen.validate_scenario(scenario, gen.spec_facts(spec.content or {}), retrieval)
    current_hash = api_assets.content_hash({"steps": case.steps or [], "variables": case.variables or {}})
    source["validation"] = {"valid": not issues, "issues": issues,
                            "revalidated_at": datetime.now().isoformat()}
    if not issues:
        source["validated_content_hash"] = current_hash
    from .api_core import _add_case_revision, _case_snapshot
    before = _case_snapshot(case)
    case.source = source
    case.version = int(case.version or 1) + 1
    case.content_hash = api_assets.content_hash(api_assets.case_content(case))
    _add_case_revision(db, case, before, _case_snapshot(case), username, "scenario revalidation")
    try:
        db.commit()
    except StaleDataError:
        db.rollback()
        raise HTTPException(409, "用例在校验期间被修改，请重新加载后重试")
    return {"case_id": case.id, "valid": not issues, "issues": issues,
            "version": case.version}


@router.post("/api-cases/{cid}/scenario/revalidate")
def revalidate_scenario_case(cid: int, body: dict | None = None,
                             db: Session = Depends(get_session),
                             user: dict = Depends(require_role("task", "w"))):
    body = body or {}
    case = api_assets.get_owned(db, m.ApiCase, cid, label="用例", write=True, user=user)
    api_assets.assert_expected_version(case, body.get("version"))
    return revalidate_case(db, case, user.get("username", ""))


@router.post("/api-cases/batch-review")
def batch_review_cases(body: dict, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("task", "w"))):
    """批量 draft/enable；逐项返回结果，任何问题场景都不会被静默跳过。"""
    project_id = api_assets.body_int(body, "project_id")
    api_assets.get_project(db, project_id, write=True, user=user)
    status = body.get("status") or "enabled"
    if status not in ("draft", "enabled", "disabled", "rejected"):
        raise HTTPException(400, "非法目标状态")
    # 审计身份取认证主体；请求中的 reviewed_by 仅为旧客户端兼容字段，不能冒签。
    reviewer = str(user.get("username") or "").strip()
    confirmed = bool(body.get("confirm_review") is True or body.get("reviewed_by"))
    if status == "enabled" and (not confirmed or not reviewer):
        raise HTTPException(409, "批量启用必须由本次评审人显式确认 reviewed_by")
    ids = body.get("case_ids") or []
    if not isinstance(ids, list) or not ids or len(ids) > 200:
        raise HTTPException(400, "case_ids 必须为 1～200 项的数组")
    raw_expected_versions = body.get("expected_versions")
    if raw_expected_versions is not None and not isinstance(raw_expected_versions, dict):
        raise HTTPException(400, "expected_versions 必须是 {case_id: version} 对象")
    expected_versions = raw_expected_versions or {}
    updated, rejected = [], []
    for raw_id in ids:
        try:
            cid = int(raw_id)
        except (TypeError, ValueError):
            rejected.append({"case_id": raw_id, "code": "invalid_id"})
            continue
        case = db.get(m.ApiCase, cid)
        if case is None or case.project_id != project_id:
            rejected.append({"case_id": cid, "code": "not_found"})
            continue
        expected = expected_versions.get(str(cid))
        if expected is not None:
            try:
                expected_int = int(expected)
            except (TypeError, ValueError):
                rejected.append({"case_id": cid, "code": "invalid_expected_version"})
                continue
            if expected_int != int(case.version or 1):
                rejected.append({"case_id": cid, "code": "version_conflict"})
                continue
        try:
            scenario_case_guard(db, case, enabling=status == "enabled")
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
            rejected.append({"case_id": cid, **detail})
            continue
        from .api_core import _add_case_revision, _case_snapshot
        before = _case_snapshot(case)
        before_version = int(case.version or 1)
        case.status = status
        if status == "enabled":
            case.review = {**(case.review or {}), "decision": "approved",
                           "reviewed_by": reviewer, "reviewed_at": datetime.now().isoformat(),
                           "note": body.get("review_note") or "batch review"}
        elif status in ("draft", "rejected", "disabled"):
            case.review = {**(case.review or {}), "decision": "pending", "reviewed_by": "",
                           "reviewed_at": ""}
        case.version = before_version + 1
        case.updated_at = datetime.now()
        case.content_hash = api_assets.content_hash(api_assets.case_content(case))
        if status == "enabled":
            case.review = {**case.review, "content_hash": case.content_hash}
        _add_case_revision(db, case, before, _case_snapshot(case), reviewer,
                           body.get("review_note") or f"batch review: {status}")
        updated.append(cid)
    try:
        db.commit()
    except StaleDataError:
        db.rollback()
        raise HTTPException(409, "用例在审批期间被修改，请重新加载并评审最新内容")
    return {"updated": updated, "rejected": rejected,
            "enabled": status == "enabled" and not rejected,
            "requested": len(ids)}


@router.post("/scenario-evaluations", status_code=201)
def run_scenario_evaluation(body: dict, db: Session = Depends(get_session),
                            user: dict = Depends(require_role("task", "w"))):
    from eval.scenario_runner import run_evaluation

    project_id = api_assets.body_int(body, "project_id")
    api_assets.get_project(db, project_id, write=True, user=user)
    spec, facts = _spec_and_facts(db, project_id, int(body.get("spec_id") or 0), user)
    result = run_evaluation(db, project_id=project_id, facts=facts, spec_hash=spec.content_hash,
                            created_by=user.get("username", ""),
                            persist=body.get("persist", True))
    row = m.ScenarioEvaluation(project_id=project_id, dataset_version=result["dataset_version"],
                               model=result["model"], model_kind=result["model_kind"],
                               prompt_version=result["prompt_version"], spec_hash=result["spec_hash"],
                               knowledge_snapshot_hash=result["knowledge_snapshot_hash"],
                               metrics=result["metrics"], results=result["results"],
                               eval_metadata=result["metadata"], created_by=user.get("username", ""))
    db.add(row); db.commit(); db.refresh(row)
    return _evaluation_dict(row)


@router.get("/scenario-evaluations")
def list_scenario_evaluations(project_id: int, dataset_version: str = "",
                              db: Session = Depends(get_session),
                              user: dict = Depends(require_role("task", "r"))):
    api_assets.get_project(db, project_id, user=user)
    query = db.query(m.ScenarioEvaluation).filter_by(project_id=project_id)
    if dataset_version:
        query = query.filter_by(dataset_version=dataset_version)
    rows = query.order_by(m.ScenarioEvaluation.id.desc()).limit(100).all()
    return [{"id": x.id, "dataset_version": x.dataset_version, "model": x.model,
             "model_kind": x.model_kind, "metrics": x.metrics or {},
             "spec_hash": x.spec_hash, "knowledge_snapshot_hash": x.knowledge_snapshot_hash,
             "created_at": str(x.created_at)} for x in rows]


@router.get("/scenario-evaluations/{eid}")
def get_scenario_evaluation(eid: int, db: Session = Depends(get_session),
                            user: dict = Depends(require_role("task", "r"))):
    row = api_assets.get_owned(db, m.ScenarioEvaluation, eid, label="评测", user=user)
    return _evaluation_dict(row)
