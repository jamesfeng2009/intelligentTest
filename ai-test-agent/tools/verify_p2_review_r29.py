#!/usr/bin/env python3
"""R29：AI 批次对象归属、重复步骤身份、Cookie/Session、畸形容器、UI setup 引用。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r29_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import init_db, SessionLocal  # noqa: E402
from web import models as m  # noqa: E402

CHECKS = 0


def check(name, ok, detail=""):
    global CHECKS
    if not ok:
        raise AssertionError(f"{name}: {detail}")
    CHECKS += 1
    print(f"  ok - {name}", flush=True)


def login(c, username="admin"):
    r = c.post("/api/auth/login", json={"username": username, "password": "123456"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def main():
    init_db()
    with TestClient(app, raise_server_exceptions=False) as c:
        admin = login(c); qa = login(c, "qa")
        with SessionLocal() as db:
            a = m.Project(name="R29-A"); b = m.Project(name="R29-B")
            db.add_all([a, b]); db.flush()
            db.add(m.ProjectMember(project_id=a.id, username="qa", member_role="editor"))
            victim = m.ApiCase(project_id=b.id, name="B-victim", description="original",
                               steps=[], version=1, review={})
            db.add(victim); db.commit()
            pid, vid = a.id, victim.id

        # 污染批次中的显式 case_id 不能跨项目更新。
        with SessionLocal() as db:
            batch = m.ApiGenerationBatch(project_id=pid, status="draft", items=[{
                "index": 0, "status": "imported", "case_id": vid,
                "asset": {"name": "HACKED", "description": "cross-write", "steps": [],
                          "variables": {}, "tags": []}}])
            db.add(batch); db.commit(); bid = batch.id
        r = c.post(f"/api/api-generation-batches/{bid}/import", headers=qa,
                   json={"indexes": [0], "strategy": "update", "confirm_diff": True,
                         "expected_version": 1})
        check("QA 不能借 A 批次更新 B 用例", r.status_code == 404, r.text)
        with SessionLocal() as db:
            row = db.get(m.ApiCase, vid)
            check("B 用例名称/描述/版本未变",
                  row.name == "B-victim" and row.description == "original" and row.version == 1,
                  {"name": row.name, "description": row.description, "version": row.version})

        # 重复 name/id 在无掩码时不应阻断普通编辑。
        for kind in ("name", "id"):
            steps = [
                {"id": "dup" if kind == "id" else "r1", "type": "request",
                 "name": "same" if kind == "name" else "one", "method": "GET", "path": "/a"},
                {"id": "dup" if kind == "id" else "r2", "type": "request",
                 "name": "same" if kind == "name" else "two", "method": "GET", "path": "/b"},
            ]
            r = c.post("/api/api-cases", headers=admin, json={
                "project_id": pid, "name": f"dup-{kind}", "steps": steps})
            cid = r.json()["id"]
            got = c.get(f"/api/api-cases/{cid}", headers=admin).json()
            r = c.put(f"/api/api-cases/{cid}", headers=admin,
                      json={"version": 1, "description": "ordinary", "steps": got["steps"]})
            check(f"重复步骤 {kind} 的原样编辑不被误阻断", r.status_code == 200, r.text[:800])

        ui_steps = [
            {"action": "goto", "name": "same", "target": {"locator_type": "url",
             "locator_value": "http://127.0.0.1:9/a"}, "params": {}},
            {"action": "goto", "name": "same", "target": {"locator_type": "url",
             "locator_value": "http://127.0.0.1:9/b"}, "params": {}},
        ]
        r = c.post("/api/ui-cases", headers=admin, json={
            "project_id": pid, "name": "dup-ui", "steps": ui_steps})
        uid = r.json()["id"]
        got = c.get(f"/api/ui-cases/{uid}", headers=admin).json()
        r = c.put(f"/api/ui-cases/{uid}", headers=admin,
                  json={"version": 1, "description": "ordinary", "steps": got["steps"]})
        check("UI 重复步骤 name 的普通编辑不阻断", r.status_code == 200, r.text[:800])

        headers = {"Cookie": "session=secret", "Set-Cookie": "sid=secret",
                   "X-Session-Id": "session-secret", "X-Api-Key": "key-secret"}
        r = c.post("/api/api-environments", headers=admin, json={
            "project_id": pid, "name": "cookie-env", "base_url": "http://127.0.0.1:9",
            "headers": headers, "variables": {"cookie": "c", "session": "s", "sessionid": "i"}})
        eid = r.json()["id"]
        got = c.get("/api/api-environments", headers=admin).json()
        env = next(x for x in got if x["id"] == eid)
        check("环境 Cookie/Set-Cookie/X-Session-Id 脱敏",
              all(env["headers"][k] == "********" for k in headers), env["headers"])
        check("变量池 cookie/session/sessionid 脱敏",
              all(env["variables"][k] == "********" for k in ("cookie", "session", "sessionid")),
              env["variables"])

        bad_requests = [
            ("/api/api-environments", {"project_id": pid, "name": "bad", "variables": [1]},
             "环境 variables 数组 400"),
            ("/api/api-environments", {"project_id": pid, "name": "bad", "headers": [1]},
             "环境 headers 数组 400"),
            ("/api/ui-cases", {"project_id": pid, "name": "bad", "variables": []},
             "UI variables 数组 400"),
            ("/api/ui-suites", {"project_id": pid, "name": "bad", "case_ids": {}},
             "UI case_ids 对象 400"),
            ("/api/api-suites", {"project_id": pid, "name": "bad", "environment_id": "abc"},
             "API suite environment_id 非法 400"),
            ("/api/api-variables", {"project_id": "abc", "key": "token", "value": "x"},
             "变量 project_id 非法 400"),
        ]
        for path, payload, label in bad_requests:
            r = c.post(path, headers=admin, json=payload)
            check(label, r.status_code == 400, f"{r.status_code} {r.text[:500]}")

        r = c.post("/api/api-variables", headers=admin, json={
            "project_id": pid, "key": "token", "value": "********"})
        check("新建 Secret 变量拒绝字面掩码", r.status_code == 400, r.text)
        r = c.post("/api/ui-suites", headers=admin, json={
            "project_id": pid, "name": "mask-suite", "case_ids": [],
            "variables": {"token": "********"}})
        check("UI 套件新建拒绝字面掩码", r.status_code == 400, r.text)

        r = c.post("/api/ui-cases", headers=admin, json={
            "project_id": pid, "name": "cross-setup", "steps": [],
            "api_setup_case_ids": [vid]})
        check("UI api_setup_case_ids 不能引用 B 项目 API 用例", r.status_code == 409, r.text)

    print(f"\nR29 REVIEW PASS: {CHECKS} checks")


if __name__ == "__main__":
    main()
