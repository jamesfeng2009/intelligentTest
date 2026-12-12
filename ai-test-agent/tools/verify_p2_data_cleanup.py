#!/usr/bin/env python3
"""P2-02 真实验收：认证 setup、资源变量、失败保留、授权清理和审计。

默认临时 SQLite + 本地 uvicorn demo；AI_TEST_VERIFY_DATABASE_URL 可指定 PG 独立库。
"""
from __future__ import annotations

import copy
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p2_cleanup_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/verify.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402
import uvicorn  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from examples.demo_api import app as demo_app, PRODUCTS, LIFECYCLE  # noqa: E402
from web.app import app  # noqa: E402
from web.db import init_db  # noqa: E402

PASS = 0
RUN_RESPONSES: list[dict] = []
ISSUED_SECRETS: set[str] = set()


def check(name, condition, detail=""):
    global PASS
    if not condition:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def must(resp, code=200, label=""):
    if resp.status_code != code:
        raise AssertionError(f"{label}: {resp.status_code} {resp.text[:1800]}")
    if not resp.content:
        return None
    if "application/json" in resp.headers.get("content-type", ""):
        return resp.json()
    return resp.text


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def request_step(name, method, path, status=200, body=None, headers=None, assertions=None,
                 extractors=None, cleanup=None):
    assertion = list(assertions or [])
    if status is not None and not any(a.get("target") == "status_code" for a in assertion):
        assertion.append({"target": "status_code", "comparator": "equals", "expected": status})
    step = {"type": "request", "name": name, "method": method, "path": path,
            "body": body, "headers": headers or {}, "assertions": assertion,
            "extractors": extractors or [], "timeout": 10}
    if name == "setup-login":
        step["auth_setup"] = True
    if cleanup:
        step["cleanup"] = cleanup
    return step


def login_setup():
    return request_step("setup-login", "POST", "/api/v1/login", 200,
                        body={"username": "{{username}}", "password": "{{password}}"},
                        extractors=[{"name": "token", "from": "body", "path": "$.token"},
                                    {"name": "session_cookie", "from": "cookie", "path": "demo_session"}])


def auth_headers():
    return {"Authorization": "Bearer {{token}}"}


def lifecycle_case(name="lifecycle", *, main_steps=None, teardown=None, policy=None,
                   required=None, variables=None):
    create = request_step("create-product", "POST", "/api/v1/products", 201,
                          headers=auth_headers(), body={"name": "p2-cleanup", "price": 12.5},
                          extractors=[{"name": "product_id", "from": "body", "path": "$.id"},
                                       {"name": "created_name", "from": "body", "path": "$.name"}])
    query = request_step("query-product", "GET", "/api/v1/products/{{product_id}}", 200,
                         headers=auth_headers(), assertions=[
                             {"target": "body_json", "path": "$.name", "comparator": "equals",
                              "expected": "p2-cleanup"}])
    delete = request_step("delete-product", "DELETE", "/api/v1/products/{{product_id}}", 204,
                           headers=auth_headers(),
                           cleanup={"enabled": True, "resource_kind": "product",
                                    "allowed_paths": ["/api/v1/products/{product_id}"]},
                           )
    delete["resource"] = {"kind": "product", "project_id": None, "environment_id": None,
                          "ref": "{{product_id}}"}
    return {
        "name": name, "endpoint_id": 0, "steps": main_steps if main_steps is not None else [create, query],
        "setup_steps": [login_setup()],
        "teardown_steps": teardown if teardown is not None else [delete],
        "cleanup_policy": policy or {"enabled": True, "on_failure": "always"},
        "required_variables": required if required is not None else ["username", "password"],
        "resource_plan": {"kind": "product", "id_variable": "product_id"},
        "variables": variables or {}, "status": "draft", "reviewed_by": "qa",
        "tags": ["p2-cleanup"],
    }


def create_case(c, h, pid, env_id, payload):
    return must(c.post("/api/api-cases", headers=h, json={**payload, "project_id": pid,
                                                         "environment_id": env_id}), 201, "create case")


def run_case(c, h, cid, **extra):
    result = must(c.post(f"/api/api-cases/{cid}/run", headers=h,
                         json={"trigger_type": "manual", **extra}), 200, "run case")
    RUN_RESPONSES.append(result)
    return result


