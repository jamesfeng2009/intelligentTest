#!/usr/bin/env python3
"""R26：API 修订版本、回滚/重校验/AI 导入乐观锁、评审身份与旧审批。"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r26_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import init_db, SessionLocal  # noqa: E402
from web import models as m  # noqa: E402
import web.routers.api_core as ac  # noqa: E402
import web.routers.scenarios as sc  # noqa: E402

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


def create(c, h, pid, name, status="draft"):
    r = c.post("/api/api-cases", headers=h, json={
        "project_id": pid, "name": name, "description": "D0", "steps": [],
        "status": status, "reviewed_by": "someone-else"})
    assert r.status_code == 201, r.text
    return r.json()


def main():
    init_db()
    with TestClient(app, raise_server_exceptions=False) as c:
        admin = login(c)
        qa = login(c, "qa")
        with SessionLocal() as db:
            p = m.Project(name="R26-CAS")
            db.add(p); db.flush()
            db.add(m.ProjectMember(project_id=p.id, username="qa", member_role="editor"))
            db.commit(); pid = p.id

        x = create(c, admin, pid, "revision-versions")
        cid = x["id"]
        r = c.put(f"/api/api-cases/{cid}", headers=admin,
                  json={"version": 1, "description": "D2"})
        check("v2 更新成功", r.status_code == 200 and r.json()["version"] == 2, r.text)
        r = c.put(f"/api/api-cases/{cid}", headers=admin,
                  json={"version": 2, "description": "D3"})
        check("v3 更新成功", r.status_code == 200 and r.json()["version"] == 3, r.text)
        revs = c.get(f"/api/api-cases/{cid}/revisions", headers=admin).json()
        check("修订版本与用例版本一一对应", sorted(v["version"] for v in revs) == [1, 2, 3], revs)
        r = c.post(f"/api/api-cases/{cid}/rollback", headers=admin,
                   json={"version": 3, "target_version": 1})
        check("可回滚到真实存在的 v1", r.status_code == 200 and
              r.json()["version"] == 4 and r.json()["description"] == "D0", r.text)

        y = create(c, admin, pid, "enabled-target", status="enabled")
        yid = y["id"]
        r = c.put(f"/api/api-cases/{yid}", headers=admin,
                  json={"version": 1, "status": "disabled"})
        assert r.status_code == 200, r.text
        r = c.put(f"/api/api-cases/{yid}", headers=admin,
                  json={"version": 2, "description": "CHANGED"})
        assert r.status_code == 200, r.text
        before = c.get(f"/api/api-cases/{yid}", headers=admin).json()
        r = c.post(f"/api/api-cases/{yid}/rollback", headers=admin,
                   json={"version": 3, "target_version": 1})
        after = c.get(f"/api/api-cases/{yid}", headers=admin).json()
        check("回滚到 enabled 但未本次确认返回 409 且不变", r.status_code == 409 and
              after["version"] == before["version"] and after["description"] == "CHANGED", r.text)

        # qa 可评审，但不能把审计人写成 admin。
        z = create(c, qa, pid, "reviewer-identity")
        r = c.post("/api/api-cases/batch-review", headers=qa, json={
            "project_id": pid, "case_ids": [z["id"]], "status": "enabled",
            "reviewed_by": "admin"})
        check("qa 显式评审成功", r.status_code == 200 and r.json()["updated"] == [z["id"]], r.text)
        actual = c.get(f"/api/api-cases/{z['id']}", headers=qa).json()["review"]["reviewed_by"]
        check("审计人固定为 qa，不能冒签 admin", actual == "qa", actual)

        # 两个同 version 回滚：一个成功，一个 409，不得 500。
        race = create(c, admin, pid, "rollback-race")
        rid = race["id"]
        with SessionLocal() as db:
            row = db.get(m.ApiCase, rid)
            row.status = "enabled"; row.review = {"decision": "approved", "reviewed_by": "admin"}
            row.version = 7; row.row_version = 7
            db.commit()
        codes, barrier = [], threading.Barrier(2)

        def rollback():
            barrier.wait()
            resp = c.post(f"/api/api-cases/{rid}/rollback", headers=admin, json={
                "version": 7, "target_version": 1, "confirm_review": True})
            codes.append(resp.status_code)

        ts = [threading.Thread(target=rollback) for _ in range(2)]
        for t in ts: t.start()
        for t in ts: t.join()
        check("并发回滚为 200+409", sorted(codes) == [200, 409], codes)

        # 场景重校验并发提交也必须由 row_version 拦截。
        s = create(c, admin, pid, "revalidate-race")
        sid = s["id"]
        with SessionLocal() as db:
            spec = m.ApiSpec(project_id=pid, name="s", content={}, content_hash="h")
            db.add(spec); db.flush()
            batch = m.ScenarioBatch(project_id=pid, spec_id=spec.id,
                                    scenarios=[{"sample_id": "s1", "nodes": []}], retrieval=[])
            db.add(batch); db.flush()
            row = db.get(m.ApiCase, sid)
            row.source = {"kind": "requirement_scenario", "scenario_batch_id": batch.id,
                          "sample_id": "s1"}
            db.commit()
        original = sc.gen.validate_scenario
        barrier2 = threading.Barrier(2)

        def wrapped(*a, **kw):
            barrier2.wait(timeout=15)
            return []

        sc.gen.validate_scenario = wrapped
        codes2 = []

        def revalidate():
            resp = c.post(f"/api/api-cases/{sid}/scenario/revalidate",
                          headers=admin, json={"version": 1})
            codes2.append(resp.status_code)

        ts = [threading.Thread(target=revalidate) for _ in range(2)]
        for t in ts: t.start()
        for t in ts: t.join()
        sc.gen.validate_scenario = original
        check("并发场景重校验为 200+409", sorted(codes2) == [200, 409], codes2)

        # AI 导入在写修订后、提交前被普通 PUT 超过，最终 commit 必须 409 且整体回滚。
        with SessionLocal() as db:
            case = m.ApiCase(project_id=pid, name="old", description="OLD", steps=[],
                             status="draft", version=1, row_version=1, review={})
            db.add(case); db.flush(); aid = case.id
            gen_batch = m.ApiGenerationBatch(project_id=pid, status="draft", items=[{
                "index": 0, "status": "imported", "case_id": aid,
                "asset": {"name": "imported", "description": "IMPORT-NEW", "steps": [],
                          "variables": {}, "tags": [], "source": {}}}])
            db.add(gen_batch); db.commit(); bid = gen_batch.id
        original_add = ac._add_case_revision
        entered, release = threading.Event(), threading.Event()

        def blocking_add(db_, case, before, after, username, note=""):
            if note.startswith("AI batch #") and not entered.is_set():
                entered.set(); assert release.wait(20)
            return original_add(db_, case, before, after, username, note)

        ac._add_case_revision = blocking_add
        result = {}

        def do_import():
            result["resp"] = c.post(f"/api/api-generation-batches/{bid}/import", headers=admin,
                                   json={"indexes": [0], "strategy": "update",
                                         "confirm_diff": True, "expected_version": 1})

        t = threading.Thread(target=do_import); t.start()
        assert entered.wait(15), "import did not reach revision"
        put = c.put(f"/api/api-cases/{aid}", headers=admin,
                     json={"version": 1, "description": "CONCURRENT-PUT"})
        release.set(); t.join(30)
        ac._add_case_revision = original_add
        check("AI 导入竞争期间普通 PUT 成功", put.status_code == 200, put.text)
        check("AI 导入提交冲突返回 409 而非 500", result["resp"].status_code == 409,
              result["resp"].text[:800])
        with SessionLocal() as db:
            row = db.get(m.ApiCase, aid)
            check("导入冲突未覆盖并发 PUT", row.description == "CONCURRENT-PUT", row.description)

        # 构造 R26 前真实错位序列 v1/v3/v4，启动修复应按 id 重排为 v1/v2/v3。
        legacy = create(c, admin, pid, "legacy-misnumbered")
        lid = legacy["id"]
        with SessionLocal() as db:
            db.add(m.ApiCaseRevision(case_id=lid, version=3, before={}, after={
                "name": "legacy-misnumbered", "description": "V2-CONTENT", "status": "draft",
                "steps": [], "variables": {}}, changed_by="legacy"))
            db.add(m.ApiCaseRevision(case_id=lid, version=4, before={}, after={
                "name": "legacy-misnumbered", "description": "V3-CONTENT", "status": "draft",
                "steps": [], "variables": {}}, changed_by="legacy"))
            row = db.get(m.ApiCase, lid)
            row.version = 3; row.row_version = 3
            db.commit()
        from web.db import _repair_api_case_revisions, engine
        _repair_api_case_revisions(engine)
        with SessionLocal() as db:
            versions = [r.version for r in db.query(m.ApiCaseRevision).filter_by(
                case_id=lid).order_by(m.ApiCaseRevision.id).all()]
            check("旧 v1/v3/v4 修订启动修复为 v1/v2/v3", versions == [1, 2, 3], versions)
        r = c.post(f"/api/api-cases/{lid}/rollback", headers=admin,
                   json={"version": 3, "target_version": 2})
        check("修复后的旧 v2 可回滚", r.status_code == 200 and
              r.json()["description"] == "V2-CONTENT", r.text)

    print(f"\nR26 REVIEW PASS: {CHECKS} checks")


if __name__ == "__main__":
    main()
