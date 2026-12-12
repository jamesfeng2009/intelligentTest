"""P0 API 资产边界验收：权限、版本、鉴权、abort、超时、变量优先级。

真实 FastAPI TestClient + 本地 HTTP demo；临时 SQLite。不验证真实 LLM 生成质量。
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="p0_api_edges_")
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/edges.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ.pop("AI_TEST_LLM_API_KEY", None)
sys.path.insert(0, str(ROOT))

import requests
import uvicorn
from fastapi.testclient import TestClient

from web.app import app
from web.db import init_db
from examples.demo_api import app as demo_app

PASS = 0
FAILURES: list[str] = []


def check(name: str, condition: bool, detail=""):
    global PASS
    if not condition:
        FAILURES.append(name)
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def must(resp, expected=200, label=""):
    if resp.status_code != expected:
        raise AssertionError(f"{label}: {resp.status_code} {resp.text[:1200]}")
    return resp.json() if resp.content else None


def wait_health(base):
    for _ in range(60):
        try:
            if requests.get(base + "/healthz", timeout=0.3).ok:
                return
        except Exception:
            pass
        time.sleep(0.1)
    raise RuntimeError("demo not ready")


def case_body(name, method, path, expected=200, **kw):
    return {"name": name, "project_id": kw.pop("pid"), "environment_id": kw.pop("env_id", 0),
            "status": "draft", "variables": kw.pop("variables", {}),
            "steps": [{"type": "request", "name": name, "method": method, "path": path,
                       "assertions": [{"target": "status_code", "comparator": "equals",
                                       "expected": expected}], **kw}]}


def enable(c, h, cid, version, reviewer="qa"):
    return must(c.put(f"/api/api-cases/{cid}", headers=h, json={
        "version": version, "status": "enabled", "reviewed_by": reviewer,
        "review_note": "verified by edge script"}), 200, "enable")


def main():
    init_db()
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    server = uvicorn.Server(uvicorn.Config(demo_app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    wait_health(base)

    with TestClient(app) as c:
        def login(username):
            d = must(c.post("/api/auth/login", json={"username": username, "password": "123456"}), 200)
            return {"Authorization": f"Bearer {d.get('token') or d.get('access_token')}"}

        admin, qa, viewer, dev = login("admin"), login("qa"), login("viewer"), login("developer")
        p1 = must(c.post("/api/projects", headers=admin, json={"name": "edges", "key": "EDGE"}), 201)
        pid = p1["id"]
        env = must(c.post("/api/api-environments", headers=admin, json={
            "project_id": pid, "name": "local", "base_url": base, "is_default": True,
            "variables": {"scope": "env", "token": "env-token"}}), 201)
        env_id = env["id"]

        print("== 项目成员与对象权限 ==")
        check("非成员 qa 看不到新项目", all(p["id"] != pid for p in must(c.get("/api/projects", headers=qa), 200)))
        check("非成员读项目 404", c.get(f"/api/projects/{pid}", headers=qa).status_code == 404)
        check("非成员读用例 404", c.get(f"/api/api-cases?project_id={pid}", headers=qa).status_code == 404)
        check("非成员读规格/批次/接口导出均拒绝",
              c.get(f"/api/api-specs?project_id={pid}", headers=qa).status_code in (403, 404) and
              c.get(f"/api/api-generation-batches?project_id={pid}", headers=qa).status_code in (403, 404) and
              c.get(f"/api/api-endpoints/export?project_id={pid}", headers=qa).status_code in (403, 404))
        must(c.post(f"/api/projects/{pid}/members", headers=admin,
                    json={"username": "qa", "member_role": "editor"}), 201)
        must(c.post(f"/api/projects/{pid}/members", headers=admin,
                    json={"username": "viewer", "member_role": "viewer"}), 201)
        check("成员 qa 可读项目", c.get(f"/api/projects/{pid}", headers=qa).status_code == 200)
        viewer_write = c.post("/api/api-environments", headers=viewer, json={
            "project_id": pid, "name": "x", "base_url": base})
        check("viewer 只读，创建环境被拒绝", viewer_write.status_code in (403, 404),
              f"{viewer_write.status_code}: {viewer_write.text[:400]}")

        print("== 版本历史与重新评审 ==")
        cc = must(c.post("/api/api-cases", headers=qa,
                         json=case_body("版本用例", "GET", "/api/v1/products", pid=pid, env_id=env_id)), 201)
        check("创建时直接 enabled 也必须评审", c.post("/api/api-cases", headers=qa, json={
            **case_body("绕过评审", "GET", "/healthz", pid=pid), "status": "enabled"}).status_code == 409)
        cc = enable(c, qa, cc["id"], cc["version"])
        changed = case_body("版本用例-改", "GET", "/api/v1/products", pid=pid, env_id=env_id)["steps"]
        denied = c.put(f"/api/api-cases/{cc['id']}", headers=qa, json={
            "version": cc["version"], "status": "enabled", "steps": changed})
        check("启用后改步骤不能沿用旧审批", denied.status_code == 409 and "评审" in denied.json()["detail"], denied.text)
        cc2 = must(c.put(f"/api/api-cases/{cc['id']}", headers=qa, json={
            "version": cc["version"], "status": "enabled", "steps": changed,
            "reviewed_by": "qa", "review_note": "changed assertion reviewed"}), 200)
        revs = must(c.get(f"/api/api-cases/{cc['id']}/revisions", headers=qa), 200)
        check("每次修改保存版本差异", len(revs) >= 2 and any(r["diff"] for r in revs), str(revs)[:400])
        rollback = must(c.post(f"/api/api-cases/{cc['id']}/rollback", headers=qa, json={
            "version": cc2["version"], "target_version": 1, "reviewed_by": "qa"}), 200)
        check("回滚追加新版本且不删历史", rollback["version"] > cc2["version"] and
              len(must(c.get(f"/api/api-cases/{cc['id']}/revisions", headers=qa), 200)) >= 3)

        print("== 登录换 token 与步骤鉴权 ==")
        auth = must(c.post("/api/api-auth-credentials", headers=qa, json={
            "project_id": pid, "name": "login", "auth_type": "login_token",
            "config": {"login_path": "/api/v1/login", "username": "admin", "password": "123456",
                       "username_field": "username", "password_field": "password", "token_field": "token"}}), 201)
        login_case = must(c.post("/api/api-cases", headers=qa, json=case_body(
            "登录并提取", "POST", "/api/v1/login", expected=200, pid=pid, env_id=env_id,
            json={"username": "admin", "password": "123456"},
            extractors=[{"name": "token", "from": "body", "path": "token"}])), 201)
        run_login = must(c.post(f"/api/api-cases/{login_case['id']}/run", headers=qa, json={}), 200)
        check("登录提取 token 成功", run_login["status"] == "passed" and
              any(x.get("name") == "token" for s in run_login["steps"] for x in s.get("extracted", [])),
              str(run_login)[:800])
        bad_auth = must(c.post("/api/api-auth-credentials", headers=qa, json={
            "project_id": pid, "name": "bad login", "auth_type": "login_token",
            "config": {"login_path": "/api/v1/login", "username": "admin", "password": "wrong",
                       "force_login": True}}), 201)
        blocked = c.post(f"/api/api-cases/{login_case['id']}/run", headers=qa,
                         json={"auth_id": bad_auth["id"]})
        check("登录换 token 失败不匿名放行", blocked.status_code == 409 and
              ("401" in blocked.json()["detail"] or "token" in blocked.json()["detail"]), blocked.text)

        print("== abort、运行变量优先级与子运行 ==")
        fail_case = must(c.post("/api/api-cases", headers=qa, json=case_body(
            "故意失败", "GET", "/api/v1/products", expected=500, pid=pid, env_id=env_id)), 201)
        after_case = must(c.post("/api/api-cases", headers=qa, json=case_body(
            "不应执行", "GET", "/api/v1/products", pid=pid, env_id=env_id)), 201)
        for x in (login_case, fail_case, after_case):
            enable(c, qa, x["id"], x["version"])
        suite = must(c.post("/api/api-suites", headers=qa, json={
            "project_id": pid, "name": "abort", "environment_id": env_id,
            "fail_strategy": "abort",
            "cases": [{"case_id": login_case["id"], "sort_order": 0},
                      {"case_id": fail_case["id"], "sort_order": 1},
                      {"case_id": after_case["id"], "sort_order": 2}]}), 201)
        result = must(c.post(f"/api/api-suites/{suite['id']}/run", headers=qa, json={
            "variables": {"token": "explicit-wins-for-first-request"}}), 200)
        by_name = {x["name"]: x for x in result["cases"]}
        check("abort 后续用例 blocked", by_name["不应执行"]["status"] == "blocked" and
              result["blocked"] >= 1, str(result)[:900])
        check("每条用例有独立 AssetRun ID", all(x.get("run_id") for x in result["cases"]))
        child = must(c.get(f"/api/asset-runs?target_type=api_case&target_id={after_case['id']}", headers=qa), 200)
        check("后续 blocked 子运行已持久化", any(r["id"] == by_name["不应执行"]["run_id"] and
              r["status"] == "blocked" for r in child), str(child)[:600])
        check("abort 未执行按阻断门禁 exit=2", result["failed"] >= 1 and
              result["gate"]["exit_code"] == 2 and result["gate"]["decision"] == "blocked",
              result["gate"])

        # 前序提取 token 必须覆盖初始/显式同名变量，后续请求才能带新 token。
        me = must(c.post("/api/api-cases", headers=qa, json={
            **case_body("使用前序 token", "GET", "/api/v1/products", pid=pid, env_id=env_id),
            "steps": [{"type": "request", "name": "authorized", "method": "GET",
                       "path": "/api/v1/products", "headers": {"Authorization": "Bearer ${token}"},
                       "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200}]}]}), 201)
        enable(c, qa, me["id"], me["version"])
        suite2 = must(c.post("/api/api-suites", headers=qa, json={
            "project_id": pid, "name": "variables", "environment_id": env_id,
            "fail_strategy": "abort",
            "cases": [{"case_id": login_case["id"], "sort_order": 0},
                      {"case_id": me["id"], "sort_order": 1}]}), 201)
        r2 = must(c.post(f"/api/api-suites/{suite2['id']}/run", headers=qa,
                         json={"variables": {"token": "stale"}}), 200)
        check("前序提取变量优先于初始同名值", r2["cases"][1]["status"] == "passed" and
              r2["gate"]["decision"] == "passed", str(r2)[:1000])

        print("== 套件总时限 ==")
        slow = must(c.post("/api/api-cases", headers=qa, json=case_body(
            "慢响应", "GET", "/api/v1/slow?seconds=2", expected=200, pid=pid, env_id=env_id)), 201)
        enable(c, qa, slow["id"], slow["version"])
        suite3 = must(c.post("/api/api-suites", headers=qa, json={
            "project_id": pid, "name": "timeout", "environment_id": env_id,
            "fail_strategy": "continue",
            "cases": [{"case_id": slow["id"], "sort_order": 0},
                      {"case_id": after_case["id"], "sort_order": 1}]}), 201)
        r3 = must(c.post(f"/api/api-suites/{suite3['id']}/run", headers=qa,
                         json={"timeout_seconds": 0.2}), 200)
        check("套件超时产生 timeout 且 gate exit=3", r3["timeout"] >= 1 and
              r3["gate"]["exit_code"] == 3, str(r3)[:1000])
        check("超时后每条结果仍有 run_id", all(x.get("run_id") for x in r3["cases"]))

    print(f"\nP0 API EDGES VERIFY: {PASS} passed, {len(FAILURES)} failed")
    if FAILURES:
        print("FAILURES:", FAILURES)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
