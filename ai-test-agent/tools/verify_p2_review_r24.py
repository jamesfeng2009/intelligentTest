#!/usr/bin/env python3
"""R24：API 审批/编辑 CAS、UI 审批冲突、Task 跨项目关联与 CI 恢复围栏。"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r24_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m  # noqa: E402
from web.routers import scenarios, ui_orch  # noqa: E402
from ci.runner import recover_interrupted_runs  # noqa: E402

CHECKS = 0


def check(name, ok, detail=""):
    global CHECKS
    if not ok:
        raise AssertionError(f"{name}: {detail}")
    CHECKS += 1
    print(f"  ok - {name}", flush=True)


def login(c, username):
    r = c.post("/api/auth/login", json={"username": username, "password": "123456"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def main():
    init_db()
    with TestClient(app, raise_server_exceptions=False) as c:
        ah = login(c, "admin")
        qh = login(c, "qa")
        with SessionLocal() as db:
            a = m.Project(name="R24-A"); b = m.Project(name="R24-B")
            db.add_all([a, b]); db.flush()
            db.add(m.ProjectMember(project_id=b.id, username="qa", member_role="editor"))
            api = m.ApiCase(project_id=a.id, name="api-race", description="OLD", steps=[],
                            status="draft", version=1, review={"decision": "pending"})
            ui = m.UiCase(project_id=a.id, name="ui-review", steps=[], status="draft", version=1,
                          content_hash="")
            task_a = m.Task(project_id=a.id, title="A-TASK", task_type="api", status="running",
                            run_generation=2, worker_owner="new-owner", error="")
            db.add_all([api, ui, task_a]); db.flush()
            ui.content_hash = ui_orch._hash_case(ui)
            db.commit()
            aid, bid, api_id, ui_id, task_a_id, ui_hash = (
                a.id, b.id, api.id, ui.id, task_a.id, ui.content_hash)

        print("== API 审批与编辑交错 ==", flush=True)
        guard_entered = threading.Event()
        release_guard = threading.Event()
        original_guard = scenarios.scenario_case_guard

        def blocking_guard(db, case, enabling=False):
            guard_entered.set()
            assert release_guard.wait(20)
            return original_guard(db, case, enabling=enabling)

        scenarios.scenario_case_guard = blocking_guard
        responses = {}

        def approve():
            responses["approve"] = c.post("/api/api-cases/batch-review", headers=ah, json={
                "project_id": aid, "case_ids": [api_id], "status": "enabled",
                "reviewed_by": "admin", "expected_versions": {str(api_id): 1}})

        t = threading.Thread(target=approve); t.start()
        assert guard_entered.wait(15)  # 审批已加载 v1 并暂停，先让 PUT 完整提交。
        r_put = c.put(f"/api/api-cases/{api_id}", headers=ah,
                      json={"version": 1, "name": "api-race", "description": "NEW-CONTENT",
                            "steps": []})
        release_guard.set()
        t.join(20)
        scenarios.scenario_case_guard = original_guard
        check("编辑请求成功", r_put.status_code == 200, r_put.text)
        check("旧内容审批 409", responses["approve"].status_code == 409, responses["approve"].text)
        with SessionLocal() as db:
            row = db.get(m.ApiCase, api_id)
            check("新内容保持 draft 且未被旧审批启用", row.status == "draft" and
                  row.description == "NEW-CONTENT" and
                  (row.review or {}).get("decision") == "pending",
                  (row.status, row.description, row.review))

        print("== UI 审批/回滚冲突响应 ==", flush=True)
        # 顺序模拟“审批读取 v1 后，另一请求先提交编辑”：直接用两个独立 Session。
        from web.db import SessionLocal as SL
        s1, s2 = SL(), SL()
        try:
            stale = s1.get(m.UiCase, ui_id)
            current = s2.get(m.UiCase, ui_id)
            current.description = "EDIT-BEFORE-REVIEW"
            current.version = 2
            s2.commit()
            stale.review = {"decision": "approved", "content_hash": ui_hash}
            stale.status = "enabled"
            try:
                s1.commit(); stale_conflict = False
            except Exception as exc:
                from sqlalchemy.orm.exc import StaleDataError
                stale_conflict = isinstance(exc, StaleDataError)
                s1.rollback()
            check("旧 ORM 审批提交确实发生乐观锁冲突", stale_conflict)
        finally:
            s1.close(); s2.close()
        # 真实 HTTP 旧 version 审批/回滚必须 409，不是 500。
        r = c.post(f"/api/ui-cases/{ui_id}/review", headers=ah,
                   json={"version": 1, "decision": "approved", "content_hash": ui_hash})
        check("旧 version 审批 HTTP 409", r.status_code == 409, r.text[:300])
        rev = m.UiCaseRevision(case_id=ui_id, version=1, before={}, after={"description": "OLD"},
                               diff="", changed_by="admin")
        with SessionLocal() as db:
            db.add(rev); db.commit()
        r = c.post(f"/api/ui-cases/{ui_id}/rollback", headers=ah,
                   json={"version": 1, "target_version": 1})
        check("旧 version 回滚 HTTP 409", r.status_code == 409, r.text[:300])

        print("== Task 跨项目关联与 CI 恢复 ==", flush=True)
        with SessionLocal() as db:
            b_case = m.ApiCase(project_id=bid, name="B", steps=[])
            db.add(b_case); db.commit(); b_case_id = b_case.id
        r = c.post(f"/api/api-cases/{b_case_id}/run", headers=qh,
                   json={"task_id": task_a_id, "force": True})
        check("B 执行不能关联 A Task", r.status_code == 404, r.text[:300])
        with SessionLocal() as db:
            check("未创建 B AssetRun", db.query(m.AssetRun).filter_by(project_id=bid).count() == 0)
            # 模拟旧 CI 上下文指向 A Task，但当前 Task 已是新代次/owner。
            ci = m.CiRun(project_id=bid, status="running", worker_owner="old-ci",
                         heartbeat_at=datetime.now() - timedelta(seconds=180),
                         trigger_snapshot={}, policy_snapshot={})
            db.add(ci); db.flush()
            item = m.CiRunItem(ci_run_id=ci.id, project_id=bid, target_type="api_case",
                               target_id=b_case_id, status="running", attempts=1)
            asset = m.AssetRun(project_id=bid, target_type="api_case", target_id=b_case_id,
                               status="running", task_id=task_a_id,
                               context={"ci_run_id": ci.id, "ci_item_id": item.id,
                                        "task_id": task_a_id, "task_generation": 1,
                                        "task_worker_owner": "old-owner"})
            db.add_all([item, asset]); db.commit(); ci_id = ci.id
        with SessionLocal() as db:
            recovered = recover_interrupted_runs(db, now=datetime.now(), stale_after_seconds=60)
            check("CI 恢复执行", ci_id in recovered, recovered)
        with SessionLocal() as db:
            task = db.get(m.Task, task_a_id)
            check("迟到 CI 未误杀 A 新代次 Task", task.status == "running" and
                  task.worker_owner == "new-owner" and task.error == "",
                  (task.status, task.worker_owner, task.error))

    print(f"\nR24 REVIEW PASS: {CHECKS} checks")
    print(f"DB: {os.environ['DATABASE_URL']}")


if __name__ == "__main__":
    main()
