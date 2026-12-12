"""P2-03：需求—接口—场景—用例版本—运行—缺陷追溯与诚实覆盖率。

只保存关联键/版本摘要，不复制请求体、变量或秘密。当前覆盖与历史运行分开：
当前用例被编辑、停用或删除后，不改变历史 run 当时的版本和结论。
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from agents.scenario_generator import spec_facts
from web import api_assets, models as m

REVIEW_PENDING = "pending_review"
NEEDS_REVIEW = "needs_change_review"


def stable_hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     default=str, separators=(",", ":")).encode()).hexdigest()


def _key(parts: dict) -> str:
    return stable_hash(parts)[:40]


def normalize_path(path: str) -> str:
    value = str(path or "").split("?", 1)[0]
    if value.startswith("http"):
        from urllib.parse import urlsplit
        value = urlsplit(value).path
    value = re.sub(r"\{\{\s*([\w.]+)\s*\}\}", r"{\1}", value)
    value = re.sub(r"\{[^}/]+\}", "{}", value)
    return value.rstrip("/") or "/"


def endpoint_map(db: Session, project_id: int) -> dict[tuple[str, str], m.ApiEndpoint]:
    rows = db.query(m.ApiEndpoint).filter_by(project_id=project_id).all()
    return {(x.method.upper(), normalize_path(x.path)): x for x in rows}


def case_steps(case: m.ApiCase) -> list[dict]:
    """当前主流程 + setup/teardown，用于接口/断言覆盖；嵌套节点递归展开。"""
    out: list[dict] = []

    def walk(nodes: Any) -> None:
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            if (node.get("type") or "request") == "request" and node.get("method"):
                out.append(node)
            for field in ("body", "then", "else"):
                if isinstance(node.get(field), list):
                    walk(node[field])
    walk(case.setup_steps or [])
    walk(case.steps or [])
    walk(case.teardown_steps or [])
    return out


def reviewed(case: m.ApiCase) -> bool:
    review = case.review or {}
    return bool(review.get("reviewed_by") and review.get("decision") == "approved")


def open_impact_case_ids(db: Session, project_id: int) -> set[int]:
    rows = db.query(m.ChangeImpact).filter_by(project_id=project_id, status="pending").all()
    return {int(x.get("case_id") or 0) for row in rows for x in (row.items or [])
            if x.get("status") == NEEDS_REVIEW and x.get("case_id")}


def _upsert_link(db: Session, project_id: int, link_type: str, identity: dict, **values) -> m.TraceLink:
    link_key = _key({"project_id": project_id, "link_type": link_type, **identity})
    row = db.query(m.TraceLink).filter_by(project_id=project_id, link_key=link_key).first()
    if row is None:
        row = m.TraceLink(project_id=project_id, link_key=link_key, link_type=link_type)
        db.add(row)
    for key, value in values.items():
        if hasattr(row, key):
            setattr(row, key, value)
    return row


def sync_case_links(db: Session, case: m.ApiCase) -> None:
    """同步当前用例版本及接口/需求/场景边；重复执行幂等。"""
    source = case.source or {}
    spec_id = int(source.get("spec_id") or 0)
    spec_hash = str(source.get("spec_hash") or "")
    req_id = int(source.get("requirement_db_id") or 0)
    req_key = str(source.get("requirement_id") or "")
    if req_id:
        owned_req = db.query(m.RequirementItem.id).filter_by(
            id=req_id, project_id=case.project_id).first()
        req_id = int(owned_req[0]) if owned_req else 0
    if not req_id and req_key:
        req = db.query(m.RequirementItem).filter_by(project_id=case.project_id, req_key=req_key).first()
        req_id = req.id if req else 0
    eps = endpoint_map(db, case.project_id)
    version = int(case.version or 1)
    current_hash = case.content_hash or ""
    # 同一用例的旧“内容派生”边先失效；运行历史边和人工维护的
    # requirement_case 多对多关联不能被全量 sync 误删。
    db.query(m.TraceLink).filter(
        m.TraceLink.project_id == case.project_id,
        m.TraceLink.case_id == case.id,
        m.TraceLink.is_current.is_(True),
        m.TraceLink.link_type.in_(("case_version", "scenario_case",
                                   "case_endpoint", "case_defect"))
    ).update({"is_current": False}, synchronize_session=False)
    db.query(m.TraceLink).filter_by(project_id=case.project_id, case_id=case.id,
                                    link_type="requirement_case", is_current=True).update(
        {"case_version": version, "content_hash": current_hash}, synchronize_session=False)
    identity = {"case_id": case.id, "case_version": version, "content_hash": current_hash}
    base = {"case_id": case.id, "case_version": version, "content_hash": current_hash,
            "spec_id": spec_id, "spec_hash": spec_hash, "is_current": True}
    _upsert_link(db, case.project_id, "case_version", identity, **base,
                 requirement_id=req_id, metadata_json={"status": case.status,
                                                       "reviewed": reviewed(case)})
    batch_id = int(source.get("scenario_batch_id") or 0)
    scenario_key = str(source.get("scenario_key") or source.get("sample_id") or "")
    if not batch_id and source.get("kind") == "requirement_manual" and req_id:
        # 手工需求用例与同项目批次中同名场景建立派生关联；不写入 case.source，
        # 因而不参与 P2-01 的“已验证场景内容 hash”守卫。
        for batch in db.query(m.ScenarioBatch).filter_by(project_id=case.project_id).all():
            for scenario in batch.scenarios or []:
                if str(scenario.get("requirement_id") or "") == str(source.get("requirement_id") or ""):
                    batch_id, scenario_key = batch.id, str(scenario.get("sample_id") or scenario.get("id") or "")
                    break
            if batch_id:
                break
    if batch_id or req_id:
        scenario_base = {**base, "metadata_json": {
            "sample_id": source.get("sample_id") or "", "scenario_key": scenario_key}}
        _upsert_link(db, case.project_id, "scenario_case",
                     {"case_id": case.id, "case_version": version, "batch_id": batch_id,
                      "scenario_key": scenario_key},
                     **scenario_base, requirement_id=req_id, scenario_batch_id=batch_id,
                     scenario_key=scenario_key)
    for index, step in enumerate(case_steps(case)):
        ep = eps.get((str(step.get("method") or "").upper(), normalize_path(step.get("path") or "")))
        if ep is None and index == 0 and case.endpoint_id:
            ep = db.get(m.ApiEndpoint, case.endpoint_id)
            if ep is not None and ep.project_id != case.project_id:
                ep = None
        assertions = step.get("assertions") or []
        _upsert_link(db, case.project_id, "case_endpoint",
                     {"case_id": case.id, "case_version": version, "step": index,
                      "endpoint_id": ep.id if ep else 0, "path": normalize_path(step.get("path") or ""),
                      "method": str(step.get("method") or "").upper()},
                     **base, requirement_id=req_id, endpoint_id=ep.id if ep else 0,
                     scenario_batch_id=batch_id, scenario_key=scenario_key,
                     metadata_json={"step": step.get("name") or index,
                                    "method": str(step.get("method") or "").upper(),
                                    "path": str(step.get("path") or ""),
                                    "assertion_count": len(assertions),
                                    "assertions": [{"target": a.get("target"),
                                                    "path": a.get("path")} for a in assertions
                                                   if isinstance(a, dict)]})
    # 显式缺陷关联只保存外部引用，不复制缺陷正文。
    for defect in source.get("defect_refs") or case.tags or []:
        text = str(defect or "")
        if not re.fullmatch(r"(?:DEFECT|BUG|ISSUE)-[A-Za-z0-9_.-]+", text, re.I):
            continue
        _upsert_link(db, case.project_id, "case_defect",
                     {"case_id": case.id, "case_version": version, "defect": text},
                     **base, defect_ref=text, requirement_id=req_id)


def record_run_links(db: Session, run: m.AssetRun, *, case: m.ApiCase | None = None,
                     suite_id: int = 0) -> None:
    """在运行落库后调用；run link 永久冻结 case_version/content_hash。"""
    context = run.context or {}
    version = int(context.get("case_version") or (case.version if case else 0) or 0)
    content_hash = str(context.get("case_content_hash") or
                       (case.content_hash if case else "") or "")
    spec_hash = str(context.get("spec_hash") or "")
    req_id = int(context.get("requirement_id") or 0)
    if case is not None:
        source = case.source or {}
        spec_hash = spec_hash or str(source.get("spec_hash") or "")
        req_id = req_id or int(source.get("requirement_db_id") or 0)
        if req_id:
            owned_req = db.query(m.RequirementItem.id).filter_by(
                id=req_id, project_id=run.project_id).first()
            req_id = int(owned_req[0]) if owned_req else 0
        if not req_id and source.get("requirement_id"):
            req = db.query(m.RequirementItem).filter_by(
                project_id=run.project_id, req_key=str(source["requirement_id"])).first()
            req_id = req.id if req else 0
    _upsert_link(db, run.project_id, "case_run",
                 {"run_id": run.id, "case_id": run.target_id, "suite_id": suite_id},
                 requirement_id=req_id, case_id=run.target_id, case_version=version,
                 content_hash=content_hash, suite_id=suite_id, run_id=run.id,
                 spec_hash=spec_hash, is_current=False,
                 metadata_json={"status": run.status, "execution_status":
                                (context.get("execution_status") or run.status)})
    if suite_id:
        _upsert_link(db, run.project_id, "suite_run",
                     {"run_id": run.id, "suite_id": suite_id, "case_id": run.target_id},
                     requirement_id=req_id, case_id=run.target_id, case_version=version,
                     content_hash=content_hash, suite_id=suite_id, run_id=run.id,
                     spec_hash=spec_hash, is_current=False)


def sync_requirement_endpoints(db: Session, req: m.RequirementItem,
                               endpoint_ids: list[int]) -> list[int]:
    valid = db.query(m.ApiEndpoint).filter(
        m.ApiEndpoint.project_id == req.project_id,
        m.ApiEndpoint.id.in_(endpoint_ids)).all() if endpoint_ids else []
    found = {x.id for x in valid}
    for ep in valid:
        _upsert_link(db, req.project_id, "requirement_endpoint",
                     {"requirement_id": req.id, "endpoint_id": ep.id},
                     requirement_id=req.id, endpoint_id=ep.id, is_current=True)
    return sorted(found)


def coverage(db: Session, project_id: int) -> dict:
    requirements = db.query(m.RequirementItem).filter_by(project_id=project_id).all()
    endpoints = db.query(m.ApiEndpoint).filter_by(project_id=project_id).all()
    cases = db.query(m.ApiCase).filter_by(project_id=project_id).all()
    impacts = open_impact_case_ids(db, project_id)
    eps = {x.id: x for x in endpoints}
    req_links = db.query(m.TraceLink).filter_by(project_id=project_id,
                                                link_type="requirement_endpoint").all()
    req_endpoint_ids: dict[int, set[int]] = {}
    for link in req_links:
        req_endpoint_ids.setdefault(link.requirement_id, set()).add(link.endpoint_id)

    def case_state(case: m.ApiCase) -> tuple[str, str]:
        if case.id in impacts:
            return NEEDS_REVIEW, "规格或需求变更待人工复核"
        if case.status == "draft":
            return "draft", "草稿未启用"
        if case.status == "rejected":
            return "rejected", "评审拒绝"
        if case.status == "disabled":
            return "disabled", "用例已停用"
        if case.status != "enabled":
            return case.status, f"状态 {case.status} 不计有效覆盖"
        if not reviewed(case):
            return REVIEW_PENDING, "缺少 approved 评审记录"
        return "effective", ""

    states = {c.id: case_state(c) for c in cases}
    effective_cases = [c for c in cases if states[c.id][0] == "effective"]
    effective_ids = {c.id for c in effective_cases}
    case_endpoint_links = db.query(m.TraceLink).filter_by(
        project_id=project_id, link_type="case_endpoint", is_current=True).all()
    covered_endpoints = {x.endpoint_id for x in case_endpoint_links
                         if x.case_id in effective_ids and x.endpoint_id in eps}
    # 未同步/新导入但尚未 sync 的用例不能因此虚报；矩阵入口和运行/保存会同步。
    req_rows = []
    for req in requirements:
        declared = req_endpoint_ids.get(req.id, set())
        linked_cases = db.query(m.TraceLink).filter_by(
            project_id=project_id, requirement_id=req.id, is_current=True).all()
        case_ids = {x.case_id for x in linked_cases if x.case_id}
        effective = case_ids & effective_ids
        req_rows.append({
            "requirement_id": req.id, "req_key": req.req_key, "title": req.title,
            "declared_endpoint_ids": sorted(declared),
            "covered_endpoint_ids": sorted(declared & covered_endpoints),
            "case_ids": sorted(case_ids), "effective_case_ids": sorted(effective),
            "covered": bool(effective) and (not declared or declared <= covered_endpoints),
        })
    endpoint_rows = []
    for ep in endpoints:
        ids = {x.case_id for x in case_endpoint_links
               if x.endpoint_id == ep.id and x.case_id}
        effective = ids & effective_ids
        endpoint_rows.append({"endpoint_id": ep.id, "method": ep.method, "path": ep.path,
                              "case_ids": sorted(ids), "effective_case_ids": sorted(effective),
                              "covered": bool(effective)})
    # 执行口径：最近一次 AssetRun；blocked/skipped 不算通过，也不计入通过率分母。
    latest_runs: dict[int, m.AssetRun] = {}
    for case in cases:
        run = db.query(m.AssetRun).filter_by(project_id=project_id, target_type="api_case",
                                             target_id=case.id).order_by(m.AssetRun.id.desc()).first()
        if run:
            latest_runs[case.id] = run
    execution = {"cases_with_run": len(latest_runs), "passed": 0, "failed": 0,
                 "blocked": 0, "skipped": 0, "other": 0, "no_run": len(cases) - len(latest_runs),
                 "latest_by_case": []}
    for case_id, run in latest_runs.items():
        if run.status == "passed":
            bucket = "passed"; execution["passed"] += 1
        elif run.status in ("failed", "error", "timeout"):
            bucket = "failed"; execution["failed"] += 1
        elif run.status == "blocked":
            bucket = "blocked"; execution["blocked"] += 1
        elif run.status in ("skipped", "cancelled"):
            bucket = "skipped"; execution["skipped"] += 1
        else:
            bucket = "other"; execution["other"] += 1
        execution["latest_by_case"].append({"case_id": case_id, "run_id": run.id,
                                            "status": run.status, "bucket": bucket,
                                            "report_url": f"/api/asset-runs/{run.id}/report"})
    # 场景覆盖以生成批次中的 sample/scenario_key 为分母；同一旧版本重复链接不重复计数。
    scenario_total = 0
    for batch in db.query(m.ScenarioBatch).filter_by(project_id=project_id).all():
        scenario_total += len(batch.scenarios or [])
    scenario_links = db.query(m.TraceLink).filter_by(
        project_id=project_id, link_type="scenario_case", is_current=True).all()
    covered_scenarios = {(x.scenario_batch_id, x.scenario_key or
                          (x.metadata_json or {}).get("sample_id") or "")
                         for x in scenario_links if x.case_id in effective_ids}
    assertion_baseline = []
    for ep in endpoints:
        for index, assertion in enumerate(ep.assertions or []):
            assertion_baseline.append((ep.id, index, assertion))
    assertion_covered = set()
    for link in case_endpoint_links:
        if link.case_id not in effective_ids or not link.endpoint_id:
            continue
        for assertion in (link.metadata_json or {}).get("assertions") or []:
            for ep_id, index, baseline in assertion_baseline:
                if ep_id != link.endpoint_id:
                    continue
                same_target = str(baseline.get("target") or "") == str(assertion.get("target") or "")
                same_path = str(baseline.get("path") or baseline.get("json_path") or "") == \
                            str(assertion.get("path") or "")
                if same_target and same_path:
                    assertion_covered.add((ep_id, index))
    total_assertions = len(assertion_baseline)
    covered_assertions = len(assertion_covered)
    counts: dict[str, int] = {}
    for state, _ in states.values():
        counts[state] = counts.get(state, 0) + 1
    req_covered = sum(1 for x in req_rows if x["covered"])
    return {
        "project_id": project_id,
        "requirement": {"total": len(req_rows), "covered": req_covered,
                        "rate": round(req_covered / len(req_rows), 4) if req_rows else 0.0,
                        "items": req_rows},
        "endpoint": {"total": len(endpoints), "covered": len(covered_endpoints),
                     "rate": round(len(covered_endpoints) / len(endpoints), 4) if endpoints else 0.0,
                     "items": endpoint_rows},
        "case": {"total": len(cases), "effective": len(effective_ids),
                 "excluded": [{"case_id": c.id, "name": c.name, "state": states[c.id][0],
                               "reason": states[c.id][1], "status": c.status,
                               "version": c.version} for c in cases if c.id not in effective_ids],
                 "state_counts": counts},
        "scenario": {"total": scenario_total, "covered": len(covered_scenarios),
                     "rate": round(len(covered_scenarios) / scenario_total, 4) if scenario_total else 0.0},
        "assertion": {"total": total_assertions, "covered": covered_assertions,
                      "rate": round(covered_assertions / total_assertions, 4) if total_assertions else 0.0,
                      "note": "分母为接口资产预置断言；有效用例中 target/path 相同的断言计覆盖，无基线时为 0"},
        "execution": {**execution,
                      "pass_rate": round(execution["passed"] / execution["cases_with_run"], 4)
                      if execution["cases_with_run"] else 0.0},
        "formula": {
            "requirement": "有至少一个有效用例，且其声明接口（如有）均被有效用例覆盖；无需求时为 0",
            "endpoint": "至少一个 enabled + approved + 未删除 + 无待复核影响的用例引用该 method/path",
            "assertion": "有效用例中的断言数；不把无断言步骤算作断言覆盖",
            "execution": "每用例最近一次 run；passed 为通过，failed/error/timeout 为未通过，blocked/skipped 单列",
        },
    }


def case_trace(db: Session, project_id: int, case_id: int) -> dict:
    case = db.query(m.ApiCase).filter_by(project_id=project_id, id=case_id).first()
    if case is None:
        return {"case": None, "requirements": [], "endpoints": [], "runs": [], "defects": []}
    links = db.query(m.TraceLink).filter_by(project_id=project_id, case_id=case_id).order_by(
        m.TraceLink.id.desc()).limit(500).all()
    req_ids = {x.requirement_id for x in links if x.requirement_id}
    requirements = db.query(m.RequirementItem).filter(
        m.RequirementItem.project_id == project_id,
        m.RequirementItem.id.in_(req_ids)).all() if req_ids else []
    ep_ids = {x.endpoint_id for x in links if x.endpoint_id}
    endpoints = db.query(m.ApiEndpoint).filter(
        m.ApiEndpoint.project_id == project_id,
        m.ApiEndpoint.id.in_(ep_ids)).all() if ep_ids else []
    runs = db.query(m.AssetRun).filter_by(project_id=project_id, target_type="api_case",
                                         target_id=case_id).order_by(m.AssetRun.id.desc()).limit(20).all()
    return {
        "case": {"id": case.id, "name": case.name, "status": case.status,
                 "version": case.version, "content_hash": case.content_hash,
                 "source": case.source or {}, "review": case.review or {}},
        "requirements": [{"id": x.id, "req_key": x.req_key, "title": x.title,
                          "version": x.version} for x in requirements],
        "endpoints": [{"id": x.id, "method": x.method, "path": x.path} for x in endpoints],
        "runs": [{"id": x.id, "status": x.status, "total": x.total, "passed": x.passed,
                  "failed": x.failed, "error": x.error, "blocked": x.blocked,
                  "started_at": str(x.started_at), "finished_at": str(x.finished_at),
                  "case_version": (x.context or {}).get("case_version"),
                  "case_content_hash": (x.context or {}).get("case_content_hash"),
                  "spec_hash": (x.context or {}).get("spec_hash"),
                  "report_url": f"/api/asset-runs/{x.id}/report"} for x in runs],
        "defects": sorted({x.defect_ref for x in links if x.defect_ref}),
        "links": [{"type": x.link_type, "version": x.case_version,
                   "content_hash": x.content_hash, "run_id": x.run_id,
                   "endpoint_id": x.endpoint_id, "is_current": x.is_current,
                   "metadata": x.metadata_json or {}} for x in links[:100]],
    }


def _spec_endpoint_facts(spec: m.ApiSpec) -> dict[tuple[str, str], dict]:
    facts = spec_facts(spec.content or {})
    out = {}
    for key, ep in facts["endpoints"].items():
        identity = (ep["method"].upper(), normalize_path(ep["path"]))
        out[identity] = {
            "request_fields": sorted(facts["request_fields"].get(key) or []),
            "response_fields": sorted(facts["response_fields"].get(key) or []),
            "responses": {status: sorted(fields) for status, fields in
                           (facts["response_fields_by_status"].get(key) or {}).items()},
        }
    return out


def spec_changes(base: m.ApiSpec, target: m.ApiSpec) -> list[dict]:
    old = _spec_endpoint_facts(base)
    new = _spec_endpoint_facts(target)
    changes = []
    for identity in sorted(set(old) | set(new)):
        method, path = identity
        if identity not in old:
            changes.append({"kind": "endpoint_added", "method": method, "path": path})
            continue
        if identity not in new:
            changes.append({"kind": "endpoint_removed", "method": method, "path": path})
            continue
        for field, kind in (("request_fields", "request_fields_changed"),
                            ("response_fields", "response_fields_changed")):
            before, after = set(old[identity][field]), set(new[identity][field])
            if before != after:
                changes.append({"kind": kind, "method": method, "path": path,
                                "added": sorted(after - before), "removed": sorted(before - after)})
        if old[identity]["responses"] != new[identity]["responses"]:
            changes.append({"kind": "response_status_changed", "method": method, "path": path,
                            "before": sorted(old[identity]["responses"]),
                            "after": sorted(new[identity]["responses"])})
    return changes


def analyze_spec_change(db: Session, project_id: int, base: m.ApiSpec, target: m.ApiSpec,
                        actor: str) -> m.ChangeImpact:
    changes = spec_changes(base, target)
    keys = {(x.get("method"), normalize_path(x.get("path") or "")) for x in changes
            if x.get("method") and x.get("path")}
    cases = db.query(m.ApiCase).filter_by(project_id=project_id).all()
    items = []
    for case in cases:
        refs = {(str(s.get("method") or "").upper(), normalize_path(s.get("path") or ""))
                for s in case_steps(case)}
        hit = sorted({"method": method, "path": path} for method, path in refs & keys)
        source = case.source or {}
        if not hit and source.get("spec_id") == target.id and source.get("spec_hash") != target.content_hash:
            # 来源绑定旧规格但无法从内联 path 匹配时仍需人工确认，不能静默跳过。
            hit = [{"method": "", "path": "", "reason": "case_source_spec_changed"}]
        if not hit:
            continue
        affected_assertions = []
        for step in case_steps(case):
            identity = (str(step.get("method") or "").upper(), normalize_path(step.get("path") or ""))
            if identity not in keys:
                continue
            for index, assertion in enumerate(step.get("assertions") or []):
                target_name = str(assertion.get("target") or "")
                field = str(assertion.get("path") or assertion.get("json_path") or "")
                affected_assertions.append({"step": step.get("name") or index,
                                            "index": index, "target": target_name, "path": field})
        items.append({"case_id": case.id, "name": case.name, "version": case.version,
                      "content_hash": case.content_hash, "status": NEEDS_REVIEW,
                      "affected": hit, "assertions": affected_assertions,
                      "confirmed_by": "", "confirmed_at": "", "note": ""})
    analysis_key = _key({"kind": "spec", "base": base.id, "target": target.id,
                         "base_hash": base.content_hash, "target_hash": target.content_hash})
    row = db.query(m.ChangeImpact).filter_by(project_id=project_id, analysis_key=analysis_key).first()
    if row is None:
        row = m.ChangeImpact(project_id=project_id, analysis_key=analysis_key, kind="spec",
                             base_spec_id=base.id, target_spec_id=target.id,
                             base_hash=base.content_hash, target_hash=target.content_hash,
                             created_by=actor)
        db.add(row)
    row.changes = changes
    row.items = items
    row.status = "pending" if any(x["status"] == NEEDS_REVIEW for x in items) else "confirmed"
    db.commit(); db.refresh(row)
    return row


def confirm_impact(db: Session, project_id: int, impact: m.ChangeImpact, case_id: int,
                  actor: str, note: str) -> m.ChangeImpact:
    items = json.loads(json.dumps(impact.items or []))
    found = False
    for item in items:
        if int(item.get("case_id") or 0) != case_id:
            continue
        found = True
        case = db.query(m.ApiCase).filter_by(project_id=project_id, id=case_id).first()
        if case is None:
            item["status"] = "deleted"
        elif item.get("content_hash") != case.content_hash:
            raise ValueError("用例在影响分析后已被人工修改；请重新分析并复核当前版本")
        else:
            item["status"] = "confirmed"
            item["confirmed_by"] = actor
            item["confirmed_at"] = datetime.now().isoformat()
            item["note"] = note
    if not found:
        raise KeyError("impact_item_not_found")
    impact.items = items
    if all(x.get("status") in ("confirmed", "deleted", "not_affected") for x in items):
        impact.status = "confirmed"
        impact.confirmed_at = datetime.now()
    db.commit(); db.refresh(impact)
    return impact
