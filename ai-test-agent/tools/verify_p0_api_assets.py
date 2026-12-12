"""P0-04/05/08/09/11/12 真实 API E2E。

使用临时 SQLite、FastAPI TestClient 和本地真实 HTTP demo；LLM 未配置时为 MockLLM，
只验证确定性生成与资产/执行链路，不代表真实模型生成质量。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="p0_api_verify_")
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/verify.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ.pop("AI_TEST_LLM_API_KEY", None)
sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from web.app import app  # noqa: E402
from web.db import engine, init_db  # noqa: E402
from web import models as m  # noqa: E402
from web.db import SessionLocal  # noqa: E402
from examples.demo_api import app as demo_app  # noqa: E402

PASS = 0
FAILURES: list[str] = []


def check(name: str, condition: bool, detail=""):
    global PASS
    if not condition:
        FAILURES.append(f"{name}: {detail}")
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def must(resp, expected=200, label=""):
    if resp.status_code != expected:
        raise AssertionError(f"{label}: expected {expected}, got {resp.status_code}: {resp.text[:1000]}")
    return resp.json() if resp.content else None


def wait_health(base: str):
    import requests
    for _ in range(50):
        try:
            if requests.get(base + "/healthz", timeout=0.5).status_code == 200:
                return
        except Exception:
            pass
        import time; time.sleep(0.1)
    raise RuntimeError("demo server not ready")


def main():
    init_db()
    import socket, time, requests
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    config = uvicorn.Config(demo_app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    wait_health(base)

    with TestClient(app) as c:
        login = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}), 200, "login")
        token = login.get("token") or login.get("access_token")
        h = {"Authorization": f"Bearer {token}"}
        # 关闭启动调度器干扰。
        p1 = must(c.post("/api/projects", headers=h, json={"name": "P0 项目 A", "key": "P0A", "description": "verify"}), 201, "project A")
        p2 = must(c.post("/api/projects", headers=h, json={"name": "P0 项目 B", "key": "P0B", "description": "verify"}), 201, "project B")
        pid, pid2 = p1["id"], p2["id"]
        env = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "local-demo", "base_url": base,
            "headers": {"X-Env": "p0"}, "variables": {"env_var": "from-env"}, "is_default": True}), 201, "env")
        env2 = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid2, "name": "other", "base_url": "http://127.0.0.1:1"}), 201, "env2")

        print("== P0-04 OpenAPI 输入 ==")
        spec_text = (ROOT / "examples/openapi_demo.yaml").read_text()
        spec = must(c.post("/api/api-specs", headers=h, json={
            "project_id": pid, "source_type": "upload", "content": spec_text,
            "name": "demo-spec", "import_endpoints": True}), 200, "upload spec")
        check("YAML 规格解析并保存 hash", spec["endpoint_count"] >= 5 and len(spec["content_hash"]) == 64, str(spec)[:300])
        eps = must(c.get(f"/api/api-endpoints?project_id={pid}", headers=h), 200, "endpoints")
        check("规格导入接口库", len(eps) >= 5, len(eps))
        selected = ["POST /api/v1/login", "POST /api/v1/products"]
        spec_sel = must(c.post("/api/api-specs", headers=h, json={
            "project_id": pid, "source_type": "upload", "content": spec_text,
            "endpoint_keys": selected, "import_endpoints": False}), 200, "selected spec")
        check("接口范围过滤", {e["endpoint_id"] for e in spec_sel["endpoints"]} == set(selected), spec_sel["endpoints"])
        bad = c.post("/api/api-specs", headers=h, json={"project_id": pid, "source_type": "upload", "content": "paths: {}"})
        check("空 paths 拒绝", bad.status_code == 400 and "paths" in bad.json()["detail"], bad.text)
        ssrf = c.post("/api/api-specs", headers=h, json={"project_id": pid, "source_type": "url",
                                                          "source_ref": "http://127.0.0.1:1/admin"})
        check("URL 拉取阻断本机地址", ssrf.status_code == 400 and "内网" in ssrf.json()["detail"], ssrf.text)
        cross = c.post("/api/api-generation-batches", headers=h, json={"project_id": pid2, "spec_id": spec["id"], "requirement": "x"})
        check("跨项目 spec 不可引用", cross.status_code == 404, cross.text)

        print("== P0-05 鉴权配置 ==")
        auth = must(c.post("/api/api-auth-credentials", headers=h, json={
            "project_id": pid, "name": "bearer", "auth_type": "bearer", "secret": "super-secret-token"}), 201, "auth")
        check("鉴权列表只返回掩码", auth["secret_mask"] == "********" and "super-secret" not in json.dumps(auth), auth)
        with SessionLocal() as db:
            row = db.get(m.ApiAuthCredential, auth["id"])
            check("鉴权密文不明文落库", "super-secret-token" not in row.config_encrypted and row.config_encrypted.startswith("fernet::"), row.config_encrypted[:20])
        auths = must(c.get(f"/api/api-auth-credentials?project_id={pid}", headers=h), 200)
        check("鉴权可列表", len(auths) == 1 and auths[0]["configured"])

        print("== P0-08/09 AI 生成、转换与幂等入库 ==")
        batch = must(c.post("/api/api-generation-batches", headers=h, json={
            "project_id": pid, "spec_id": spec["id"], "environment_id": env["id"], "auth_id": auth["id"],
            "requirement": "覆盖登录和商品创建的正常、异常、边界场景",
            "endpoint_keys": selected, "confirm_write_scope": True}), 201, "generate")
        check("生成批次包含候选", len(batch["items"]) >= 3, len(batch["items"]))
        drafts = [i for i in batch["items"] if i["status"] == "draft"]
        check("候选已转换为 api_flow steps", all(i["asset"]["steps"][0]["type"] == "request" and
              i["asset"]["steps"][0]["assertions"][0]["target"] == "status_code" for i in drafts), str(batch["items"])[:800])
        check("来源含 spec/model/confidence", all(i["asset"]["source"]["spec_hash"] == spec["content_hash"] and
              "confidence" in i["asset"]["source"] and i["asset"]["source"]["model"] for i in drafts))
        indexes = [i["index"] for i in drafts]
        imported = must(c.post(f"/api/api-generation-batches/{batch['id']}/import", headers=h,
                               json={"indexes": indexes}), 200, "import")
        check("批量入库为草稿", len(imported["imported"]) == len(indexes), imported)
        case_ids = imported["imported"]
        cases = must(c.get(f"/api/api-cases?project_id={pid}", headers=h), 200)
        check("入库默认 draft", all(x["status"] == "draft" and x["review"]["decision"] == "pending" for x in cases))
        again = must(c.post(f"/api/api-generation-batches/{batch['id']}/import", headers=h,
                            json={"indexes": indexes}), 200, "idempotent import")
        check("重复导入不新建用例", len(again["existing"]) == len(indexes) and not again["imported"], again)

        print("== P0-10 编辑、试跑、评审启用 ==")
        login_case = None
        create_case = None
        for cid in case_ids:
            detail = must(c.get(f"/api/api-cases/{cid}", headers=h), 200) if False else next(x for x in cases if x["id"] == cid)
            path = detail["steps"][0]["path"]
            if "login" in path and detail["steps"][0]["method"] == "POST" and detail["steps"][0]["assertions"][0]["expected"] == 200:
                login_case = detail
            if path.endswith("/products") and detail["steps"][0]["method"] == "POST" and detail["steps"][0]["assertions"][0]["expected"] == 201:
                create_case = detail
        check("找到登录和创建商品正常用例", login_case is not None and create_case is not None,
              [(x["id"], x["steps"][0]["name"], x["steps"][0]["assertions"][0]) for x in cases])
        # 未评审不能启用。
        deny = c.put(f"/api/api-cases/{login_case['id']}", headers=h,
                     json={"status": "enabled", "version": login_case["version"]})
        check("未评审启用被拒绝", deny.status_code == 409, deny.text)
        # 草稿可试跑；登录请求体使用明确的 demo 凭证，不依赖模型猜测。
        login_case["steps"][0]["body"] = {"username": "admin", "password": "123456"}
        login_case["steps"][0]["extractors"] = [{"name": "token", "from": "body", "path": "$.token"}]
        edited = must(c.put(f"/api/api-cases/{login_case['id']}", headers=h, json={
            "steps": login_case["steps"], "version": login_case["version"]}), 200, "edit login")
        run = must(c.post(f"/api/api-cases/{login_case['id']}/run", headers=h, json={}), 200, "run login")
        check("登录真实 HTTP 试跑通过", run["status"] == "passed" and run["passed"] == 1, str(run)[:1000])
        check("试跑提取 token 且响应/变量不明文回显", run.get("extractions", {}).get("token", {}).get("extracted") and
              run["variables"].get("token") == "********" and "Bearer " not in json.dumps(run.get("steps")),
              {"extractions": run.get("extractions"), "variables": run.get("variables")})
        check("试跑写 AssetRun 证据", run["run_id"] > 0 and run["gate"]["passed"] is True)
        still_draft = must(c.get(f"/api/api-cases?project_id={pid}&status=draft", headers=h), 200)
        check("试跑不自动启用", any(x["id"] == login_case["id"] for x in still_draft))
        enabled = must(c.put(f"/api/api-cases/{login_case['id']}", headers=h, json={
            "status": "enabled", "version": edited["version"], "review": {"reviewed_by": "qa-e2e", "note": "verified"}}), 200, "enable login")
        check("人工评审后启用", enabled["status"] == "enabled" and enabled["review"]["reviewed_by"] == "admin")
        stale = c.put(f"/api/api-cases/{login_case['id']}", headers=h,
                      json={"name": "stale", "version": edited["version"]})
        check("乐观版本冲突", stale.status_code == 409, stale.text)

        # 创建商品正常用例同样修正 demo 数据并启用。
        create_case["steps"][0]["body"] = {"name": "p0-e2e", "price": 12.5}
        create_case["steps"][0]["extractors"] = [{"name": "product_id", "from": "body", "path": "$.id"}]
        edited_create = must(c.put(f"/api/api-cases/{create_case['id']}", headers=h, json={
            "steps": create_case["steps"], "version": create_case["version"]}), 200)
        run_create = must(c.post(f"/api/api-cases/{create_case['id']}/run", headers=h), 200)
        check("创建商品真实 HTTP 试跑通过并提取 ID", run_create["status"] == "passed" and
              run_create.get("extractions", {}).get("product_id", {}).get("extracted"), str(run_create)[:800])
        must(c.put(f"/api/api-cases/{create_case['id']}", headers=h, json={
            "status": "enabled", "version": edited_create["version"], "review": {"reviewed_by": "qa-e2e"}}), 200)

        print("== P0-11/12 套件、顺序变量和失败策略 ==")
        # 手工构造 GET 详情，依赖前序 product_id；加入套件验证跨用例变量。
        get_steps = [{"type": "request", "name": "get-created", "method": "GET",
                      "path": "/api/v1/products/{{product_id}}", "params": {}, "body": None,
                      "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200},
                                     {"target": "body_json", "path": "$.name", "comparator": "equals", "expected": "p0-e2e"}],
                      "extractors": []}]
        get_case = must(c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "P0 GET 依赖商品 ID", "environment_id": env["id"],
            "steps": get_steps, "status": "enabled", "review": {"reviewed_by": "qa-e2e"}}), 201, "get case")
        suite = must(c.post("/api/api-suites", headers=h, json={
            "project_id": pid, "name": "P0 业务链路", "environment_id": env["id"],
            "fail_strategy": "abort", "variables": {},
            "cases": [{"case_id": login_case["id"], "sort_order": 0, "critical": True},
                      {"case_id": create_case["id"], "sort_order": 1},
                      {"case_id": get_case["id"], "sort_order": 2}]}), 201, "suite")
        check("套件按顺序保存 3 个用例", len(suite["cases"]) == 3 and suite["case_count"] == 3)
        run_suite = must(c.post(f"/api/api-suites/{suite['id']}/run", headers=h, json={}), 200, "run suite")
        check("套件真实业务链路通过", run_suite["gate"]["passed"] and run_suite["passed"] == 3, str(run_suite)[:1200])
        check("套件跨用例 product_id 传递", run_suite["cases"][2]["status"] == "passed", run_suite["cases"][2])
        with SessionLocal() as db:
            ar = db.get(m.AssetRun, run_suite["run_id"])
            check("AssetRun 保存套件统计/门禁/上下文", ar.target_type == "api_suite" and ar.total == 3 and ar.gate["passed"] and ar.context["case_ids"], ar.id)

        # 断言失败：默认 continue，后续仍执行，门禁失败。
        bad_steps = [{"type": "request", "name": "wrong-status", "method": "GET", "path": "/healthz",
                      "assertions": [{"target": "status_code", "comparator": "equals", "expected": 201}]}]
        bad_case = must(c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "故意断言失败", "environment_id": env["id"], "steps": bad_steps,
            "status": "enabled", "review": {"reviewed_by": "qa-e2e"}}), 201)
        fail_suite = must(c.post("/api/api-suites", headers=h, json={
            "project_id": pid, "name": "P0 断言失败", "environment_id": env["id"], "fail_strategy": "continue",
            "cases": [{"case_id": bad_case["id"]}, {"case_id": login_case["id"]}]}), 201)
        fail_run = must(c.post(f"/api/api-suites/{fail_suite['id']}/run", headers=h, json={}), 200)
        check("断言失败阻断且 continue 执行后续", not fail_run["gate"]["passed"] and fail_run["failed"] == 1 and fail_run["passed"] == 1 and fail_run["gate"]["exit_code"] == 1, fail_run["gate"])

        # 连接 error 不可被 min_pass_rate=0/max_failed=999 放行。
        bad_env = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "unreachable", "base_url": "http://127.0.0.1:1"}), 201)
        err_case = must(c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "不可达服务", "environment_id": bad_env["id"],
            "steps": [{"type": "request", "method": "GET", "path": "/x", "timeout": 1}],
            "status": "enabled", "review": {"reviewed_by": "qa-e2e"}}), 201)
        err_suite = must(c.post("/api/api-suites", headers=h, json={
            "project_id": pid, "name": "P0 error 阻断", "environment_id": bad_env["id"],
            "cases": [{"case_id": err_case["id"]}]}), 201)
        err_run = must(c.post(f"/api/api-suites/{err_suite['id']}/run", headers=h,
                              json={"min_pass_rate": 0, "max_failed": 999}), 200)
        check("error 不被阈值放行", err_run["error"] == 1 and not err_run["gate"]["passed"] and err_run["gate"]["exit_code"] == 2, err_run["gate"])

        # 未启用/空套件阻断。
        draft_case_id = next(cid for cid in case_ids if cid not in (login_case["id"], create_case["id"]))
        draft_suite_resp = must(c.post("/api/api-suites", headers=h, json={
            "project_id": pid, "name": "draft-only", "cases": [{"case_id": draft_case_id}]}), 201)
        draft_run = c.post(f"/api/api-suites/{draft_suite_resp['id']}/run", headers=h)
        draft_detail = draft_run.json().get("detail") or {}
        check("草稿可编排但不能运行，且落 blocked run", draft_run.status_code == 409 and
              "未启用" in draft_detail.get("message", "") and draft_detail.get("run_id") and
              draft_detail.get("gate", {}).get("exit_code") == 2, draft_run.text)
        empty = must(c.post("/api/api-suites", headers=h, json={"project_id": pid, "name": "empty", "cases": []}), 201)
        empty_run = c.post(f"/api/api-suites/{empty['id']}/run", headers=h)
        empty_detail = empty_run.json().get("detail") or {}
        check("空套件运行被拒绝并落 exit=4 run", empty_run.status_code == 409 and
              "没有用例" in empty_detail.get("message", "") and empty_detail.get("run_id") and
              empty_detail.get("gate", {}).get("exit_code") == 4, empty_run.text)

        # 跨项目对象不能用于套件。
        cross_case = c.post("/api/api-suites", headers=h, json={
            "project_id": pid2, "name": "cross", "environment_id": env2["id"], "cases": [{"case_id": login_case["id"]}]})
        check("套件不能引用跨项目用例", cross_case.status_code == 404, cross_case.text)

        print("== 迁移与版本字段 ==")
        from sqlalchemy import inspect
        cols = {x["name"] for x in inspect(engine).get_columns("api_cases")}
        run_cols = {x["name"] for x in inspect(engine).get_columns("asset_runs")}
        check("新字段已迁移/建表", {"source", "review", "version", "content_hash"} <= cols and {"error", "timeout", "gate"} <= run_cols)

        print(f"\nP0 API ASSETS VERIFY: {PASS} passed, 0 failed")
        print("DATABASE:", os.environ["DATABASE_URL"])
        print("DEMO BASE:", base)
        return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        import traceback; traceback.print_exc()
        print(f"\nFAILED after {PASS} checks: {exc}")
        raise SystemExit(1)
