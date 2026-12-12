#!/usr/bin/env python3
"""R34：跨 UI 套件 target 身份、报告重复、mixed 导入、自引用 FK。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r34_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import init_db, SessionLocal  # noqa: E402
from web import models as m  # noqa: E402
from ci.policy import freeze_cases  # noqa: E402
from ci.reports import test_rows_for_asset  # noqa: E402

CHECKS = 0


def check(name, ok, detail=""):
    global CHECKS
    if not ok:
        raise AssertionError(f"{name}: {detail}")
    CHECKS += 1
    print(f"  ok - {name}", flush=True)


def main():
    init_db()
    with TestClient(app, raise_server_exceptions=False) as c:
        h = {"Authorization": "Bearer " + c.post(
            "/api/auth/login", json={"username": "admin", "password": "123456"}).json()["token"]}
        pid = c.post("/api/projects", headers=h, json={"name": "R34"}).json()["id"]
        ucid = c.post("/api/ui-cases", headers=h, json={
            "project_id": pid, "name": "same-ui",
            "steps": [{"action": "goto", "params": {"url": "http://127.0.0.1:9"}}]}).json()["id"]
        got = c.get(f"/api/ui-cases/{ucid}", headers=h).json()
        assert c.post(f"/api/ui-cases/{ucid}/review", headers=h, json={
            "version": got["version"], "content_hash": got["content_hash"],
            "decision": "approved", "note": "ok"}).status_code == 200
        s1 = c.post("/api/ui-suites", headers=h, json={
            "project_id": pid, "name": "one", "case_ids": [ucid]}).json()["id"]
        s2 = c.post("/api/ui-suites", headers=h, json={
            "project_id": pid, "name": "two", "case_ids": [ucid]}).json()["id"]
        with SessionLocal() as db:
            targets = [{"target_type": "ui_suite", "target_id": s1,
                        "row": db.get(m.UiSuite, s1)},
                       {"target_type": "ui_suite", "target_id": s2,
                        "row": db.get(m.UiSuite, s2)}]
            policy = {"critical_case_ids": [f"ui_case:{ucid}"], "required_case_ids": [],
                      "critical_tags": [], "critical_names": []}
            selected, critical, required = freeze_cases(db, pid, targets, policy)
            ids = [x["suite_item_id"] for x in critical]
            check("两个 UI 套件同槽位生成不同全局关联身份",
                  len(critical) == 2 and len(set(ids)) == 2
                  and f"ui_suite:{s1}:item:0" in ids and f"ui_suite:{s2}:item:0" in ids, ids)

        # mixed 路由曾因函数内 import 导致 UnboundLocalError。
        r = c.post("/api/mixed/suite", headers=h, json={
            "project_id": pid, "name": "mixed-empty", "api_case_ids": [], "ui_case_ids": []})
        check("mixed/suite 正常请求不是 500", r.status_code != 500, r.text[:400])

    # 单 UI 关联：steps/case_results/not_run/gate 重复描述同一 blocked 事实，
    # 只保留一个 blocked 用例行；另一 passed 用例不被补成 missing。
    asset = m.AssetRun(status="blocked", total=1, passed=1, blocked=1, steps=[
        {"case_id": 1, "name": "ok", "status": "passed", "steps": [{"name": "s", "status": "passed"}]},
        {"case_id": 2, "name": "blocked", "status": "blocked", "steps": [], "error_message": "setup"}],
        context={"gate_policy": {"selected_cases": [
            {"ref_type": "ui_case", "case_id": 1, "suite_item_id": "ui_suite:1:item:0",
             "target_refs": [{"target_type": "ui_suite", "target_id": 1}]},
            {"ref_type": "ui_case", "case_id": 2, "suite_item_id": "ui_suite:1:item:1",
             "target_refs": [{"target_type": "ui_suite", "target_id": 1}]}]},
            "case_results": [{"case_id": 2, "status": "blocked", "run_id": 5}]},
        summary={"case_results": [{"case_id": 2, "status": "blocked"}]},
        gate={"case_decisions": [
            {"case_id": 1, "status": "passed"}, {"case_id": 2, "status": "missing"}]})
    item = m.CiRunItem(target_type="ui_suite", target_id=1)
    rows = test_rows_for_asset(asset, item)
    names = [x.get("name") for x in rows]
    check("同一 UI blocked 关联在 JUnit 只出现一次",
          names.count("blocked") == 1 and names.count("ok") == 0, names)

    # 自引用 FK 预检 SQL 必须能执行，且合法 parent_id 不报孤儿。
    import sqlite3
    from sqlalchemy import create_engine
    from scripts.migrate_sqlite_to_pg import _check_orphan_foreign_keys
    legacy = TMP / "selfref.db"
    con = sqlite3.connect(legacy)
    con.execute("CREATE TABLE test_suites (id INTEGER PRIMARY KEY, project_id INTEGER, "
                "parent_id INTEGER, name VARCHAR(100))")
    con.execute("INSERT INTO test_suites VALUES(1,NULL,NULL,'root')")
    con.execute("INSERT INTO test_suites VALUES(2,NULL,1,'child')")
    con.commit(); con.close()
    eng = create_engine(f"sqlite:///{legacy}")
    orphans = _check_orphan_foreign_keys(eng)
    selfref = [x for x in orphans if x["table"] == "test_suites" and x["column"] == "parent_id"]
    check("自引用 FK 预检可执行且合法 parent 不误报", not selfref, orphans)

    print(f"\nR34 REVIEW PASS: {CHECKS} checks")


if __name__ == "__main__":
    main()
