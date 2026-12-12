#!/usr/bin/env python3
"""R28：脱敏不过度/不新建掩码、嵌套变量、生命周期与导入回滚引用、畸形输入。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r28_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import init_db, SessionLocal  # noqa: E402
from web import models as m, api_assets  # noqa: E402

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
        h = login(c)
        with SessionLocal() as db:
            a = m.Project(name="R28-A"); b = m.Project(name="R28-B")
            db.add_all([a, b]); db.flush()
            be = m.ApiEndpoint(project_id=b.id, name="B", method="GET", path="/b",
                               base_url="http://127.0.0.1:9")
            benv = m.ApiEnvironment(project_id=b.id, name="B-ENV",
                                    base_url="http://127.0.0.1:9")
            ba = m.ApiAuthCredential(project_id=b.id, name="B-AUTH", auth_type="api_key",
                                     config_encrypted=api_assets.encrypt_str('{"token":"B-AUTH"}'))
            db.add_all([be, benv, ba]); db.commit()
            pid, bid_e, bid_env, bid_auth = a.id, be.id, benv.id, ba.id

        steps = [
            {"type": "request", "name": "login token", "method": "POST", "path": "/login",
             "body": {"password": "real-password"},
             "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200,
                             "source_refs": ["OpenAPI:POST /login"]}]},
            {"type": "request", "name": "query", "method": "GET", "path": "/query",
             "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200,
                             "source_refs": ["OpenAPI:GET /query"]}]},
        ]
        r = c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "mask-min", "steps": steps})
        check("含登录步骤与普通断言的用例创建", r.status_code == 201, r.text)
        cid = r.json()["id"]
        got = c.get(f"/api/api-cases/{cid}", headers=h).json()
        assertions = got["steps"][0]["assertions"][0]
        check("expected/source_refs 不再因步骤名 token 被过度脱敏",
              assertions["expected"] == 200 and assertions["source_refs"] == ["OpenAPI:POST /login"],
              assertions)
        r = c.put(f"/api/api-cases/{cid}", headers=h,
                  json={"version": 1, "steps": got["steps"]})
        check("GET 后原样 PUT 脱敏步骤可正常保存", r.status_code == 200, r.text[:1000])
        with SessionLocal() as db:
            row = db.get(m.ApiCase, cid)
            check("原样 PUT 保留真实密码且断言未变成掩码",
                  row.steps[0]["body"]["password"] == "real-password"
                  and row.steps[0]["assertions"][0]["expected"] == 200, row.steps)
        r = c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "masked-create", "steps": got["steps"]})
        check("新建用例拒绝未解析的 ********", r.status_code == 400, r.text)

        nested = {"credentials": {"token": "R28-NESTED-SECRET"},
                  "items": [{"password": "R28-NESTED-SECRET"}], "normal": "visible"}
        r = c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "nested-api", "steps": [], "variables": nested})
        nid = r.json()["id"]
        got = c.get(f"/api/api-cases/{nid}", headers=h).json()
        check("API 用例嵌套变量脱敏且普通值保留",
              "R28-NESTED-SECRET" not in str(got["variables"])
              and got["variables"]["normal"] == "visible", got["variables"])
        r = c.post("/api/ui-cases", headers=h, json={
            "project_id": pid, "name": "nested-ui", "steps": [], "variables": nested})
        uid = r.json()["id"]
        got = c.get(f"/api/ui-cases/{uid}", headers=h).json()
        check("UI 用例嵌套变量脱敏", "R28-NESTED-SECRET" not in str(got["variables"]), got["variables"])
        r = c.post("/api/ui-suites", headers=h, json={
            "project_id": pid, "name": "nested-ui-suite", "case_ids": [], "variables": nested})
        usid = r.json()["id"]
        got = c.get(f"/api/ui-suites/{usid}", headers=h).json()
        check("UI 套件嵌套变量脱敏", "R28-NESTED-SECRET" not in str(got["variables"]), got["variables"])
        r = c.post("/api/api-suites", headers=h, json={
            "project_id": pid, "name": "nested-api-suite", "variables": nested, "cases": []})
        asid = r.json()["id"]
        got = c.get(f"/api/api-suites/{asid}", headers=h).json()
        check("API 套件嵌套变量脱敏", "R28-NESTED-SECRET" not in str(got["variables"]), got["variables"])
        r = c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "nested-env", "base_url": "http://127.0.0.1:9",
            "variables": nested})
        check("环境创建成功", r.status_code in (200, 201), r.text)
        got = next(x for x in c.get("/api/api-environments", headers=h).json()
                   if x["id"] == r.json()["id"])
        check("环境嵌套变量脱敏", "R28-NESTED-SECRET" not in str(got["variables"]), got["variables"])

        for region in ("setup_steps", "teardown_steps"):
            r = c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": f"cross-{region}", "steps": [],
                region: [{"type": "request", "endpoint_id": bid_e, "path": "/x"}]})
            check(f"创建时校验 {region} 跨项目 endpoint", r.status_code == 409, r.text)

        # AI 导入的每个 asset 在写库前校验；跨项目环境整批失败且不产生部分用例。
        with SessionLocal() as db:
            batch = m.ApiGenerationBatch(project_id=pid, status="draft", items=[
                {"index": 0, "status": "draft", "asset": {
                    "name": "ai-cross-env", "description": "", "steps": [],
                    "environment_id": bid_env, "variables": {}, "tags": []}}])
            db.add(batch); db.commit(); bid = batch.id
        before_count = None
        with SessionLocal() as db:
            before_count = db.query(m.ApiCase).filter_by(project_id=pid).count()
        r = c.post(f"/api/api-generation-batches/{bid}/import", headers=h,
                   json={"indexes": [0]})
        check("AI 导入跨项目环境被拒绝", r.status_code in (400, 404, 409), r.text)
        with SessionLocal() as db:
            after_count = db.query(m.ApiCase).filter_by(project_id=pid).count()
            check("AI 导入失败无部分写入", after_count == before_count,
                  {"before": before_count, "after": after_count})

        # 历史修订中的跨项目引用不能通过回滚重新启用。
        legacy = c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "rollback-cross", "steps": []}).json()
        lcid = legacy["id"]
        with SessionLocal() as db:
            rev = db.query(m.ApiCaseRevision).filter_by(case_id=lcid, version=1).one()
            rev.after = {**(rev.after or {}), "environment_id": bid_env,
                         "setup_steps": [{"type": "request", "auth_ref": bid_auth, "path": "/x"}]}
            db.commit()
        r = c.put(f"/api/api-cases/{lcid}", headers=h,
                  json={"version": 1, "description": "v2"})
        assert r.status_code == 200, r.text
        r = c.post(f"/api/api-cases/{lcid}/rollback", headers=h,
                   json={"version": 2, "target_version": 1})
        check("回滚历史跨项目环境/鉴权被拒绝", r.status_code in (400, 404, 409), r.text)

        r = c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "bad-steps", "steps": {"x": 1}})
        check("steps 非数组创建返回 400", r.status_code == 400, r.text)
        r = c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "bad-vars", "steps": [], "variables": [1, 2]})
        check("variables 非对象创建返回 400", r.status_code == 400, r.text)
        r = c.post(f"/api/api-cases/{cid}/run", headers=h, json={"environment_id": "abc"})
        check("运行 environment_id=abc 返回 400", r.status_code == 400, r.text)
        r = c.post(f"/api/api-cases/{cid}/run", headers=h, json={"auth_id": []})
        check("运行 auth_id=[] 返回 400", r.status_code == 400, r.text)
        r = c.post(f"/api/api-cases/{cid}/run", headers=h, json={"min_pass_rate": "abc"})
        check("运行 min_pass_rate=abc 返回 400", r.status_code == 400, r.text)

        r = c.put(f"/api/api-cases/{cid}", headers=h,
                  json={"version": 2, "description": "hash-v2"})
        check("用于 hash 审计的 v3 更新成功", r.status_code == 200, r.text)
        with SessionLocal() as db:
            row = db.get(m.ApiCase, cid)
            rev = db.query(m.ApiCaseRevision).filter_by(case_id=cid, version=row.version).one()
            expected = api_assets.content_hash(api_assets.case_content(row))
            check("最新修订 after.content_hash 与当前重算一致",
                  (rev.after or {}).get("content_hash") == expected == row.content_hash,
                  {"rev": (rev.after or {}).get("content_hash"), "row": row.content_hash,
                   "expected": expected})

    print(f"\nR28 REVIEW PASS: {CHECKS} checks")


if __name__ == "__main__":
    main()
