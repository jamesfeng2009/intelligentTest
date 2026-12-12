#!/usr/bin/env python3
"""P2-03 真实验收：追溯下钻、诚实覆盖率、版本冻结和变更影响。

默认临时 SQLite；AI_TEST_VERIFY_DATABASE_URL 可指定独立 PG17 库。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p2_trace_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/verify.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402
import uvicorn  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from examples.demo_api import app as demo_app  # noqa: E402
from web.app import app  # noqa: E402
from web.db import init_db  # noqa: E402

PASS = 0


def check(name, condition, detail=""):
    global PASS
    if not condition:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def must(resp, code=200, label=""):
    if resp.status_code != code:
        raise AssertionError(f"{label}: {resp.status_code} {resp.text[:1800]}")
    return resp.json() if resp.content else None


def port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def step(name, method, path, status=200, assertion_path=None, expected=None):
    assertions = [{"target": "status_code", "comparator": "equals", "expected": status}]
    if assertion_path:
        assertions.append({"target": "body_json", "path": assertion_path,
                           "comparator": "equals", "expected": expected})
    return {"type": "request", "name": name, "method": method, "path": path,
            "headers": {}, "body": None, "assertions": assertions, "extractors": [], "timeout": 10}


def make_case(c, h, pid, env_id, name, steps, status="draft", req_id=0, source=None):
    payload = {"project_id": pid, "environment_id": env_id, "name": name,
               "steps": steps, "status": status, "reviewed_by": "qa" if status == "enabled" else "",
               "variables": {}, "source": source or {}, "tags": []}
    if req_id:
        payload["source"] = {**payload["source"], "requirement_db_id": req_id}
    return must(c.post("/api/api-cases", headers=h, json=payload), 201, f"create {name}")


def main():
    init_db()
    pnum = port()
    server = uvicorn.Server(uvicorn.Config(demo_app, host="127.0.0.1", port=pnum, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{pnum}"
    for _ in range(80):
        try:
            if requests.get(base + "/healthz", timeout=.5).ok:
                break
        except Exception:
            time.sleep(.1)

    with TestClient(app) as c:
        token = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}), 200)["token"]
        h = {"Authorization": "Bearer " + token}
        pid = must(c.post("/api/projects", headers=h, json={"name": "Trace", "key": "TRACE"}), 201)["id"]
        other = must(c.post("/api/projects", headers=h, json={"name": "Other", "key": "TRACEO"}), 201)["id"]
        other_req = must(c.post("/api/trace/requirements", headers=h, json={
            "project_id": other, "req_key": "REQ-OTHER", "title": "其他项目"}), 201)
        env = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "test", "base_url": base, "is_default": True}), 201)
        # 接口资产同时作为断言覆盖基线；path 使用 OpenAPI 风格 {id}。
        ep_defs = [
            ("POST", "/api/v1/login", [{"target": "status_code", "path": "", "expected": 200}]),
            ("POST", "/api/v1/products", [{"target": "status_code", "path": "", "expected": 201}]),
            ("GET", "/api/v1/products/{product_id}", [
                {"target": "status_code", "path": "", "expected": 200},
                {"target": "body_json", "path": "$.name", "expected": "p2-trace"}]),
            ("PUT", "/api/v1/products/{product_id}", [{"target": "status_code", "path": "", "expected": 200}]),
        ]
        eps = {}
        for method, path, assertions in ep_defs:
            eps[method + " " + path] = must(c.post("/api/api-endpoints", headers=h, json={
                "project_id": pid, "name": method + " " + path, "method": method, "path": path,
                "assertions": assertions}), 201)
        req1 = must(c.post("/api/trace/requirements", headers=h, json={
            "project_id": pid, "req_key": "REQ-TRACE-001", "title": "商品主流程",
            "description": "登录、创建、查询、更新", "version": "v1",
            "endpoint_ids": [eps["POST /api/v1/login"]["id"], eps["POST /api/v1/products"]["id"],
                              eps["GET /api/v1/products/{product_id}"]["id"],
                              eps["PUT /api/v1/products/{product_id}"]["id"]]}), 201)
        req2 = must(c.post("/api/trace/requirements", headers=h, json={
            "project_id": pid, "req_key": "REQ-TRACE-002", "title": "未覆盖权限需求",
            "endpoint_ids": [eps["GET /api/v1/products/{product_id}"]["id"]]}), 201)
        req3 = must(c.post("/api/trace/requirements", headers=h, json={
            "project_id": pid, "req_key": "REQ-TRACE-003", "title": "已覆盖商品查询/更新",
            "endpoint_ids": [eps["GET /api/v1/products/{product_id}"]["id"],
                              eps["PUT /api/v1/products/{product_id}"]["id"]]}), 201)

        create = step("create", "POST", "/api/v1/products", 201)
        create["body"] = {"name": "p2-trace", "price": 10}
        create["extractors"] = [{"name": "product_id", "from": "body", "path": "$.id"}]
        query = step("query", "GET", "/api/v1/products/{{product_id}}", 200, "$.name", "p2-trace")
        update = step("update", "PUT", "/api/v1/products/{{product_id}}", 200)
        update["body"] = {"name": "p2-trace", "price": 11}
        login = step("login", "POST", "/api/v1/login", 200)
        login["body"] = {"username": "admin", "password": "123456"}
        # 普通需求用例不伪造 P2-01 校验来源；批次关联通过 sync 的确定性
        # scenario_key 映射单独建立，避免绕过“场景内容变化必须重校验”。
        source = {"kind": "requirement_manual", "spec_hash": "fixed-spec-v1",
                  "requirement_id": "REQ-TRACE-001"}
        effective = make_case(c, h, pid, env["id"], "effective-flow", [create, query, update],
                              "enabled", req1["id"], source)
        # 同一有效用例也关联 REQ-003；通过正式需求—用例接口表达多对多覆盖。
        must(c.post("/api/trace/requirements", headers=h, json={
            "project_id": pid, "req_key": "REQ-TRACE-003", "case_ids": [effective["id"]]}), 201)
        must(c.post("/api/trace/sync", headers=h, json={"project_id": pid}), 200)
        # 手工补上固定场景批次，避免 P2-01 生成器依赖影响本测试的精确分母。
        from web.db import SessionLocal
        from web import models as orm
        with SessionLocal() as db:
            db.add(orm.ScenarioBatch(project_id=pid, requirement="固定追溯场景", spec_id=0,
                                     spec_hash="fixed-spec-v1", retrieval=[], status="confirmed",
                                     scenarios=[{"sample_id": "fixed-scenario-1", "name": "主流程"}],
                                     issues=[]))
            db.commit()
        draft = make_case(c, h, pid, env["id"], "draft-flow", [query], "draft", req1["id"])
        disabled = make_case(c, h, pid, env["id"], "disabled-flow", [query], "disabled", req1["id"])
        unapproved = make_case(c, h, pid, env["id"], "enabled-no-review", [query], "enabled", req1["id"])
        # 直接构造历史异常数据，验证“enabled 但缺 approved 评审”不能计入覆盖。
        with SessionLocal() as db:
            row = db.get(orm.ApiCase, unapproved["id"]); row.review = {"decision": "pending"}; db.commit()
        rejected = make_case(c, h, pid, env["id"], "rejected-flow", [query], "rejected", req2["id"])
        must(c.post("/api/trace/sync", headers=h, json={"project_id": pid}), 200)

        cov = must(c.get(f"/api/trace/coverage?project_id={pid}", headers=h), 200)
        # effective 覆盖 POST products + GET product + PUT product；login 未被任何有效用例引用。
        expected_excluded = {draft["id"]: "draft", disabled["id"]: "disabled",
                             unapproved["id"]: "pending_review", rejected["id"]: "rejected"}
        excluded = {x["case_id"]: x["state"] for x in cov["case"]["excluded"]}
        check("固定集 case 有效/排除分类与原因完全一致",
              cov["case"]["total"] == 5 and cov["case"]["effective"] == 1 and
              all(excluded.get(k) == v for k, v in expected_excluded.items()), json.dumps(cov["case"]))
        check("接口覆盖按 method/path 计算为 3/4，不虚报登录覆盖",
              cov["endpoint"]["total"] == 4 and cov["endpoint"]["covered"] == 3 and
              cov["endpoint"]["rate"] == .75, json.dumps(cov["endpoint"]))
        covered_reqs = {x["req_key"]: x["covered"] for x in cov["requirement"]["items"]}
        check("需求覆盖正反例：REQ-001 缺登录未覆盖、REQ-002 无有效用例、REQ-003 已覆盖",
              cov["requirement"]["total"] == 3 and covered_reqs == {
                  "REQ-TRACE-001": False, "REQ-TRACE-002": False, "REQ-TRACE-003": True},
              json.dumps(cov["requirement"]))
        # REQ-001 声明了 login，因此即使有有效主流程，也必须因 login 未覆盖而保持未覆盖。
        check("场景覆盖只计有效用例，为 1/1；断言基线按 target/path 精确匹配",
              cov["scenario"] == {"total": 1, "covered": 1, "rate": 1.0} and
              cov["assertion"]["total"] == 5 and cov["assertion"]["covered"] == 4 and
              cov["assertion"]["rate"] == .8,
              json.dumps({"scenario": cov["scenario"], "assertion": cov["assertion"]}))

        print("== 真实运行、正反向追溯与版本冻结 ==")
        run1 = must(c.post(f"/api/api-cases/{effective['id']}/run", headers=h, json={}), 200)
        check("有效用例真实 demo 运行通过", run1["execution_status"] == "passed" and
              run1["run_id"] > 0, json.dumps(run1)[:1200])
        # 编辑名称/描述并升版，不修改 steps；旧 run 的 context/hash 必须保持 v1。
        updated = must(c.put(f"/api/api-cases/{effective['id']}", headers=h, json={
            "version": effective["version"], "description": "人工补充说明，不改步骤",
            "status": "enabled", "reviewed_by": "qa", "review_note": "描述变更复核"}), 200)
        run2 = must(c.post(f"/api/api-cases/{effective['id']}/run", headers=h, json={}), 200)
        blocked_run = must(c.post(f"/api/api-cases/{draft['id']}/run", headers=h, json={}), 200)
        suite = must(c.post("/api/api-suites", headers=h, json={
            "project_id": pid, "name": "trace-blocked-suite", "environment_id": env["id"],
            "case_ids": [draft["id"]]}), 201)
        suite_resp = c.post(f"/api/api-suites/{suite['id']}/run", headers=h, json={})
        check("draft 套件按既有契约 409 blocked 且落父 run", suite_resp.status_code == 409,
              suite_resp.text[:1200])
        suite_run = suite_resp.json()["detail"]
        trace = must(c.get(f"/api/trace/cases/{effective['id']}", headers=h), 200)
        versions = sorted(x["case_version"] for x in trace["runs"])
        cov_after_run = must(c.get(f"/api/trace/coverage?project_id={pid}", headers=h), 200)
        check("最近真实运行执行率计入 passed，blocked/未运行不混入通过率",
              cov_after_run["execution"]["cases_with_run"] == 2 and
              cov_after_run["execution"]["passed"] == 1 and
              cov_after_run["execution"]["blocked"] == 1 and
              cov_after_run["execution"]["no_run"] == 3 and
              cov_after_run["execution"]["pass_rate"] == .5 and
              next(x for x in cov_after_run["execution"]["latest_by_case"]
                   if x["case_id"] == draft["id"])["bucket"] == "blocked" and
              blocked_run["execution_status"] == "blocked",
              json.dumps(cov_after_run["execution"]))
        check("多次运行可下钻报告，历史 run 冻结 v1/hash，当前为 v2",
              len(trace["runs"]) == 2 and versions == [1, 2] and
              trace["runs"][1]["case_content_hash"] == effective["content_hash"] and
              trace["runs"][0]["case_content_hash"] == updated["content_hash"] and
              trace["runs"][0]["report_url"].endswith("/report") and
              trace["case"]["version"] == 2,
              json.dumps(trace["runs"], ensure_ascii=False)[:1800])
        matrix = must(c.get(f"/api/trace/matrix?project_id={pid}&requirement_id={req1['id']}", headers=h), 200)
        suite_matrix = must(c.get(f"/api/trace/matrix?project_id={pid}&run_id={suite_run['run_id']}",
                                  headers=h), 200)
        check("需求→场景→用例版本→套件/运行反向链接完整",
              any(x["type"] == "scenario_case" and x["case_id"] == effective["id"] for x in matrix["links"]) and
              any(x["type"] == "case_run" and x["run_id"] == run1["run_id"] for x in matrix["links"]) and
              any(x["id"] == effective["id"] for x in matrix["cases"]) and
              any(x["id"] == suite["id"] for x in suite_matrix["suites"]) and
              any(x["suite_id"] == suite["id"] for x in suite_matrix["links"]),
              json.dumps(matrix, ensure_ascii=False)[:1600])
        must(c.post("/api/trace/defects", headers=h, json={
            "project_id": pid, "case_id": effective["id"], "run_id": run1["run_id"],
            "defect_ref": "DEFECT-TRACE-1"}), 201)
        trace = must(c.get(f"/api/trace/cases/{effective['id']}", headers=h), 200)
        check("失败/缺陷引用可从用例和运行反查", "DEFECT-TRACE-1" in trace["defects"] and
              any(x["type"] == "run_defect" and x["run_id"] == run1["run_id"] for x in trace["links"]))
        other_cov = must(c.get(f"/api/trace/coverage?project_id={other}", headers=h), 200)
        denied = c.get(f"/api/trace/coverage?project_id={pid}", headers={"Authorization": "Bearer invalid"})
        cross = c.get(f"/api/trace/cases/{effective['id']}", headers={})
        other_matrix = must(c.get(f"/api/trace/matrix?project_id={other}", headers=h), 200)
        check("跨项目隔离且未认证不可读取追溯",
              [x["req_key"] for x in other_cov["requirement"]["items"]] == ["REQ-OTHER"] and
              all(x["case_id"] != effective["id"] for x in other_matrix["links"]) and
              denied.status_code in (401, 403) and cross.status_code in (401, 403))

        print("== 规格与需求变更影响 ==")
        spec1 = {"openapi": "3.0.0", "info": {"title": "trace", "version": "v1"}, "paths": {
            "/api/v1/products/{product_id}": {"get": {"responses": {"200": {"description": "ok",
                "content": {"application/json": {"schema": {"type": "object", "properties": {
                    "id": {"type": "integer"}, "name": {"type": "string"}}}}}}}}}}}
        spec2 = json.loads(json.dumps(spec1))
        props = spec2["paths"]["/api/v1/products/{product_id}"]["get"]["responses"]["200"]["content"][
            "application/json"]["schema"]["properties"]
        props.pop("name")
        props["status"] = {"type": "string"}
        base_spec = must(c.post("/api/api-specs", headers=h, json={
            "project_id": pid, "name": "base", "source_type": "upload",
            "content": json.dumps(spec1), "import_endpoints": False}), 200)
        target_spec = must(c.post("/api/api-specs", headers=h, json={
            "project_id": pid, "name": "target", "source_type": "upload",
            "content": json.dumps(spec2), "import_endpoints": False}), 200)
        before_steps = json.dumps(updated["steps"], sort_keys=True)
        impact = must(c.post("/api/trace/impacts/spec", headers=h, json={
            "project_id": pid, "base_spec_id": base_spec["id"], "target_spec_id": target_spec["id"]}), 201)
        check("规格字段删除/新增生成影响清单并定位用例/断言",
              any(x["kind"] == "response_fields_changed" and "name" in x["removed"] and
                  "status" in x["added"] for x in impact["changes"]) and
              any(x["case_id"] == effective["id"] and x["status"] == "needs_change_review" and
                  any(a["path"] == "$.name" for a in x["assertions"]) for x in impact["items"]),
              json.dumps(impact, ensure_ascii=False)[:1800])
        cov = must(c.get(f"/api/trace/coverage?project_id={pid}", headers=h), 200)
        check("待复核用例立即退出有效覆盖，但不改写人工步骤/hash",
              cov["case"]["effective"] == 0 and
              next(x for x in cov["case"]["excluded"] if x["case_id"] == effective["id"])["state"] ==
              "needs_change_review")
        unchanged = must(c.get(f"/api/api-cases/{effective['id']}", headers=h), 200)
        check("影响分析不覆盖人工步骤或 content_hash",
              json.dumps(unchanged["steps"], sort_keys=True) == before_steps and
              unchanged["content_hash"] == updated["content_hash"])
        again = must(c.post("/api/trace/impacts/spec", headers=h, json={
            "project_id": pid, "base_spec_id": base_spec["id"], "target_spec_id": target_spec["id"]}), 201)
        impacts = must(c.get(f"/api/trace/impacts?project_id={pid}", headers=h), 200)
        check("同一规格版本重复分析幂等，不新增 impact/links", again["id"] == impact["id"] and
              len([x for x in impacts if x["id"] == impact["id"]]) == 1)
        must(c.post(f"/api/trace/impacts/{impact['id']}/confirm", headers=h, json={
            "case_id": effective["id"], "note": "已核对 name 断言，保留人工预期"}), 200)
        cov = must(c.get(f"/api/trace/coverage?project_id={pid}", headers=h), 200)
        check("人工逐项确认后才恢复有效覆盖", cov["case"]["effective"] == 1)
        req_impact = must(c.post("/api/trace/impacts/requirement", headers=h, json={
            "project_id": pid, "requirement_id": req1["id"], "version": "v2",
            "description": "需求变化：更新后需复查价格精度"}), 201)
        check("需求变更也生成待复核项，历史需求 hash 前后可解释",
              req_impact["kind"] == "requirement" and req_impact["items"] and
              req_impact["base_hash"] != req_impact["target_hash"])

        print("== 删除策略与项目清理 ==")
        # effective 不在套件中，可删除；历史 AssetRun/TraceLink 保留，当前覆盖剔除。
        must(c.delete(f"/api/api-cases/{effective['id']}", headers=h), 204)
        matrix = must(c.get(f"/api/trace/matrix?project_id={pid}&case_id={effective['id']}", headers=h), 200)
        cov = must(c.get(f"/api/trace/coverage?project_id={pid}", headers=h), 200)
        check("删除用例保留历史运行链接并标记 deleted，当前覆盖不虚报",
              effective["id"] in matrix["deleted_case_ids"] and
              any(x["run_id"] == run1["run_id"] for x in matrix["links"]) and
              all(effective["id"] not in x["effective_case_ids"] for x in cov["endpoint"]["items"]))
        # 项目删除清理派生追溯；另一项目不受影响。
        with SessionLocal() as db:
            db.add(orm.ChangeImpact(project_id=other, analysis_key="other-impact",
                                    kind="requirement", items=[], changes=[]))
            db.commit()
        must(c.delete(f"/api/projects/{other}", headers=h), 204)
        with SessionLocal() as db:
            leftovers = {
                "requirements": db.query(orm.RequirementItem).filter_by(project_id=other).count(),
                "links": db.query(orm.TraceLink).filter_by(project_id=other).count(),
                "impacts": db.query(orm.ChangeImpact).filter_by(project_id=other).count()}
        check("删除项目清理其需求/链接/影响，不影响当前项目",
              leftovers == {"requirements": 0, "links": 0, "impacts": 0} and
              len(must(c.get(f"/api/trace/requirements?project_id={pid}", headers=h), 200)) == 3 and
              must(c.get(f"/api/trace/coverage?project_id={pid}", headers=h), 200)["project_id"] == pid,
              json.dumps(leftovers))

        evidence = {"passed": PASS, "project_id": pid, "requirement_ids": [req1["id"], req2["id"]],
                    "case_ids": [x["id"] for x in (effective, draft, disabled, unapproved, rejected)],
                    "run_ids": [run1["run_id"], run2["run_id"]],
                    "database": os.environ["DATABASE_URL"].split(":", 1)[0]}
        out = TMP / "p2_trace_evidence.json"
        out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nP2-03 PASS: {PASS} checks; evidence={out}")
        return out


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\nP2-03 FAIL after {PASS} checks: {type(exc).__name__}: {exc}")
        raise
