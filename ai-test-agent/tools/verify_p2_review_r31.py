#!/usr/bin/env python3
"""R31：重复套件关联稳定身份、按关联 critical、UI 当前下标、非法数字与旧调度归属。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r31_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import init_db, SessionLocal  # noqa: E402
from web import models as m  # noqa: E402
import web.routers.ui_orch as uo  # noqa: E402

CHECKS = 0


def check(name, ok, detail=""):
    global CHECKS
    if not ok:
        raise AssertionError(f"{name}: {detail}")
    CHECKS += 1
    print(f"  ok - {name}", flush=True)


def login(c):
    r = c.post("/api/auth/login", json={"username": "admin", "password": "123456"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def links(db, sid):
    return db.query(m.ApiSuiteCase).filter_by(suite_id=sid).order_by(
        m.ApiSuiteCase.sort_order, m.ApiSuiteCase.id).all()


def main():
    init_db()
    with TestClient(app, raise_server_exceptions=False) as c:
        h = login(c)
        pid = c.post("/api/projects", headers=h, json={"name": "R31"}).json()["id"]
        cid = c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "same", "steps": []}).json()["id"]
        with SessionLocal() as db:
            row = db.get(m.ApiCase, cid)
            row.status = "enabled"
            row.review = {"decision": "approved", "reviewed_by": "admin",
                          "content_hash": row.content_hash}
            db.commit()
        payload = {"project_id": pid, "name": "dup", "cases": [
            {"case_id": cid, "variables": {"token": "SECRET-A"},
             "critical": False, "enabled": True},
            {"case_id": cid, "variables": {"token": "SECRET-B"},
             "critical": True, "enabled": False}]}
        sid = c.post("/api/api-suites", headers=h, json=payload).json()["id"]
        before = c.get(f"/api/api-suites/{sid}", headers=h).json()["cases"]
        check("GET 返回两个稳定 link_id", len({x["link_id"] for x in before}) == 2, before)

        r = c.put(f"/api/api-suites/{sid}", headers=h,
                  json={"cases": [before[1], before[0]]})
        check("带 link_id 重排 200", r.status_code == 200, r.text)
        with SessionLocal() as db:
            after = links(db, sid)
            check("重排后 B/A 变量和门禁随 link_id",
                  [x.variables.get("token") for x in after] == ["SECRET-B", "SECRET-A"]
                  and [x.critical for x in after] == [True, False]
                  and [x.enabled for x in after] == [False, True],
                  [(x.variables, x.critical, x.enabled) for x in after])

        r = c.put(f"/api/api-suites/{sid}", headers=h, json={
            "cases": [{"case_id": cid}, {"case_id": cid}]})
        check("两个重复关联缺 link_id 且需继承时明确 409，不猜",
              r.status_code == 409, r.text)
        with SessionLocal() as db:
            row = links(db, sid)
            check("409 不删原关联",
                  [x.variables.get("token") for x in row] == ["SECRET-B", "SECRET-A"])

        r = c.put(f"/api/api-suites/{sid}", headers=h, json={"cases": [before[1]]})
        check("仅保留原第二项 200", r.status_code == 200, r.text)
        with SessionLocal() as db:
            row = links(db, sid)
            check("子集保留 B 而非按序号错绑 A",
                  len(row) == 1 and row[0].variables.get("token") == "SECRET-B"
                  and row[0].critical is True and row[0].enabled is False,
                  [(x.variables, x.critical, x.enabled) for x in row])

        for field, value in (("sort_order", "abc"), ("case_id", "abc"), ("variables", [])):
            body = {"cases": [{"case_id": cid, field: value}]}
            r = c.put(f"/api/api-suites/{sid}", headers=h, json=body)
            check(f"非法关联 {field} 返回 4xx 非 500", 400 <= r.status_code < 500,
                  (r.status_code, r.text[:300]))

        # 同 case 两次执行：第一次非关键失败、第二次关键通过，不能按 case_id 误伤。
        c.post(f"/api/api-suites/{sid}/cases", headers=h, json={}).status_code if False else None
        with SessionLocal() as db:
            db.query(m.ApiSuiteCase).filter_by(suite_id=sid).delete()
            db.add_all([
                m.ApiSuiteCase(suite_id=sid, case_id=cid, sort_order=0, enabled=True,
                               critical=False, variables={"token": "RUN-A"}),
                m.ApiSuiteCase(suite_id=sid, case_id=cid, sort_order=1, enabled=True,
                               critical=True, variables={"token": "RUN-B"}),
            ])
            db.commit()
        seen = []
        import agents.api_flow as af
        original = af.run_case

        def fake(case_dict, **kwargs):
            token = (kwargs.get("variable_pool") or {}).get("token")
            seen.append(token)
            failed = token == "RUN-A"
            return {"status": "failed" if failed else "passed", "total": 1,
                    "passed": 0 if failed else 1, "failed": 1 if failed else 0,
                    "error": 0, "timeout": 0, "skipped": 0, "blocked": 0,
                    "passed_rate": 0 if failed else 100.0,
                    "steps": [{"name": token, "type": "case",
                               "status": "failed" if failed else "passed"}]}

        af.run_case = fake
        try:
            r = c.post(f"/api/api-suites/{sid}/run", headers=h,
                       json={"base_url": "http://127.0.0.1:9", "min_pass_rate": 0,
                             "max_failed": 99})
        finally:
            af.run_case = original
        check("重复关联运行使用各自变量", seen == ["RUN-A", "RUN-B"], seen)
        gate = r.json().get("gate") or {}
        check("非关键的第一次失败不被第二次 critical 同 ID 扩大",
              r.status_code == 200 and not gate.get("critical_failed"),
              {"status": r.status_code, "critical_failed": gate.get("critical_failed"),
               "reasons": gate.get("reasons")})

        # UI 三个相同 ID：第二项失败后只应 blocked 最后一项；末项失败则为 0。
        ucid = c.post("/api/ui-cases", headers=h, json={
            "project_id": pid, "name": "same-ui",
            "steps": [{"action": "goto", "params": {"url": "http://127.0.0.1:9"}}]}).json()["id"]
        got = c.get(f"/api/ui-cases/{ucid}", headers=h).json()
        r = c.post(f"/api/ui-cases/{ucid}/review", headers=h, json={
            "version": got["version"], "content_hash": got["content_hash"],
            "decision": "approved", "note": "ok"})
        assert r.status_code == 200, r.text
        usid = c.post("/api/ui-suites", headers=h, json={
            "project_id": pid, "name": "dup-ui", "case_ids": [ucid, ucid, ucid],
            "pre_fail_skip": True}).json()["id"]
        calls = {"n": 0, "fail_at": 2}

        async def fake_post(path, payload, timeout=150):
            calls["n"] += 1
            failed = calls["n"] == calls["fail_at"]
            return {"status": "failed" if failed else "success", "engine": "fake",
                    "steps": [{"name": "s", "status": "failed" if failed else "passed",
                               "error": "intentional" if failed else ""}]}

        old_post = uo._post_ui
        uo._post_ui = fake_post
        try:
            # 第二次失败，仍有第三个未执行。
            r = c.post(f"/api/ui-suites/{usid}/run", headers=h, json={})
            data = r.json()
            check("重复 UI ID 第二项失败只 block 后续 1 项",
                  data.get("blocked") == 1 and len(data.get("not_run") or []) == 1,
                  {"blocked": data.get("blocked"), "not_run": data.get("not_run")})
            # 三次均执行，第三次失败，后面没有项。
            calls["n"] = 0
            calls["fail_at"] = 3
            r = c.post(f"/api/ui-suites/{usid}/run", headers=h, json={})
            data = r.json()
            check("重复 UI ID 末项失败不多生成 blocked",
                  data.get("blocked") == 0 and not data.get("not_run"),
                  {"blocked": data.get("blocked"), "not_run": data.get("not_run")})
        finally:
            uo._post_ui = old_post

        r = c.post("/api/review-comments", headers=h,
                   json={"case_id": "abc", "case_type": "api", "content": "x"})
        check("评论 case_id=abc 返回 4xx 非 500", 400 <= r.status_code < 500, r.text)
        sch = c.post("/api/schedules", headers=h, json={
            "project_id": pid, "name": "s", "target_type": "api_case",
            "target_id": cid, "cron": "* * * * *"}).json()
        r = c.put(f"/api/schedules/{sch['id']}", headers=h, json={"target_id": "abc"})
        check("调度更新 target_id=abc 返回 400", r.status_code == 400, r.text)
        r = c.put(f"/api/api-cases/{cid}", headers=h, json={"environment_id": []})
        check("API 更新 environment_id=[] 返回 400 而非 500", r.status_code == 400, r.text)

    print(f"\nR31 REVIEW PASS: {CHECKS} checks")


if __name__ == "__main__":
    main()
