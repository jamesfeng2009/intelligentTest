"""P1-01 Service Token、CI 触发、幂等与项目隔离真实验证。

默认使用隔离 SQLite；AI_TEST_VERIFY_DATABASE_URL 指向临时 PG17 时复跑同一协议。
执行目标为真实本地 demo API，不使用 MockLLM 或假执行器。
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import socket
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="p1_ci_protocol_")
if os.environ.get("AI_TEST_VERIFY_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["AI_TEST_VERIFY_DATABASE_URL"]
else:
    os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/ci.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

import requests
import uvicorn
from fastapi.testclient import TestClient

from web.app import app
from web.db import init_db, SessionLocal
from web import models as m
from examples.demo_api import app as demo_app

PASS = 0


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def must(r, code=200, label=""):
    if r.status_code != code:
        raise AssertionError(f"{label}: {r.status_code} {r.text[:1500]}")
    return r.json() if r.content else None


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def wait_run(c, run_id, headers, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = must(c.get(f"/api/ci/runs/{run_id}", headers=headers), 200)
        if data["status"] in ("passed", "failed", "error", "timeout", "blocked", "cancelled"):
            return data
        time.sleep(0.1)
    raise AssertionError(f"CI run {run_id} 未在 {timeout}s 内结束: {data}")


def main():
    init_db()
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(demo_app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(80):
        try:
            if requests.get(base + "/healthz", timeout=0.3).ok:
                break
        except Exception:
            time.sleep(0.1)

    with TestClient(app) as c:
        admin = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}))["token"]
        ah = {"Authorization": "Bearer " + admin}
        pid = must(c.post("/api/projects", headers=ah, json={"name": "p1-ci"}), 201)["id"]
        other = must(c.post("/api/projects", headers=ah, json={"name": "p1-other"}), 201)["id"]
        env = must(c.post("/api/api-environments", headers=ah,
                          json={"project_id": pid, "name": "demo", "base_url": base}), 201)
        case = must(c.post("/api/api-cases", headers=ah, json={
            "project_id": pid, "name": "products", "environment_id": env["id"],
            "status": "enabled", "reviewed_by": "qa",
            "steps": [{"type": "request", "name": "list", "method": "GET",
                       "path": "/api/v1/products",
                       "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200}]}]}), 201)
        suite = must(c.post("/api/api-suites", headers=ah, json={
            "project_id": pid, "name": "smoke", "environment_id": env["id"],
            "cases": [{"case_id": case["id"], "sort_order": 0}]}), 201)

        print("== Service Token 创建、存储与管理权限 ==")
        created = must(c.post("/api/ci/service-tokens", headers=ah, json={
            "project_id": pid, "name": "ci", "scopes": ["ci:trigger", "ci:read"]}), 201)
        raw_token = created["token"]
        ch = {"Authorization": "Bearer " + raw_token}
        check("token 只在创建响应返回一次且有前缀", raw_token.startswith("cit_") and
              created["token_prefix"] == raw_token[:12] and "token_hash" not in created)
        init_db()  # 重复初始化不得删除或使已有 Service Token 失效
        listed = must(c.get(f"/api/ci/service-tokens?project_id={pid}", headers=ah), 200)
        check("token 列表不含明文", all("token" not in x and x["token_prefix"] != raw_token
                                         for x in listed["items"]), listed)
        db = SessionLocal()
        try:
            row = db.query(m.ServiceToken).filter_by(id=created["id"]).one()
            check("数据库仅保存 SHA256 而非明文", row.token_hash != raw_token and
                  len(row.token_hash) == 64 and raw_token not in json.dumps({
                      "hash": row.token_hash, "prefix": row.token_prefix}))
        finally:
            db.close()
        member = must(c.post(f"/api/projects/{pid}/members", headers=ah,
                             json={"username": "qa", "member_role": "editor"}), 201) if False else None
        # qa 为内置用户；若已存在成员关系则忽略 409。
        member_r = c.post(f"/api/projects/{pid}/members", headers=ah,
                          json={"username": "qa", "member_role": "editor"})
        check("owner 可添加项目成员", member_r.status_code in (200, 201, 409), member_r.text)
        qa_login = must(c.post("/api/auth/login", json={"username": "qa", "password": "123456"}))
        qh = {"Authorization": "Bearer " + qa_login["token"]}
        denied = c.post("/api/ci/service-tokens", headers=qh,
                        json={"project_id": pid, "name": "editor-token"})
        check("editor 不能签发长期 CI token", denied.status_code in (403, 404), denied.text)

        print("== 鉴权矩阵：用户 token、scope、过期、吊销和跨项目 ==")
        body = {"project_id": pid, "suite_ids": [suite["id"]], "environment_id": env["id"]}
        user_denied = c.post("/api/ci/trigger", headers=ah, json=body)
        check("用户登录 token 不能调用 CI trigger", user_denied.status_code == 401 and
              user_denied.json()["detail"]["code"] == "ci_service_token_required", user_denied.text)
        noauth = c.post("/api/ci/trigger", json=body)
        check("无凭证 trigger=401", noauth.status_code == 401)
        read_only = must(c.post("/api/ci/service-tokens", headers=ah, json={
            "project_id": pid, "name": "read", "scopes": ["ci:read"]}), 201)
        rh = {"Authorization": "Bearer " + read_only["token"]}
        scope_denied = c.post("/api/ci/trigger", headers=rh, json=body)
        check("ci:read 不能 trigger", scope_denied.status_code == 403 and
              scope_denied.json()["detail"]["code"] == "ci_scope_denied", scope_denied.text)
        expired = must(c.post("/api/ci/service-tokens", headers=ah, json={
            "project_id": pid, "name": "expired", "expires_at": (datetime.now() + timedelta(seconds=1)).isoformat()}), 201)
        db = SessionLocal()
        row = db.get(m.ServiceToken, expired["id"]); row.expires_at = datetime.now() - timedelta(seconds=1); db.commit(); db.close()
        eh = {"Authorization": "Bearer " + expired["token"]}
        expired_r = c.post("/api/ci/trigger", headers=eh, json=body)
        check("过期 token 明确拒绝", expired_r.status_code == 401 and
              expired_r.json()["detail"]["code"] == "ci_token_expired", expired_r.text)
        revoked = must(c.post("/api/ci/service-tokens", headers=ah, json={
            "project_id": pid, "name": "revoke"}), 201)
        must(c.post(f"/api/ci/service-tokens/{revoked['id']}/revoke", headers=ah, json={}), 200)
        revoked_r = c.post("/api/ci/trigger", headers={"Authorization": "Bearer " + revoked["token"]}, json=body)
        check("吊销 token 明确拒绝", revoked_r.status_code == 401 and
              revoked_r.json()["detail"]["code"] == "ci_token_revoked", revoked_r.text)
        cross = c.post("/api/ci/trigger", headers=ch, json={**body, "project_id": other})
        check("token 不能跨项目触发", cross.status_code == 404, cross.text)
        bad_target = c.post("/api/ci/trigger", headers=ch,
                            json={"project_id": pid, "case_ids": [999999]})
        check("不存在目标 404 且协议码明确", bad_target.status_code == 404 and
              bad_target.json()["detail"]["code"] == "target_not_found", bad_target.text)
        empty = c.post("/api/ci/trigger", headers=ch, json={"project_id": pid})
        check("空目标 400 empty_targets", empty.status_code == 400 and
              empty.json()["detail"]["code"] == "empty_targets", empty.text)

        print("== 真实 demo API 触发、查询与审计 ==")
        payload = {**body, "idempotency_key": "p1-first", "commit": "abc123",
                   "branch": "main", "repo": "demo/repo", "trigger_source": "local-ci"}
        accepted = must(c.post("/api/ci/trigger", headers=ch, json=payload), 202)
        run = wait_run(c, accepted["ci_run_id"], ch)
        check("真实 CI 批次通过且返回 query/junit URL", run["status"] == "passed" and
              run["gate"]["passed"] is True and run["exit_code"] == 0 and
              run["passed"] == 1 and run["total"] == 1 and
              run["gate"]["counts"]["total"] == 1 and run["gate"]["passed"] is True and
              isinstance(run["gate"]["passed"], bool) and isinstance(run["gate"]["counts"]["passed"], int) and
              run["status_url"] == f"/api/ci/runs/{run['ci_run_id']}" and
              run["junit_url"].endswith("/junit"), run)
        check("CI item 关联真实 AssetRun 和版本", len(run["targets"]) == 1 and
              run["targets"][0]["run_id"] and run["targets"][0]["asset_version"] == case["version"], run)
        asset_run_id = run["targets"][0]["run_id"]
        db = SessionLocal()
        try:
            asset = db.get(m.AssetRun, asset_run_id)
            child = db.query(m.AssetRun).filter_by(target_type="api_case").order_by(m.AssetRun.id.desc()).first()
            check("真实 AssetRun 记录 ci_run_id 且统计通过", asset is not None and
                  (asset.context or {}).get("ci_run_id") == run["ci_run_id"] and
                  asset.status == "passed" and asset.passed >= 1 and
                  child is not None and (child.context or {}).get("ci_run_id") == run["ci_run_id"],
                  f"asset={asset.id if asset else None} child={child.id if child else None} "
                  f"ctx={asset.context if asset else None}")
            audit = db.query(m.CiAuditLog).filter_by(project_id=pid).all()
            audit_text = json.dumps([{"action": x.action, "detail": x.detail} for x in audit])
            check("审计记录 trigger/finish 且无 token 明文",
                  any(x.action == "ci.trigger" for x in audit) and
                  any(x.action == "ci.finish" and x.result == "passed" for x in audit) and
                  raw_token not in audit_text)
        finally:
            db.close()
        cross_read = c.get(f"/api/ci/runs/{run['ci_run_id']}", headers=rh)
        check("同项目 read token 可查询", cross_read.status_code == 200)
        other_token = must(c.post("/api/ci/service-tokens", headers=ah, json={
            "project_id": other, "name": "other"}), 201)
        oh = {"Authorization": "Bearer " + other_token["token"]}
        denied_read = c.get(f"/api/ci/runs/{run['ci_run_id']}", headers=oh)
        check("跨项目查询 404", denied_read.status_code == 404)

        print("== 顺序/并发幂等与请求指纹 ==")
        replay = must(c.post("/api/ci/trigger", headers=ch, json=payload), 202)
        check("同键同指纹返回原批次且 replayed", replay["ci_run_id"] == accepted["ci_run_id"] and
              replay["replayed"] is True and replay["created"] is False)
        conflict = c.post("/api/ci/trigger", headers=ch, json={**payload, "commit": "different"})
        check("同键不同 commit=409 idempotency_conflict", conflict.status_code == 409 and
              conflict.json()["detail"]["code"] == "idempotency_conflict", conflict.text)
        payload_concurrent = {**body, "idempotency_key": "p1-concurrent", "commit": "same"}
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            responses = list(pool.map(lambda _: c.post("/api/ci/trigger", headers=ch,
                                                       json=payload_concurrent), range(6)))
        codes = [r.status_code for r in responses]
        ids = {r.json().get("ci_run_id") for r in responses if r.status_code == 202}
        check("并发同键只返回一个批次，无 500", all(x == 202 for x in codes) and len(ids) == 1,
              f"codes={codes} bodies={[r.text[:200] for r in responses]}")
        concurrent_run_id = ids.pop()
        wait_run(c, concurrent_run_id, ch)
        db = SessionLocal()
        try:
            count = db.query(m.CiRunItem).filter_by(ci_run_id=concurrent_run_id).count()
            runs = db.query(m.AssetRun).filter(m.AssetRun.context["ci_run_id"].as_string() == str(concurrent_run_id)).count() \
                if db.bind.dialect.name != "sqlite" else 0
            check("并发批次只有一个目标 item", count == 1, f"items={count}")
            keys = db.query(m.CiIdempotencyKey).filter_by(project_id=pid,
                                                          idempotency_key="p1-concurrent").count()
            check("幂等键唯一记录", keys == 1)
            all_runs = db.query(m.AssetRun).filter_by(project_id=pid, target_type="api_suite").all()
            matching = [x for x in all_runs if (x.context or {}).get("ci_run_id") == concurrent_run_id]
            check("并发重复没有创建第二个真实套件运行", len(matching) == 1,
                  f"matching={[x.id for x in matching]}")
        finally:
            db.close()
        different = must(c.post("/api/ci/trigger", headers=ch,
                                json={**payload, "idempotency_key": "p1-different"}), 202)
        check("不同幂等键创建不同批次", different["ci_run_id"] != accepted["ci_run_id"])
        wait_run(c, different["ci_run_id"], ch)

        print("== 写范围与非法配置 ==")
        write_case = must(c.post("/api/api-cases", headers=ah, json={
            "project_id": pid, "name": "write", "environment_id": env["id"], "status": "enabled",
            "reviewed_by": "qa", "steps": [{"type": "request", "name": "create", "method": "POST",
                                            "path": "/api/v1/products", "body": {"name": "x"},
                                            "assertions": []}]}), 201)
        write_denied = c.post("/api/ci/trigger", headers=ch,
                              json={"project_id": pid, "case_ids": [write_case["id"]]})
        check("写接口未确认返回 409 且不创建批次", write_denied.status_code == 409 and
              write_denied.json()["detail"]["code"] == "write_scope_confirmation_required", write_denied.text)
        bad_url = c.post("/api/ci/trigger", headers=ch,
                         json={**body, "base_url": "file:///etc/passwd"})
        check("非法 base_url 拒绝", bad_url.status_code == 400 and
              bad_url.json()["detail"]["code"] == "invalid_base_url")

        print("== 项目删除清理 ==")
        deleted = c.delete(f"/api/projects/{other}", headers=ah)
        check("空项目可删除", deleted.status_code in (200, 204), deleted.text)
        db = SessionLocal()
        try:
            check("删除项目清理 ServiceToken/CI 记录",
                  db.query(m.ServiceToken).filter_by(project_id=other).count() == 0 and
                  db.query(m.CiRun).filter_by(project_id=other).count() == 0)
        finally:
            db.close()
        delete_pid = c.delete(f"/api/projects/{pid}", headers=ah)
        check("含真实 CI/AssetRun 的项目可删除", delete_pid.status_code in (200, 204), delete_pid.text)
        db = SessionLocal()
        try:
            check("真实项目删除后 CI 批次/明细/幂等/Token 全部清理",
                  all(db.query(model).filter_by(project_id=pid).count() == 0 for model in
                      (m.CiRun, m.CiRunItem, m.CiIdempotencyKey, m.CiAuditLog, m.ServiceToken)))
        finally:
            db.close()

    print(f"\nP1 CI PROTOCOL VERIFY: {PASS} passed, 0 failed")
    print(f"DB: {os.environ['DATABASE_URL']}")


if __name__ == "__main__":
    main()
