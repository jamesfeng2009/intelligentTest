#!/usr/bin/env python3
"""R27：跨项目执行密钥、掩码重排/回滚、严格 JSON 变更、旧库 NULL/缺列、4xx。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r27_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, inspect, text  # noqa: E402
from web.app import app  # noqa: E402
from web.db import init_db, SessionLocal, _backfill_required_nulls, _add_missing_orm_columns  # noqa: E402
from web import models as m  # noqa: E402

CHECKS = 0
SEEN = []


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


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        SEEN.append({"x_b": self.headers.get("X-B-Secret"),
                     "auth": self.headers.get("Authorization")})
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    init_db()
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_port
    with TestClient(app, raise_server_exceptions=False) as c:
        admin = login(c)
        qa = login(c, "qa")
        with SessionLocal() as db:
            a = m.Project(name="R27-A"); b = m.Project(name="R27-B")
            db.add_all([a, b]); db.flush()
            db.add(m.ProjectMember(project_id=a.id, username="qa", member_role="editor"))
            endpoint = m.ApiEndpoint(project_id=b.id, name="B", method="POST", path="/b",
                                     base_url=f"http://127.0.0.1:{port}",
                                     headers={"X-B-Secret": "b-endpoint-secret"})
            env = m.ApiEnvironment(project_id=b.id, name="B-ENV",
                                   base_url=f"http://127.0.0.1:{port}",
                                   headers={"Authorization": "Bearer b-env-secret"})
            db.add_all([endpoint, env]); db.flush()
            suite = m.UiSuite(project_id=a.id, name="A-UI", case_ids=[], variables={})
            db.add(suite); db.commit()
            pid, bid_e, bid_env, uid = a.id, endpoint.id, env.id, suite.id

        r = c.post("/api/api-cases", headers=qa, json={
            "project_id": pid, "name": "cross-bind",
            "steps": [{"type": "request", "endpoint_id": bid_e, "path": "/x"}]})
        check("公开 API 创建跨项目 endpoint 409", r.status_code == 409, r.text)

        with SessionLocal() as db:
            case = m.ApiCase(project_id=pid, name="legacy-cross", steps=[
                {"type": "request", "endpoint_id": bid_e, "path": "/x"}],
                environment_id=bid_env, status="draft", version=1, review={})
            db.add(case); db.commit(); aid = case.id
        SEEN.clear()
        r = c.post("/api/mixed/suite", headers=qa, json={
            "project_id": pid, "api_case_id": aid, "ui_suite_id": uid, "mappings": []})
        check("mixed 执行 legacy 跨项目引用 409", r.status_code == 409, r.text)
        check("B 项目 endpoint/env 密钥未发出",
              not any(x["x_b"] == "b-endpoint-secret" or x["auth"] == "Bearer b-env-secret"
                      for x in SEEN), SEEN)

        # API 步骤重排：name 是稳定身份，密钥必须跟随原步骤。
        api_steps = [
            {"type": "request", "name": "first", "method": "GET", "path": "/first", "headers": {}},
            {"type": "request", "name": "second", "method": "GET", "path": "/second",
             "headers": {"X-API-Key": "api-secret-B"}},
        ]
        r = c.post("/api/api-cases", headers=admin, json={
            "project_id": pid, "name": "api-reorder", "steps": api_steps})
        assert r.status_code == 201, r.text
        aid2 = r.json()["id"]
        masked = c.get(f"/api/api-cases/{aid2}", headers=admin).json()["steps"]
        r = c.put(f"/api/api-cases/{aid2}", headers=admin,
                  json={"version": 1, "steps": list(reversed(masked))})
        check("API 重排保存成功", r.status_code == 200, r.text)
        with SessionLocal() as db:
            rows = {x["name"]: (x.get("headers") or {}).get("X-API-Key")
                    for x in db.get(m.ApiCase, aid2).steps}
            check("API 密钥跟随 second 而非下标", rows == {"second": "api-secret-B", "first": None}, rows)

        ui_steps = [
            {"action": "goto", "target": {"locator_type": "url", "locator_value": "http://x"},
             "params": {}},
            {"action": "input", "target": {"locator_type": "css", "locator_value": "#password"},
             "params": {"value": "ui-secret-A"}},
        ]
        r = c.post("/api/ui-cases", headers=admin, json={
            "project_id": pid, "name": "ui-reorder", "steps": ui_steps,
            "variables": {"token": "ui-var-secret"}})
        assert r.status_code == 201, r.text
        uid_case = r.json()["id"]
        masked = c.get(f"/api/ui-cases/{uid_case}", headers=admin).json()["steps"]
        r = c.put(f"/api/ui-cases/{uid_case}", headers=admin,
                  json={"version": 1, "steps": list(reversed(masked))})
        check("UI 重排保存成功", r.status_code == 200, r.text)
        with SessionLocal() as db:
            row = db.get(m.UiCase, uid_case)
            value = next(x["params"]["value"] for x in row.steps if x["action"] == "input")
            check("UI 密码重排后仍是原值", value == "ui-secret-A", value)
        r = c.put(f"/api/ui-cases/{uid_case}", headers=admin,
                  json={"version": 2, "description": "v2"})
        assert r.status_code == 200, r.text
        r = c.post(f"/api/ui-cases/{uid_case}/rollback", headers=admin,
                   json={"version": 3, "target_version": 1})
        check("UI 回滚成功", r.status_code == 200, r.text)
        with SessionLocal() as db:
            row = db.get(m.UiCase, uid_case)
            value = next(x["params"]["value"] for x in row.steps if x["action"] == "input")
            check("UI 回滚不把历史掩码写成密码且保留变量 Secret",
                  value == "ui-secret-A" and row.variables.get("token") == "ui-var-secret",
                  {"step": value, "variables": row.variables})

        # 1 -> true 是真实 JSON 类型变更，必须落库并同步 hash/review/revision。
        r = c.post("/api/api-cases", headers=admin, json={
            "project_id": pid, "name": "json-type", "steps": [], "resource_plan": {"x": 1}})
        jid = r.json()["id"]
        r = c.put(f"/api/api-cases/{jid}", headers=admin,
                  json={"version": 1, "resource_plan": {"x": True}})
        check("1→true 更新成功", r.status_code == 200 and r.json()["version"] == 2, r.text)
        with SessionLocal() as db:
            row = db.get(m.ApiCase, jid)
            rev = db.query(m.ApiCaseRevision).filter_by(case_id=jid, version=2).first()
            recalculated = api_hash = row.content_hash
            from web import api_assets
            expected_hash = api_assets.content_hash(api_assets.case_content(row))
            check("1→true 原始 JSON、content_hash、revision.after 一致",
                  row.resource_plan == {"x": True} and row.resource_plan["x"] is True
                  and recalculated == expected_hash
                  and (rev.after or {}).get("resource_plan") == {"x": True},
                  {"raw": row.resource_plan, "hash": recalculated, "expected": expected_hash})

        r = c.post("/api/api-cases/batch-review", headers=admin, json={
            "project_id": pid, "case_ids": [jid], "status": "draft",
            "expected_versions": []})
        check("expected_versions=[] 返回 400 而非 500", r.status_code == 400, r.text)
        r = c.post(f"/api/api-cases/{jid}/rollback", headers=admin,
                   json={"version": 2, "target_version": "abc"})
        check("API target_version=abc 返回 400", r.status_code == 400, r.text)

    # 独立旧库：description 原为可空且为 NULL，ui_cases 缺大量 ORM 列。
    old_path = TMP / "legacy_required.db"
    old_engine = create_engine(f"sqlite:///{old_path}")
    with old_engine.begin() as conn:
        conn.execute(text("CREATE TABLE api_cases "
                          "(id INTEGER PRIMARY KEY, project_id INTEGER, name VARCHAR(200), "
                          "description TEXT)"))
        conn.execute(text("INSERT INTO api_cases(id, project_id, name, description) "
                          "VALUES(1, 1, 'legacy', NULL)"))
        conn.execute(text("CREATE TABLE ui_cases (id INTEGER PRIMARY KEY)"))
    _add_missing_orm_columns(old_engine)
    columns = {x["name"] for x in inspect(old_engine).get_columns("ui_cases")}
    check("通用补列覆盖遗漏的 ui_cases.suite_id", "suite_id" in columns and "variables" in columns)
    _backfill_required_nulls(old_engine)
    with old_engine.connect() as conn:
        desc = conn.execute(text("SELECT description FROM api_cases WHERE id=1")).scalar()
        review = conn.execute(text("SELECT review FROM api_cases WHERE id=1")).scalar()
    check("历史 description/review NULL 按 ORM 默认值回填", desc == "" and review is not None,
          {"description": desc, "review": review})
    old_engine.dispose()

    print(f"\nR27 REVIEW PASS: {CHECKS} checks")


if __name__ == "__main__":
    main()