def main():
    init_db()
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(demo_app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(80):
        try:
            if requests.get(base + "/healthz", timeout=.5).ok:
                break
        except Exception:
            time.sleep(.1)

    import agents.api_flow as api_flow
    real_sender = api_flow.default_sender

    def capturing_sender(req):
        resp = real_sender(req)
        if req.get("method") == "POST" and str(req.get("url", "")).endswith("/api/v1/login"):
            body = resp.get("json") or {}
            if body.get("token"):
                ISSUED_SECRETS.add(str(body["token"]))
            from http.cookies import SimpleCookie
            cookie = SimpleCookie()
            try:
                cookie.load(str((resp.get("headers") or {}).get("Set-Cookie") or ""))
                for morsel in cookie.values():
                    if morsel.value:
                        ISSUED_SECRETS.add(morsel.value)
            except Exception:
                pass
        return resp

    api_flow.default_sender = capturing_sender
    with TestClient(app) as c:
        token = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}), 200)["token"]
        h = {"Authorization": f"Bearer {token}"}
        pid = must(c.post("/api/projects", headers=h, json={"name": "P2 Cleanup", "key": "P2C"}), 201)["id"]
        # 项目级清理开关默认关闭；先开启，环境仍需单独授权。
        must(c.put(f"/api/projects/{pid}/test-data-policy", headers=h,
                   json={"cleanup_enabled": True, "resource_ttl_hours": 24}), 200)
        env = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "local-test", "base_url": base,
            "environment_type": "test", "cleanup_allowed": True,
            "cleanup_methods": ["DELETE"],
            "cleanup_path_whitelist": ["/api/v1/products/{product_id}"],
            "variables": {"username": "admin", "password": "123456"}, "is_default": True}), 201)
        env_id = env["id"]

        print("== TR-8.1 setup 认证、变量与 Cookie ==")
        whoami = request_step("whoami-cookie", "GET", "/api/v1/auth/whoami", 200,
                              assertions=[{"target": "body_json", "path": "$.method",
                                            "comparator": "equals", "expected": "cookie"}])
        payload = lifecycle_case("cookie-setup")
        payload["steps"].insert(0, whoami)
        cid = create_case(c, h, pid, env_id, payload)["id"]
        # 生命周期写用例未确认 write_scope 时必须在创建前阻断。
        denied = run_case(c, h, cid)
        check("未确认写范围时首个业务写请求 blocked（认证 setup 除外）", denied["status"] == "blocked" and
              any(s.get("reason_code") == "write_scope_confirmation_required" for s in denied["steps"]) and
              denied["setup"]["status"] == "passed",
              json.dumps(denied, ensure_ascii=False)[:1600])
        # 登录 setup 可执行；只读 whoami 已执行，主流程在第一个 POST 前停止。
        created_before = list(LIFECYCLE["created"])
        deleted_before = list(LIFECYCLE["deleted"])
        result = run_case(c, h, cid, confirm_write_scope=True, allow_cleanup=True)
        created_now = [x for x in LIFECYCLE["created"] if x not in created_before]
        deleted_now = [x for x in LIFECYCLE["deleted"] if x not in deleted_before]
        check("Bearer 变量与 Cookie Jar 贯穿 setup/main/teardown", result["status"] == "passed" and
              result["cleanup"]["status"] == "passed" and
              result["setup"]["steps"][0]["status"] == "passed" and
              result["steps"][0]["status"] == "passed", json.dumps(result, ensure_ascii=False)[:2200])
        check("真实创建的资源已由清理删除", len(created_now) == 1 and deleted_now == created_now and
              created_now[0] not in PRODUCTS, f"created={created_now} deleted={deleted_now}")
        resources = must(c.get(f"/api/test-data-resources?project_id={pid}&run_id={result['run_id']}",
                               headers=h), 200)
        check("成功清理的资源登记为 cleaned 且只有摘要/到期时间",
              len(resources) == 1 and resources[0]["state"] == "cleaned" and
              resources[0]["cleanup_result"] == "passed" and resources[0]["expires_at"] and
              str(created_now[0]) not in json.dumps(resources),
              json.dumps(resources, ensure_ascii=False)[:1200])
        audits = must(c.get(f"/api/cleanup-audits?project_id={pid}&case_id={cid}", headers=h), 200)
        check("清理审计绑定真实 run/resource 摘要且不回显 token/资源 ID", len(audits) >= 1 and
              audits[-1]["decision"] == "allowed" and audits[-1]["result"] == "passed" and
              audits[-1]["run_id"] > 0 and audits[-1]["resource_ref"].startswith("sha256:") and
              all(str(x) not in json.dumps(audits) for x in created_now) and
              token not in json.dumps(audits),
              json.dumps(audits, ensure_ascii=False)[:1500])

        print("== TR-8.1 缺失变量在请求前 blocked ==")
        missing_payload = lifecycle_case("missing-variable")
        missing_payload["required_variables"] = ["username", "password", "missing_owner"]
        missing_payload["steps"][0]["body"]["owner"] = "{{missing_owner}}"
        missing_payload["setup_steps"][0]["body"]["owner"] = "{{missing_owner}}"
        mid = create_case(c, h, pid, env_id, missing_payload)["id"]
        blocked = run_case(c, h, mid, confirm_write_scope=True, allow_cleanup=True,
                           variables={"username": "admin", "password": "123456"})
        check("缺失变量返回 blocked 且列出变量/阶段", blocked["status"] == "blocked" and
              blocked["preflight"]["ok"] is False and
              any(x["variable"] == "missing_owner" for x in blocked["preflight"]["missing"]),
              json.dumps(blocked, ensure_ascii=False)[:1600])
        check("预检失败没有创建商品", all(s.get("name") != "create-product" for s in blocked["steps"]))
        unused_required = lifecycle_case("unused-required-variable")
        unused_required["required_variables"] = ["username", "password", "unused_required_secret"]
        urid = create_case(c, h, pid, env_id, unused_required)["id"]
        unused_blocked = run_case(c, h, urid, confirm_write_scope=True, allow_cleanup=True)
        check("required_variables 即使未被引用也在请求前阻断",
              unused_blocked["execution_status"] == "blocked" and
              any(x["variable"] == "unused_required_secret" and x["phase"] == "preflight"
                  for x in unused_blocked["preflight"]["missing"]) and
              not unused_blocked.get("setup", {}).get("steps"),
              json.dumps(unused_blocked.get("preflight"), ensure_ascii=False)[:1200])
        runs = must(c.get(f"/api/asset-runs?project_id={pid}&target_type=api_case&target_id={mid}", headers=h), 200)
        run_items = runs.get("items") if isinstance(runs, dict) else runs
        check("blocked 预检也持久化 AssetRun", len(run_items or []) >= 1 and
              run_items[0]["status"] in ("blocked", "failed"),
              json.dumps(run_items[:1], ensure_ascii=False)[:1000])

        no_extract_payload = lifecycle_case("missing-extracted-variable")
        no_extract_payload["steps"][0]["extractors"] = []
        nex_id = create_case(c, h, pid, env_id, no_extract_payload)["id"]
        before_nex = list(LIFECYCLE["created"])
        nex_result = run_case(c, h, nex_id, confirm_write_scope=True, allow_cleanup=True)
        check("删除 ID 提取器后执行前 blocked 并指出 product_id/步骤",
              nex_result["status"] == "blocked" and
              any(x["variable"] == "product_id" and "query-product" in x["step"] or
                  x["variable"] == "product_id" and "delete-product" in x["step"]
                  for x in nex_result["preflight"]["missing"]),
              json.dumps(nex_result.get("preflight"), ensure_ascii=False)[:1600])
        check("缺失提取变量预检不创建资源", [x for x in LIFECYCLE["created"] if x not in before_nex] == [])

        print("== TR-8.1 API Key 认证 ==")
        apikey_payload = lifecycle_case("apikey-setup")
        apikey_payload["setup_steps"] = [request_step(
            "setup-apikey", "GET", "/api/v1/auth/whoami", 200,
            headers={"X-API-Key": "{{api_key}}"},
            assertions=[{"target": "body_json", "path": "$.method",
                          "comparator": "equals", "expected": "api_key"}])]
        apikey_payload["required_variables"] = ["api_key"]
        # 主流程不再依赖 token；Cookie jar 可为空，商品接口本身不强制鉴权。
        apikey_payload["steps"][0]["headers"] = {"X-API-Key": "{{api_key}}"}
        apikey_payload["steps"][1]["headers"] = {"X-API-Key": "{{api_key}}"}
        apikey_payload["teardown_steps"][0]["headers"] = {"X-API-Key": "{{api_key}}"}
        akid = create_case(c, h, pid, env_id, apikey_payload)["id"]
        ak_result = run_case(c, h, akid, confirm_write_scope=True, allow_cleanup=True,
                             variables={"api_key": "local-demo-api-key"})
        check("API Key 变量可用于 setup 和后续资源请求且清理成功",
              ak_result["execution_status"] == "passed" and
              ak_result["setup"]["steps"][0]["status"] == "passed" and
              ak_result["cleanup"]["status"] == "passed",
              json.dumps({k: ak_result.get(k) for k in ("execution_status", "setup", "cleanup")}, ensure_ascii=False)[:1800])

        print("== TR-8.2 主流程失败保留现场 ==")
        fail_payload = lifecycle_case("preserve-on-failure", policy={"enabled": True, "on_failure": "preserve"})
        fail_payload["steps"][1]["assertions"].append({"target": "body_json", "path": "$.name",
                                                        "comparator": "equals", "expected": "deliberate-mismatch"})
        fid = create_case(c, h, pid, env_id, fail_payload)["id"]
        before_failed = list(LIFECYCLE["created"])
        failed = run_case(c, h, fid, confirm_write_scope=True, allow_cleanup=True)
        failed_created = [x for x in LIFECYCLE["created"] if x not in before_failed]
        check("主流程 failed 不被清理覆盖且 cleanup=preserved", failed["main_status"] == "failed" and
              failed["status"] == "failed" and failed["cleanup"]["status"] == "preserved" and
              failed["cleanup"]["counts"]["skipped"] == 1,
              json.dumps({k: failed.get(k) for k in ("status", "main_status", "cleanup", "error")}, ensure_ascii=False)[:1800])
        check("preserve 策略下资源仍存在", len(failed_created) == 1 and
              failed_created[0] in PRODUCTS and failed_created[0] not in LIFECYCLE["deleted"],
              f"created={failed_created}")
        from datetime import datetime, timedelta
        from web.db import SessionLocal as ResourceSession
        from web import models as orm
        with ResourceSession() as db:
            row = db.query(orm.TestDataResource).filter_by(run_id=failed["run_id"]).one()
            row.expires_at = datetime.now() - timedelta(minutes=1)
            db.commit()
        expired = must(c.get(f"/api/test-data-resources?project_id={pid}&expired=true", headers=h), 200)
        check("保留现场资源可标记过期但不会被自动删除",
              any(x["run_id"] == failed["run_id"] and x["expired"] and x["state"] == "active"
                  for x in expired) and failed_created[0] in PRODUCTS,
              json.dumps(expired, ensure_ascii=False)[:1400])

        print("== TR-8.3 生产/路径/开关/批量删除防护 ==")
        prod = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "production-like", "base_url": base,
            "environment_type": "production", "cleanup_allowed": True,
            "cleanup_path_whitelist": ["/api/v1/products/{product_id}"],
            "variables": {"username": "admin", "password": "123456"}}), 201)
        prod_payload = lifecycle_case("production-denied")
        prod_id = create_case(c, h, pid, prod["id"], prod_payload)["id"]
        prod_result = run_case(c, h, prod_id, confirm_write_scope=True, allow_cleanup=True)
        check("生产环境即使显式确认也禁止 setup 写", prod_result["status"] == "blocked" and
              any(s.get("reason_code") == "production_write_forbidden"
                  for s in prod_result["steps"] + prod_result["setup"]["steps"]),
              json.dumps(prod_result, ensure_ascii=False)[:1400])
        # 直接检查清理授权，覆盖主流程只读但 teardown 恶意集合删除的路径。
        bulk_payload = lifecycle_case("bulk-delete-denied")
        bulk_payload["teardown_steps"][0]["path"] = "/api/v1/products"
        bulk_payload["teardown_steps"][0]["cleanup"]["allowed_paths"] = ["/api/v1/products"]
        bulk_id = create_case(c, h, pid, env_id, bulk_payload)["id"]
        bulk_result = run_case(c, h, bulk_id, confirm_write_scope=True, allow_cleanup=True)
        check("集合/批量删除在发送前 blocked 且审计 rejected", bulk_result["cleanup"]["status"] == "blocked" and
              any(s.get("reason_code") == "bulk_delete_forbidden" for s in bulk_result["cleanup"]["steps"]),
              json.dumps(bulk_result.get("cleanup"), ensure_ascii=False)[:1600])
        bulk_audits = must(c.get(f"/api/cleanup-audits?project_id={pid}&case_id={bulk_id}", headers=h), 200)
        check("拒绝清理有安全审计", any(x["decision"] == "rejected" and
              x["reason_code"] == "bulk_delete_forbidden" for x in bulk_audits),
              json.dumps(bulk_audits, ensure_ascii=False)[:1200])
        # 环境白名单不包含 /admin/reset，即使步骤自带白名单也不能覆盖环境边界。
        evil_payload = lifecycle_case("path-escape-denied")
        evil_payload["teardown_steps"][0]["path"] = "/api/v1/admin/products/{{product_id}}"
        evil_payload["teardown_steps"][0]["cleanup"]["allowed_paths"] = ["/api/v1/admin/products/{product_id}"]
        evil_id = create_case(c, h, pid, env_id, evil_payload)["id"]
        evil_result = run_case(c, h, evil_id, confirm_write_scope=True, allow_cleanup=True)
        check("步骤不能自行扩大环境清理路径白名单", evil_result["cleanup"]["status"] == "blocked" and
              any(s.get("reason_code") == "cleanup_path_not_whitelisted"
                  for s in evil_result["cleanup"]["steps"]),
              json.dumps(evil_result.get("cleanup"), ensure_ascii=False)[:1400])

        # 项目开关关闭：仅影响 teardown，主流程仍可执行；不得发送 DELETE。
        must(c.put(f"/api/projects/{pid}/test-data-policy", headers=h,
                   json={"cleanup_enabled": False}), 200)
        project_off_id = create_case(c, h, pid, env_id, lifecycle_case("project-cleanup-off"))["id"]
        before_off_deletes = list(LIFECYCLE["deleted"])
        off_result = run_case(c, h, project_off_id, confirm_write_scope=True, allow_cleanup=True)
        check("项目未启用 cleanup 时拒绝 DELETE 且主流程不受影响",
              off_result["main_status"] == "passed" and off_result["cleanup"]["status"] == "blocked" and
              any(s.get("reason_code") == "project_cleanup_disabled"
                  for s in off_result["cleanup"]["steps"]) and
              [x for x in LIFECYCLE["deleted"] if x not in before_off_deletes] == [],
              json.dumps(off_result.get("cleanup"), ensure_ascii=False)[:1400])
        must(c.put(f"/api/projects/{pid}/test-data-policy", headers=h,
                   json={"cleanup_enabled": True}), 200)

        unauthorized_env = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "cleanup-disabled", "base_url": base,
            "environment_type": "test", "cleanup_allowed": False,
            "variables": {"username": "admin", "password": "123456"}}), 201)
        env_off_id = create_case(c, h, pid, unauthorized_env["id"],
                                 lifecycle_case("environment-cleanup-off"))["id"]
        env_off_result = run_case(c, h, env_off_id, confirm_write_scope=True, allow_cleanup=True)
        check("环境未授权 cleanup 时拒绝删除", env_off_result["cleanup"]["status"] == "blocked" and
              any(s.get("reason_code") == "environment_cleanup_disabled"
                  for s in env_off_result["cleanup"]["steps"]),
              json.dumps(env_off_result.get("cleanup"), ensure_ascii=False)[:1200])

        other_pid = must(c.post("/api/projects", headers=h, json={"name": "Other", "key": "P2O"}), 201)["id"]
        cross_payload = lifecycle_case("cross-project-resource")
        cross_payload["teardown_steps"][0]["resource"]["project_id"] = other_pid
        cross_id = create_case(c, h, pid, env_id, cross_payload)["id"]
        cross_result = run_case(c, h, cross_id, confirm_write_scope=True, allow_cleanup=True)
        check("跨项目资源清理在请求前拒绝", cross_result["cleanup"]["status"] == "blocked" and
              any(s.get("reason_code") == "cross_project_resource"
                  for s in cross_result["cleanup"]["steps"]),
              json.dumps(cross_result.get("cleanup"), ensure_ascii=False)[:1200])

        print("== TR-8.2 清理失败独立阻断 ==")
        bad_cleanup = lifecycle_case("cleanup-failure")
        bad_cleanup["teardown_steps"][0]["path"] = "/api/v1/products/99999999"
        bad_cleanup["teardown_steps"][0]["resource_id"] = "99999999"
        bad_cleanup["teardown_steps"][0]["cleanup"]["allowed_paths"] = ["/api/v1/products/{product_id}"]
        bad_id = create_case(c, h, pid, env_id, bad_cleanup)["id"]
        bad_result = run_case(c, h, bad_id, confirm_write_scope=True, allow_cleanup=True)
        check("主流程 passed 但清理 404 时执行 error 且发布门禁 blocked",
              bad_result["main_status"] == "passed" and
              bad_result["cleanup"]["status"] == "failed" and bad_result["error"] >= 1 and
              bad_result["execution_status"] == "error" and bad_result["status"] == "blocked",
              json.dumps({k: bad_result.get(k) for k in ("status", "main_status", "error", "failed", "cleanup")}, ensure_ascii=False)[:1800])

        multi_payload = lifecycle_case("multi-cleanup-audit")
        first_delete = copy.deepcopy(multi_payload["teardown_steps"][0])
        first_delete["name"] = "delete-created-first"
        second_delete = copy.deepcopy(first_delete)
        second_delete["name"] = "delete-missing-second"
        second_delete["path"] = "/api/v1/products/99999998"
        second_delete["resource_id"] = "99999998"
        second_delete["resource"]["ref"] = "99999998"
        multi_payload["teardown_steps"] = [first_delete, second_delete]
        multi_id = create_case(c, h, pid, env_id, multi_payload)["id"]
        multi_result = run_case(c, h, multi_id, confirm_write_scope=True, allow_cleanup=True)
        multi_audits = must(c.get(f"/api/cleanup-audits?project_id={pid}&case_id={multi_id}", headers=h), 200)
        multi_audits = sorted(multi_audits, key=lambda x: x["id"])
        import hashlib
        first_ref = "sha256:" + hashlib.sha256(str(LIFECYCLE["created"][-1]).encode()).hexdigest()[:16]
        second_ref = "sha256:" + hashlib.sha256(b"99999998").hexdigest()[:16]
        check("多清理步骤审计按请求顺序精确关联各自结果/资源",
              [x["result"] for x in multi_audits] == ["passed", "failed"] and
              [x["resource_ref"] for x in multi_audits] == [first_ref, second_ref] and
              [x["status"] for x in multi_result["cleanup"]["steps"]] == ["passed", "failed"],
              json.dumps({"audits": multi_audits,
                          "steps": multi_result["cleanup"]["steps"]}, ensure_ascii=False)[:1800])

        print("== 套件共享资源与清理 ==")
        suite_case = lifecycle_case("suite-lifecycle")
        sc = create_case(c, h, pid, env_id, suite_case)
        scid = sc["id"]
        must(c.put(f"/api/api-cases/{scid}", headers=h, json={
            "version": sc["version"], "status": "enabled", "reviewed_by": "qa-p2"}), 200)
        suite = must(c.post("/api/api-suites", headers=h, json={
            "project_id": pid, "name": "suite-cleanup", "environment_id": env_id,
            "case_ids": [scid], "fail_strategy": "abort"}), 201)
        suite_run = must(c.post(f"/api/api-suites/{suite['id']}/run", headers=h,
                                json={"confirm_write_scope": True, "allow_cleanup": True}), 200)
        RUN_RESPONSES.append(suite_run)
        suite_cases = suite_run.get("cases") or suite_run.get("case_results") or []
        check("套件执行同一 setup/变量/清理策略", suite_run["status"] in ("passed", "failed") and
              len(suite_cases) == 1 and (suite_run.get("counts") or {}).get("total", 0) >= 2,
              json.dumps({k: suite_run.get(k) for k in ("status", "counts", "cases")}, ensure_ascii=False)[:1800])
        suite_audits = must(c.get(f"/api/cleanup-audits?project_id={pid}&case_id={scid}", headers=h), 200)
        check("套件清理同样落审计且结果 passed", any(x["result"] == "passed" and x["run_id"] > 0
              for x in suite_audits), json.dumps(suite_audits, ensure_ascii=False)[:1200])

        print("== TR-8.4 响应/Run/Task/日志/Cookie 不泄密 ==")
        check("捕获到真实 demo 签发的 token 与 cookie 样本", len(ISSUED_SECRETS) >= 2,
              f"count={len(ISSUED_SECRETS)}")
        response_blob = json.dumps(RUN_RESPONSES, ensure_ascii=False, default=str)
        response_leaks = [x for x in ISSUED_SECRETS if x in response_blob]
        check("所有实际运行 HTTP 响应（含 setup/cleanup/套件）不回显签发秘密",
              not response_leaks, f"leaked_count={len(response_leaks)}")
        run_list = must(c.get(f"/api/asset-runs?project_id={pid}&limit=200", headers=h), 200)
        listed_runs = run_list.get("items") if isinstance(run_list, dict) else run_list
        detail_blobs = [json.dumps(listed_runs, ensure_ascii=False, default=str)]
        report_leaks = []
        for row in listed_runs or []:
            rid = row.get("id")
            detail = must(c.get(f"/api/asset-runs/{rid}", headers=h), 200)
            detail_blobs.append(json.dumps(detail, ensure_ascii=False, default=str))
            report = c.get(f"/api/asset-runs/{rid}/report", headers=h)
            must(report, 200, f"run report {rid}")
            for secret in ISSUED_SECRETS:
                if secret and secret in report.text:
                    report_leaks.append((rid, "issued_secret"))
        detail_blob = "\n".join(detail_blobs)
        detail_leaks = [x for x in ISSUED_SECRETS if x in detail_blob]
        check("Run 列表/详情与离线报告不回显签发 token/Cookie",
              not detail_leaks and not report_leaks,
              f"detail={len(detail_leaks)} report={report_leaks[:5]} runs={len(listed_runs or [])}")
        from web.db import SessionLocal
        from web import models as orm
        from web.api_assets import redact_evidence
        with SessionLocal() as db:
            runs = db.query(orm.AssetRun).filter_by(project_id=pid).all()
            cases = db.query(orm.ApiCase).filter_by(project_id=pid).all()
            tasks = db.query(orm.Task).filter_by(project_id=pid).all()
            audit_rows = db.query(orm.CleanupAudit).filter_by(project_id=pid).all()
            raw_blobs = [json.dumps(x.steps or [], ensure_ascii=False, default=str) +
                         json.dumps(x.context or {}, ensure_ascii=False, default=str) for x in runs]
            raw_blobs += [json.dumps({k: getattr(x, k, None) for k in
                                      ("steps", "setup_steps", "teardown_steps", "variables", "source", "review")},
                                     ensure_ascii=False, default=str) for x in cases]
            raw_blobs += [json.dumps(x.result or {}, ensure_ascii=False, default=str) +
                          json.dumps(x.context or {}, ensure_ascii=False, default=str) for x in tasks]
            raw_blobs += [json.dumps([{"ref": a.resource_ref, "detail": a.detail,
                                       "path": a.path_template} for a in audit_rows], ensure_ascii=False)]
            # 登录 token 从 demo 不回读；使用本次 API 登录 token、固定密码及 cookie 名称外的
            # 任意敏感形态作为扫描样本。运行上下文不应保存解析后的密码。
            secrets_to_scan = [token, "local-demo-api-key", '"password": "123456"',
                               '"password":"123456"', "password=123456"]
            leaked = [(i, secret) for i, blob in enumerate(raw_blobs)
                      for secret in secrets_to_scan if secret and secret in blob]
            check("AssetRun/Case/Task/审计原始 JSON 无密码、平台 token、API Key", not leaked,
                  f"leaked locations={leaked[:5]}")
            cookie_value = "session-secret-value-7q3"
            redacted = json.dumps(redact_evidence({
                "headers": {"Set-Cookie": f"demo_session={cookie_value}; HttpOnly; Path=/"},
                "request": {"headers": {"Cookie": f"demo_session={cookie_value}"}},
                "logs": [f"Cookie: demo_session={cookie_value}"],
            }), ensure_ascii=False)
            check("Set-Cookie/Cookie 证据脱敏且不破坏 HttpOnly 属性",
                  cookie_value not in redacted and "demo_session=********" in redacted and
                  "HttpOnly" in redacted, redacted)

        evidence = {"passed": PASS, "project_id": pid, "case_ids": [cid, mid, fid, prod_id, bulk_id, evil_id, bad_id],
                    "preserved_resource_count": len(failed_created),
                    "database": os.environ["DATABASE_URL"].split(":", 1)[0],
                    "base_url": base}
        out = TMP / "p2_cleanup_evidence.json"
        out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nP2-02 PASS: {PASS} checks; evidence={out}")
        return out


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\nP2-02 FAIL after {PASS} checks: {type(exc).__name__}: {exc}")
        raise
