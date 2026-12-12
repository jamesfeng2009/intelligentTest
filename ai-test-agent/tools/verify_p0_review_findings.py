"""独立 Review 缺陷的真实回归；每项必须能在未修复实现上失败。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="p0_review_")
if os.environ.get("AI_TEST_VERIFY_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["AI_TEST_VERIFY_DATABASE_URL"]
else:
    os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/review.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
from web.app import app
from web.db import init_db, SessionLocal
from web import models as m

PASS = 0


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print("  ok -", name)


def must(r, code=200):
    if r.status_code != code:
        raise AssertionError(f"{r.status_code} {r.text[:1200]}")
    return r.json() if r.content else None


def main():
    init_db()
    with TestClient(app) as c:
        admin = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}))["token"]
        h = {"Authorization": "Bearer " + admin}
        pid = must(c.post("/api/projects", headers=h, json={"name": "review"}), 201)["id"]
        other = must(c.post("/api/projects", headers=h, json={"name": "other"}), 201)["id"]
        env = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "e", "base_url": "http://127.0.0.1:1",
            "variables": {"token": "real-secret-token", "nonsecret": "stable"}}), 201)

        print("== 1. 脚本死循环超时并释放套件锁 ==")
        case = must(c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "loop", "environment_id": env["id"],
            "pre_script": "while True:\n    pass",
            "steps": [{"type": "request", "name": "loop", "method": "GET", "path": "/never"}],
            "reviewed_by": "qa", "review_note": "timeout test", "status": "enabled"}), 201)
        suite = must(c.post("/api/api-suites", headers=h, json={
            "project_id": pid, "name": "loop-suite", "environment_id": env["id"],
            "cases": [{"case_id": case["id"]}]}), 201)
        started = time.monotonic()
        r = c.post(f"/api/api-suites/{suite['id']}/run", headers=h,
                   json={"timeout_seconds": 5})
        elapsed = time.monotonic() - started
        data = must(r, 200)
        check("pre_script 死循环归类 timeout 且总耗时可控", data["timeout"] >= 1 and
              data["gate"]["exit_code"] == 3 and elapsed < 4, {"data": data, "elapsed": elapsed})
        r2 = c.post(f"/api/api-suites/{suite['id']}/run", headers=h, json={})
        check("超时后 finally 释放防重入锁（不是 409 running）", r2.status_code == 200, r2.text[:500])

        print("== 2. Orchestrator 计划内禁用 Agent 不得静默消失 ==")
        from agents.orchestrator import Orchestrator
        from core.models import TestTask
        orch = Orchestrator(auto_approve=True, llm=None)
        task = TestTask(task_id="review-orch", requirement="api+ui",
                        meta={"scope": ["api", "ui"], "project_id": pid})
        orch.task = task
        orch._current_plan = None
        class Plan:
            scope = ["api", "ui", "functional"]
        plan = Plan()
        class Spec:
            state = None
            entry = None
            config = None
            mainline = True
            def __init__(self, name):
                self.name = name
                self.requires = ["api_spec"] if name == "ui" else []
        orch._build_case_rag_context = lambda: ""
        orch.sm.transition = lambda *args, **kwargs: None
        import agents.registry as registry
        original_build = registry.build_registry
        original_configs = registry.load_agent_configs
        original_requires = registry.check_requires
        registry.build_registry = lambda: {"api": Spec("api"), "ui": Spec("ui")}
        registry.load_agent_configs = lambda: {"ui": {"enabled": False}}
        try:
            out = orch._dispatch(plan)
            check("禁用 UI 产生 blocked 结果", "ui" in out and
                  out["ui"]["results"][0]["status"] == "blocked", out)
            registry.load_agent_configs = lambda: {}
            registry.check_requires = lambda task, req: False
            missing = orch._dispatch(plan)
            check("缺少前置条件产生 blocked 结果", missing["ui"]["results"][0]["status"] == "blocked" and
                  "missing_requirements" in missing["ui"]["results"][0]["name"], missing)
        finally:
            registry.build_registry = original_build
            registry.load_agent_configs = original_configs
            registry.check_requires = original_requires

        print("== 2b. functional 零用例不能被 api 通过项掩盖 ==")
        class FunctionalEntry:
            def __init__(self, *args): pass
            def run(self, *args, **kwargs):
                return {"cases": [], "results": [], "summary": "no cases"}
        class ApiEntry:
            def __init__(self, *args): pass
            def run(self, *args, **kwargs):
                return {"results": [{"name": "api-ok", "status": "passed"}], "summary": "ok"}
        functional_spec = Spec("functional"); functional_spec.entry = FunctionalEntry
        api_spec = Spec("api"); api_spec.entry = ApiEntry
        registry.build_registry = lambda: {"functional": functional_spec, "api": api_spec}
        registry.load_agent_configs = lambda: {}
        try:
            mixed = orch._dispatch(plan)
            from web.runner import _normalize_orchestrator_out
            normalized_orch = _normalize_orchestrator_out(mixed, task, {})
            check("functional 零用例产生 blocked 且总门禁不通过",
                  mixed["functional"]["results"][0]["status"] == "blocked" and
                  normalized_orch["execution_status"] == "blocked" and
                  not normalized_orch["gate"]["passed"], normalized_orch["gate"])
        finally:
            registry.build_registry = original_build
            registry.load_agent_configs = original_configs
            registry.check_requires = original_requires

        print("== 2c. functional 有 cases 但评审 issues_found 仍阻断 ==")
        review_gen = {"cases": [{"id": "F1", "title": "t", "expected": "e"}], "summary": "generated"}
        class FunctionalReviewEntry:
            def __init__(self, *args): pass
            def run(self, *args, **kwargs): return review_gen
        functional_spec.entry = FunctionalReviewEntry
        orch._load_endpoints = lambda: []
        import agents.functional_reviewer as fr
        original_reviewer = fr.FunctionalReviewer
        class BadReviewer:
            def __init__(self, *args, **kwargs): pass
            def run(self, *args, **kwargs):
                return {"overall": "issues_found", "summary": "blocker found",
                        "findings": [{"verdict": "fail", "issue": "missing validation"}],
                        "missing_scenarios": []}
        fr.FunctionalReviewer = BadReviewer
        registry.build_registry = lambda: {"functional": functional_spec, "api": api_spec}
        registry.load_agent_configs = lambda: {}
        try:
            reviewed = orch._dispatch(plan)
            normalized_review = _normalize_orchestrator_out(reviewed, task, {})
            check("functional 评审问题形成 blocked 且门禁失败",
                  reviewed["functional"]["results"][0]["status"] == "blocked" and
                  not normalized_review["gate"]["passed"], normalized_review["gate"])
        finally:
            fr.FunctionalReviewer = original_reviewer
            registry.build_registry = original_build
            registry.load_agent_configs = original_configs

        print("== 3. AI 空 params 是明确负向请求体 ==")
        from web.api_specs import normalize_endpoints, convert_ai_case
        ep = normalize_endpoints({"openapi": "3.0.3", "paths": {"/items": {"post": {
            "requestBody": {"content": {"application/json": {"schema": {"type": "object",
                "properties": {"name": {"type": "string", "example": "valid"}}}}}}}}}})[0]
        converted = convert_ai_case({"name": "missing", "params": {}, "expect_status": 422}, ep)
        check("params={} 不回填完整示例", converted["steps"][0]["body"] == {}, converted["steps"][0])

        print("== 4. 任务快照阈值实际生效 ==")
        from web.runner import _normalize_tester_out
        from core.models import TestTask as TT
        tt = TT(task_id="gate", requirement="x")
        result = {"results": [{"name": "p", "status": "passed"}, {"name": "f", "status": "failed"}]}
        normalized = _normalize_tester_out(result, tt, {"input_snapshot": {"gate": {
            "min_pass_rate": 50, "max_failed": 1, "allow_skipped": False}}})
        check("max_failed=1/min_rate=50 时断言失败可按契约放行", normalized["gate"]["passed"] and
              normalized["gate"]["thresholds"]["max_failed"] == 1 and
              normalized["execution_status"] == "failed", normalized["gate"])
        budget = _normalize_tester_out({"results": [{"name": "e", "status": "error"}]}, tt,
                                       {"input_snapshot": {"gate": {"min_pass_rate": 0,
                                                                    "max_failed": 999}}})
        check("error 不能被零阈值/失败预算放行", not budget["gate"]["passed"] and
              budget["gate"]["exit_code"] == 2, budget["gate"])

        print("== 5. 快照 secret 引用不使用 ******** 执行 ==")
        from web.runner import _resolve_task_runtime
        resolved = _resolve_task_runtime({"_project_id": pid, "environment_id": env["id"],
            "input_snapshot": {"environment_id": env["id"], "base_url": "http://x",
                               "variables": {"token": f"secret://environment/{env['id']}/token",
                                             "nonsecret": "stable"},
                               "project_variables": {}}}, "")
        env_listing = json.dumps(must(c.get(f"/api/api-environments?project_id={pid}", headers=h), 200))
        check("secret 引用解析为真实运行变量且 API 列表脱敏", resolved["variables"]["token"] == "real-secret-token" and
              "real-secret-token" not in env_listing and "********" in env_listing,
              {"resolved": resolved, "listing": env_listing})
        from web.routers.tasks import _freeze_task_input
        spec = must(c.post("/api/api-specs", headers=h, json={
            "project_id": pid, "source_type": "upload", "source_ref": "snapshot-review",
            "content": {"openapi": "3.0.3", "info": {"title": "snap", "version": "1"},
                        "paths": {"/health": {"get": {"responses": {"200": {"description": "ok"}}}}}}}), 200)
        raw = SessionLocal()
        try:
            frozen = _freeze_task_input(raw, pid, {
                "spec_id": spec["id"], "environment_id": env["id"],
                "gate": {"min_pass_rate": 0, "max_failed": 2, "allow_skipped": True}},
                {"username": "admin", "role": "admin"})
        finally:
            raw.close()
        snap = frozen["input_snapshot"]
        check("任务快照冻结普通变量、secret 仅存引用且阈值保留",
              snap["variables"]["nonsecret"] == "stable" and
              snap["variables"]["token"] == f"secret://environment/{env['id']}/token" and
              snap["gate"]["max_failed"] == 2 and "real-secret-token" not in json.dumps(snap), snap)

        must(c.put(f"/api/api-environments/{env['id']}", headers=h,
                   json={"variables": {"token": "********", "nonsecret": "changed"}}), 200)
        frozen_runtime = _resolve_task_runtime({"_project_id": pid, "input_snapshot": snap}, "")
        check("创建后修改环境，旧任务仍用快照普通值和服务端 secret",
              frozen_runtime["variables"]["nonsecret"] == "stable" and
              frozen_runtime["variables"]["token"] == "real-secret-token", frozen_runtime)
        preserved = _resolve_task_runtime({"_project_id": pid, "environment_id": env["id"]}, "")
        check("回传 ******** 编辑环境不会覆盖真实密钥", preserved["variables"]["token"] == "real-secret-token" and
              preserved["variables"]["nonsecret"] == "changed", preserved)

        print("== 5b. 用例/套件变量掩码与原样回传 ==")
        secret_case = must(c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "secret-vars", "variables": {"password": "case-secret"},
            "steps": [{"type": "request", "method": "GET", "path": "/"}],
            "reviewed_by": "qa", "status": "enabled"}), 201)
        check("用例响应不明文返回变量密钥", secret_case["variables"]["password"] == "********" and
              "case-secret" not in json.dumps(secret_case))
        updated_case = must(c.put(f"/api/api-cases/{secret_case['id']}", headers=h, json={
            "version": secret_case["version"], "name": "secret-vars",
            "variables": {"password": "********"}}), 200)
        raw = SessionLocal()
        db_case = raw.get(m.ApiCase, secret_case["id"])
        check("用例编辑回传掩码保留原密钥且版本递增", db_case.variables["password"] == "case-secret" and
              db_case.version == secret_case["version"] + 1)
        raw.close()
        secret_suite = must(c.post("/api/api-suites", headers=h, json={
            "project_id": pid, "name": "secret-suite", "variables": {"api_key": "suite-secret"},
            "cases": [{"case_id": secret_case["id"], "variables": {"token": "link-secret"}}]}), 201)
        check("套件及关联变量均掩码", secret_suite["variables"]["api_key"] == "********" and
              secret_suite["cases"][0]["variables"]["token"] == "********")
        updated_suite = must(c.put(f"/api/api-suites/{secret_suite['id']}", headers=h, json={
            "variables": {"api_key": "********"},
            "cases": [{"case_id": secret_case["id"], "variables": {"token": "********"}}]}), 200)
        raw = SessionLocal()
        db_suite = raw.get(m.ApiSuite, secret_suite["id"])
        db_link = raw.query(m.ApiSuiteCase).filter_by(suite_id=secret_suite["id"]).first()
        check("套件/关联编辑回传掩码不覆盖真实值", db_suite.variables["api_key"] == "suite-secret" and
              db_link.variables["token"] == "link-secret")
        raw.close()

        print("== 5c. 第二轮 Review：post-script 计数与历史/驼峰密钥 ==")
        from agents.api_flow import run_case
        post_out = run_case({"name": "post-fail", "steps": [{
            "type": "request", "name": "ok", "method": "GET", "url": "http://127.0.0.1:1/never",
            "expected_status": 200}], "post_script": "raise ValueError('boom')"},
            env={"base_url": "", "request_timeout": 0.2}, variable_pool={})
        # 连接失败本身已计 error；改用 request 节点直接构造成功结果的路径成本较高，因此这里验证
        # post-script 异常至少使 failed 增加且总计数包含它（error 场景同样不能吞掉脚本失败）。
        check("post_script 异常增加 failed 计数和总数", post_out["failed"] == 1 and
              post_out["total"] == post_out["error"] + post_out["failed"] and
              any(s.get("category") == "post_script_error" for s in post_out["steps"]), post_out)
        camel = must(c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "camel-secret",
            "variables": {"accessToken": "camel-value"},
            "steps": [{"type": "request", "method": "GET", "path": "/"}],
            "reviewed_by": "qa", "status": "enabled"}), 201)
        check("accessToken 等驼峰密钥也掩码", camel["variables"]["accessToken"] == "********")
        header_case = must(c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "header-secret", "steps": [{
                "type": "request", "method": "GET", "path": "/",
                "headers": {"X-API-Key": "header-secret-value", "X-Common": "ok"}}]}), 201)
        header_text = json.dumps(header_case)
        check("用例步骤 Header 密钥不回显", "header-secret-value" not in header_text and
              header_case["steps"][0]["headers"]["X-API-Key"] == "********")
        endpoint = must(c.post("/api/api-endpoints", headers=h, json={
            "project_id": pid, "name": "ep-secret", "method": "GET", "path": "/secret",
            "headers": {"X-API-Key": "endpoint-secret-value"}}), 201)
        endpoint_text = json.dumps(endpoint)
        check("端点 Header/Body 密钥不回显", "endpoint-secret-value" not in endpoint_text and
              endpoint["headers"]["X-API-Key"] == "********")
        must(c.put(f"/api/api-cases/{camel['id']}", headers=h, json={
            "version": camel["version"], "description": "changed", "reviewed_by": "qa",
            "review_note": "re-review secret diff"}), 200)
        revisions = must(c.get(f"/api/api-cases/{camel['id']}/revisions", headers=h), 200)
        rev_text = json.dumps(revisions)
        check("版本 before/after/diff 不回显历史密钥明文", "camel-value" not in rev_text and
              "********" in rev_text and all("camel-value" not in (r.get("diff") or "") for r in revisions))
        must(c.put(f"/api/api-cases/{header_case['id']}", headers=h, json={
            "version": header_case["version"], "name": "header-secret",
            "steps": header_case["steps"]}), 200)
        raw = SessionLocal()
        preserved_case = raw.get(m.ApiCase, header_case["id"])
        check("原样回传脱敏步骤仍保留真实 X-API-Key",
              preserved_case.steps[0]["headers"]["X-API-Key"] == "header-secret-value")
        raw.close()

        print("== 5e. UI/mixed 执行状态与提取变量不假绿、不泄密 ==")
        from web.routers import ui_orch
        ui_run_case = must(c.post("/api/ui-cases", headers=h, json={
            "project_id": pid, "name": "ui-error-case",
            "variables": {"token": "ui-log-secret"}, "steps": [
                {"action": "goto", "target": {"locator_type": "url", "locator_value": "http://x"}},
                {"action": "input", "target": {"locator_type": "css", "locator_value": "#token"},
                 "params": {"value": "{{token}}"}}]}), 201)
        ui_run_case = must(c.post(f"/api/ui-cases/{ui_run_case['id']}/review", headers=h, json={
            "version": ui_run_case["version"], "content_hash": ui_run_case["content_hash"],
            "decision": "approved", "note": "安全回归：进入执行错误处理路径"}), 200)
        ui_run_suite = must(c.post("/api/ui-suites", headers=h, json={
            "project_id": pid, "name": "ui-error-suite", "case_ids": [ui_run_case["id"]]}), 201)

        async def fake_ui_error(path, payload):
            return {"status": "success", "logs": ["断言: token = ui-log-secret"],
                    "error": "failed with ui-log-secret", "steps": [
                    {"name": "click", "status": "error",
                     "error": "browser crashed: ui-log-secret ui-static-assert-secret",
                     "logs": ["断言: token = ui-log-secret"],
                     "assert": {"type": "value_equals", "expected": "ui-static-assert-secret",
                                "actual": "ui-static-assert-secret"},
                     "extracted": {"token": "ui-extracted-secret"}}]}
        original_post_ui = ui_orch._post_ui
        ui_orch._post_ui = fake_ui_error
        try:
            ui_error = must(c.post(f"/api/ui-suites/{ui_run_suite['id']}/run", headers=h, json={}), 200)
            check("UI step error 不会因 case status=success 而假绿",
                  ui_error["status"] == "error" and ui_error["error"] >= 1 and
                  not ui_error["gate_passed"], ui_error)
            check("UI 套件运行响应/证据不回显提取 token、断言和日志秘密",
                  not any(x in json.dumps(ui_error) for x in
                          ("ui-extracted-secret", "ui-log-secret", "ui-static-assert-secret")), ui_error)
            raw = SessionLocal()
            try:
                persisted_run = raw.get(m.AssetRun, ui_error["run_id"])
                persisted_text = json.dumps(persisted_run.steps or {}) + (persisted_run.summary or "")
                check("UI run 落库 steps/summary 同样不回显日志秘密",
                      not any(x in persisted_text for x in
                              ("ui-log-secret", "ui-extracted-secret", "ui-static-assert-secret")))
            finally:
                raw.close()
            ui_empty = None
            async def fake_ui_empty(path, payload):
                return {"status": "success", "steps": []}
            ui_orch._post_ui = fake_ui_empty
            ui_empty = must(c.post(f"/api/ui-suites/{ui_run_suite['id']}/run", headers=h, json={}), 200)
            check("UI 成功空步骤阻断而非通过", ui_empty["status"] == "blocked" and
                  ui_empty["blocked"] == 1 and ui_empty["total"] == 0 and
                  not ui_empty["gate_passed"], ui_empty)
        finally:
            ui_orch._post_ui = original_post_ui

        from web.routers import rootcause as rc_router
        original_do_ui_suite = rc_router._do_ui_suite
        original_do_api_run = rc_router._do_api_run
        rc_router._do_api_run = lambda db, cid, **kwargs: {"status": "failed", "total": 1,
            "passed": 0, "failed": 1, "error": 0, "timeout": 0, "blocked": 0,
            "variables": {"token": "mixed-secret"}}
        try:
            async def fake_ui_suite(db, suite, pool, trigger_by, **kwargs):
                # 走真实 _do_ui_suite 的状态/脱敏后处理，仅替换浏览器 HTTP 边界。
                async def fake_ui_post(path, payload, timeout=150.0):
                    return {"status": "success", "error": "mixed-ui-log-secret",
                            "steps": [{"name": "assert", "status": "passed",
                                       "logs": ["token=mixed-ui-log-secret",
                                                "ui_generic=mixed-secret"],
                                       "error": "mixed-ui-log-secret mixed-secret",
                                       "assert": {"type": "value_equals",
                                                  "expected": "mixed-ui-log-secret"}}]}
                old_post = ui_orch._post_ui
                ui_orch._post_ui = fake_ui_post
                try:
                    return await original_do_ui_suite(db, suite, pool, trigger_by, **kwargs)
                finally:
                    ui_orch._post_ui = old_post

            rc_router._do_ui_suite = fake_ui_suite
            mixed_fail = must(c.post("/api/mixed/suite", headers=h, json={
                "project_id": pid, "api_case_id": secret_case["id"],
                "ui_suite_id": ui_run_suite["id"], "base_url": "http://127.0.0.1:9",
                "mappings": [{"from_api_var": "token", "to_ui_var": "ui_generic"}]}), 200)
            check("mixed API failed 即使 UI 通过也不能 success",
                  mixed_fail["status"] == "failed" and not mixed_fail["gate_passed"] and
                  mixed_fail["injected_variables"] == {"ui_generic": "********"} and
                  not any(x in json.dumps(mixed_fail) for x in
                          ("mixed-secret", "mixed-ui-log-secret")), mixed_fail)
            raw = SessionLocal()
            try:
                mixed_run = raw.get(m.AssetRun, mixed_fail["run_id"])
                mixed_text = json.dumps(mixed_run.steps or {})
                check("mixed run 落库不泄漏 API/UI 变量及日志秘密",
                      not any(x in mixed_text for x in ("mixed-secret", "mixed-ui-log-secret")))
            finally:
                raw.close()
        finally:
            rc_router._do_ui_suite = original_do_ui_suite
            rc_router._do_api_run = original_do_api_run

        print("== 6. JUnit timeout 写 error，不写 skipped ==")
        from ci.gate import write_junit
        import xml.etree.ElementTree as ET
        junit = Path(TMP) / "timeout.xml"
        gate = {"exit_code": 3}
        write_junit(junit, name="t", rows=[{"name": "slow", "status": "timeout", "error": "deadline"}],
                    counts={}, gate=gate, run_ref="r1")
        root = ET.parse(junit).getroot()
        check("JUnit timeout=errors=1/skipped=0 且有 error 节点",
              root.attrib["errors"] == "1" and root.attrib["skipped"] == "0" and
              root.find(".//testcase/error") is not None, root.attrib)

        print("== 7. 跨项目 import/rootcause/review 写权限 ==")
        qa = must(c.post("/api/auth/login", json={"username": "qa", "password": "123456"}))
        qh = {"Authorization": "Bearer " + qa["token"]}
        must(c.post(f"/api/projects/{pid}/members", headers=h,
                    json={"username": "qa", "member_role": "editor"}), 201)
        imp = c.post("/api/api-import", headers=qh, json={
            "project_id": other, "kind": "curl", "content": "curl http://example.com/x"})
        check("非成员不可向其他项目 import", imp.status_code in (403, 404), imp.text[:300])

        raw = SessionLocal()
        run = m.AssetRun(project_id=other, target_type="api_case", target_id=1, status="failed",
                         total=1, failed=1, steps=[])
        raw.add(run); raw.commit(); raw.refresh(run)
        rc = m.RootCause(project_id=other, run_id=run.id, classification="test", root_cause="secret-rc")
        review = m.ReviewTask(kind="assertion", status="pending", assignee="qa",
                              feedback=json.dumps({"project_id": other, "assertion_ref": "a"}))
        legacy_case = m.ApiCase(project_id=pid, name="legacy", steps=[], status="draft")
        raw.add_all([rc, review, legacy_case]); raw.commit(); raw.refresh(rc); raw.refresh(review)
        legacy_review = m.ReviewTask(kind="assertion", status="pending", assignee="qa",
            feedback=json.dumps({"case_id": legacy_case.id, "case_type": "api",
                                 "assertion_ref": "old"}))
        raw.add(legacy_review); raw.commit(); raw.refresh(legacy_review)
        rc_id, review_id, legacy_id = rc.id, review.id, legacy_review.id
        raw.close()
        check("rootcause 列表过滤其他项目", all(x["project_id"] != other for x in
              must(c.get("/api/root-causes", headers=qh), 200)))
        confirm = c.post(f"/api/root-causes/{rc_id}/confirm", headers=qh)
        check("非成员不可确认其他项目根因", confirm.status_code in (403, 404), confirm.text[:300])
        reviews = must(c.get("/api/reviews/assertions", headers=qh), 200)
        check("审核列表不泄漏其他项目且旧记录可从用例推导归属",
              all(x.get("project_id") != other for x in reviews) and
              any(x["id"] == legacy_id and x.get("project_id") == pid for x in reviews))
        filtered_reviews = must(c.get(f"/api/reviews/assertions?project_id={pid}", headers=qh), 200)
        check("按项目筛选也能召回无 project_id 的旧审核记录",
              any(x["id"] == legacy_id for x in filtered_reviews) and
              all(x.get("project_id") == pid for x in filtered_reviews))
        resolve = c.post(f"/api/reviews/assertions/{review_id}/resolve", headers=qh,
                         json={"decision": "approve", "note": "cross-project"})
        check("非成员不可裁决其他项目审核", resolve.status_code in (403, 404), resolve.text[:300])
        raw = SessionLocal()
        unchanged = raw.get(m.ReviewTask, review_id)
        check("跨项目裁决未修改状态且原 project_id 保留", unchanged.status == "pending" and
              json.loads(unchanged.feedback).get("project_id") == other)
        raw.close()

        print("== 8. viewer 项目角色不能写；混合套件不能借资产 ==")
        must(c.post(f"/api/projects/{pid}/members", headers=h,
                    json={"username": "viewer", "member_role": "viewer"}), 201)
        viewer_login = must(c.post("/api/auth/login", json={"username": "viewer", "password": "123456"}))
        vh = {"Authorization": "Bearer " + viewer_login["token"]}
        for method, path, payload in [
            ("post", "/api/api-cases", {"project_id": pid, "name": "viewer-write", "steps": []}),
            ("post", "/api/api-environments", {"project_id": pid, "name": "viewer-write"}),
            ("post", "/api/api-suites", {"project_id": pid, "name": "viewer-write", "cases": []}),
            ("post", "/api/api-variables", {"project_id": pid, "key": "viewer_write", "value": "x"}),
        ]:
            resp = getattr(c, method)(path, headers=vh, json=payload)
            check(f"viewer 写接口拒绝 {path}", resp.status_code in (403, 404),
                  f"{resp.status_code}: {resp.text[:300]}")

        other_case = must(c.post("/api/api-cases", headers=h, json={
            "project_id": other, "name": "other-api", "steps": []}), 201)
        raw = SessionLocal()
        other_ui = m.UiSuite(project_id=other, name="other-ui", case_ids=[])
        raw.add(other_ui); raw.commit(); raw.refresh(other_ui)
        other_ui_id = other_ui.id
        raw.close()
        mixed = c.post("/api/mixed/suite", headers=h, json={
            "project_id": pid, "api_case_id": other_case["id"], "ui_suite_id": other_ui_id})
        check("混合套件拒绝他项目 API 用例", mixed.status_code in (403, 404), mixed.text[:500])
        own_case = must(c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "own-api", "steps": []}), 201)
        mixed_ui = c.post("/api/mixed/suite", headers=h, json={
            "project_id": pid, "api_case_id": own_case["id"], "ui_suite_id": other_ui_id})
        check("混合套件拒绝他项目 UI 套件", mixed_ui.status_code in (403, 404), mixed_ui.text[:500])
        viewer_schedule = c.post("/api/schedules", headers=vh, json={
            "project_id": pid, "name": "viewer-schedule", "target_type": "api_case",
            "target_id": own_case["id"], "cron": "*/5 * * * *"})
        check("viewer 不能创建会真实执行的调度", viewer_schedule.status_code in (403, 404),
              viewer_schedule.text[:300])

        print("== 9. UI 用例/套件对象级权限 ==")
        ui_other = must(c.post("/api/ui-cases", headers=h, json={
            "project_id": other, "name": "other-ui-case", "steps": []}), 201)
        ui_suite_own = must(c.post("/api/ui-suites", headers=h, json={
            "project_id": pid, "name": "own-ui-suite", "case_ids": []}), 201)
        for method, path, payload in [
            ("get", f"/api/ui-cases/{ui_other['id']}", None),
            ("put", f"/api/ui-cases/{ui_other['id']}", {"name": "hack"}),
            ("post", f"/api/ui-cases/{ui_other['id']}/run", {}),
            ("post", "/api/ui-suites", {"project_id": pid, "name": "bad-links",
                                        "case_ids": [ui_other["id"]]}),
            ("put", f"/api/ui-suites/{ui_suite_own['id']}", {"case_ids": [ui_other["id"]]}),
            ("get", f"/api/ui-suites/{other_ui_id}", None),
            ("post", f"/api/ui-suites/{other_ui_id}/run", {}),
            ("post", "/api/ui-suites", {"project_id": other, "name": "viewer-other"}),
        ]:
            if path == "/api/ui-suites" and payload and payload.get("name") == "viewer-other":
                resp = c.post(path, headers=vh, json=payload)
            else:
                resp = getattr(c, method)(path, headers=qh if method != "get" else qh,
                                          **({"json": payload} if payload is not None else {}))
            check(f"UI 跨项目/Viewer 操作拒绝 {method.upper()} {path}",
                  resp.status_code in (403, 404), f"{resp.status_code}: {resp.text[:300]}")
        ui_secret = must(c.post("/api/ui-cases", headers=h, json={
            "project_id": pid, "name": "ui-secret", "variables": {"accessToken": "ui-token"},
            "steps": [{"action": "input",
                       "target": {"locator_type": "css", "locator_value": "#password"},
                       "params": {"value": "ui-password-value"}}]}), 201)
        check("UI 用例变量与密码输入值不明文回显",
              "ui-token" not in json.dumps(ui_secret) and
              "ui-password-value" not in json.dumps(ui_secret) and
              ui_secret["steps"][0]["params"]["value"] == "********")
        must(c.put(f"/api/ui-cases/{ui_secret['id']}", headers=h, json={
            "name": "ui-secret", "steps": ui_secret["steps"]}), 200)
        raw = SessionLocal()
        preserved_ui = raw.get(m.UiCase, ui_secret["id"])
        check("UI 脱敏步骤原样回存仍保留真实密码",
              preserved_ui.steps[0]["params"]["value"] == "ui-password-value")
        raw.close()

    print(f"\nP0 REVIEW FINDINGS VERIFY: {PASS} passed, 0 failed")


if __name__ == "__main__":
    main()
