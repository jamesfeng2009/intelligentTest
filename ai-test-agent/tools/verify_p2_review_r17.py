#!/usr/bin/env python3
"""R17 对抗回归：一次性历史归属、旧路由授权、删除作用域、迟建 CI 子 run。

支持 AI_TEST_VERIFY_DATABASE_URL 指定全新 PostgreSQL 17 数据库；默认临时 SQLite。
任何脆弱条件都以 AssertionError/非零退出暴露，不打印 PASS 掩盖失败。
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r17_"))
os.environ["DATABASE_URL"] = (os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or
                              f"sqlite:///{TMP}/probe.db")
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ["AI_TEST_STORAGE_DIR"] = str(TMP / "storage")
os.environ["AI_TEST_ARTIFACTS"] = str(TMP / "storage")
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from ci import runner  # noqa: E402
from web import models as m  # noqa: E402
from web.app import app  # noqa: E402
from web.db import SessionLocal, engine, init_db  # noqa: E402

CHECKS = 0


def check(name: str, condition: bool, detail="") -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"{name}: {detail}")
    CHECKS += 1
    print(f"  ok - {name}", flush=True)


def project(db: SessionLocal, name: str) -> m.Project:
    uid = db.query(m.User.id).filter_by(username="admin").scalar()
    row = m.Project(name=name, owner_id=uid)
    db.add(row); db.flush()
    return row


def auth(c: TestClient, username: str) -> dict:
    response = c.post("/api/auth/login", json={"username": username, "password": "123456"})
    assert response.status_code == 200, response.text
    return {"Authorization": "Bearer " + response.json()["token"]}


def verify_history_auth_delete(c: TestClient) -> None:
    print("== 历史归属只在首次迁移推断 ==", flush=True)
    ah, qh = auth(c, "admin"), auth(c, "qa")
    with SessionLocal() as db:
        a, b = project(db, "R17-NOTIFY-A"), project(db, "R17-NOTIFY-B")
        db.add(m.ProjectMember(project_id=b.id, username="qa", member_role="viewer"))
        aid, bid = a.id, b.id
        db.add(m.AssetRun(id=94001, project_id=aid, target_type="api_case", target_id=1,
                          engine="api_flow", status="error", error=1, total=1))
        rec = m.NotifyRecord(rule_id=0, channel_id=0, project_id=0, run_type="", run_id=94001,
                             task_event="failure", detail="OLD-A-NOTIFY-SECRET")
        db.add(rec); db.commit(); recid = rec.id
    check("A 可删除且保留无法证明归属的历史通知",
          c.delete(f"/api/projects/{aid}", headers=ah).status_code == 204)
    init_db()
    with SessionLocal() as db:
        row = db.get(m.NotifyRecord, recid)
        check("第一次后续启动不重猜无主通知", row.project_id == 0 and not row.run_type,
              (row.project_id, row.run_type))
        db.add(m.AssetRun(id=94001, project_id=bid, target_type="api_case", target_id=2,
                          engine="api_flow", status="passed", passed=1, total=1))
        db.commit()
    init_db()
    with SessionLocal() as db:
        row = db.get(m.NotifyRecord, recid)
        check("ID 被 B 复用后二次迁移仍不把旧通知归属 B",
              row.project_id == 0 and not row.run_type,
              (row.project_id, row.run_type))
    response = c.get(f"/api/notify-records?project_id={bid}", headers=qh)
    check("B 成员不能通过复用 run_id 读到 A 的旧通知", response.status_code == 200 and
          all(x.get("detail") != "OLD-A-NOTIFY-SECRET" for x in response.json()), response.text[:300])

    print("== 歧义历史评论与旧路由对象授权 ==", flush=True)
    with SessionLocal() as db:
        a2, b2 = project(db, "R17-COMMENT-A"), project(db, "R17-COMMENT-B")
        db.add(m.ProjectMember(project_id=b2.id, username="qa", member_role="viewer"))
        legacy_b = m.TestCase(project_id=b2.id, case_type="ui", title="B-ui", status="draft")
        db.add(legacy_b); db.flush(); x = legacy_b.id
        db.add(m.UiCase(id=x, project_id=a2.id, name="A-ui", steps=[], variables={}, status="draft"))
        comment = m.ReviewComment(project_id=None, case_id=x, case_type="ui", asset_type="",
                                  author="a", content="OLD-A-UI-COMMENT-SECRET")
        db.add(comment); db.commit(); acid = comment.id
        a2id = a2.id
    init_db()
    response = c.delete(f"/api/projects/{a2id}", headers=ah)
    check("删除 A 时不误删歧义 NULL 评论", response.status_code == 204, response.text)
    init_db()
    with SessionLocal() as db:
        row = db.get(m.ReviewComment, acid)
        check("二次迁移不把歧义评论重绑定到 B",
              row.project_id is None and row.asset_type == "",
              (row.project_id, row.asset_type))
    response = c.get(f"/api/review-comments?case_id={x}&case_type=ui", headers=qh)
    check("B 成员看不到隔离的旧 A 评论", response.status_code == 200 and
          all(x.get("content") != "OLD-A-UI-COMMENT-SECRET"
              for x in response.json().get("items", [])), response.text[:300])

    with SessionLocal() as db:
        b3 = project(db, "R17-CASE-AUTH-B").id
        tc = m.TestCase(project_id=b3, case_type="api", title="admin-owned-B", status="draft")
        db.add(tc); db.commit(); tcid = tc.id
    response = c.get(f"/api/cases?project_id={b3}", headers=qh)
    read = response.status_code == 200 and any(x.get("id") == tcid for x in response.json())
    created = c.post("/api/cases", headers=qh, json={
        "project_id": b3, "case_type": "api", "title": "qa-cross-project-create",
        "steps": [], "expected": ""})
    deleted = c.delete(f"/api/cases/{tcid}", headers=qh)
    check("旧 /api/cases 列表/创建/删除均不能跨项目", not read and
          created.status_code == 404 and deleted.status_code == 404,
          {"read": read, "create": created.status_code, "delete": deleted.status_code})

    print("== 删除不得按宽命名空间误删 ==", flush=True)
    with SessionLocal() as db:
        a5, b5 = project(db, "R17-CANONICAL-DELETE-A"), project(db, "R17-CANONICAL-DELETE-B")
        ac = m.ApiCase(project_id=a5.id, name="A-reused-id", steps=[], variables={}, status="draft")
        db.add(ac); db.flush(); x5 = ac.id
        bc = m.ReviewComment(project_id=b5.id, case_id=x5, case_type="api_case",
                            asset_type="api_case", author="b", content="B-HISTORY-KEEP")
        br = m.CaseRevision(case_id=x5, case_type="api_case", kind="history",
                            before={}, after={})
        db.add_all([bc, br]); db.commit(); bcid, brid, a5id = bc.id, br.id, a5.id
    response = c.delete(f"/api/projects/{a5id}", headers=ah)
    check("删除 A 成功", response.status_code == 204, response.text)
    with SessionLocal() as db:
        check("B 的同 ID 规范评论与无项目修订均保留",
              db.get(m.ReviewComment, bcid) is not None and
              db.get(m.CaseRevision, brid) is not None)

    with SessionLocal() as db:
        b4 = project(db, "R17-REVISION-AUTH-B").id
        tc4 = m.TestCase(project_id=b4, case_type="api", title="revision-target",
                         status="draft", expected="ORIGINAL")
        db.add(tc4); db.flush()
        rev = m.CaseRevision(project_id=b4, case_id=tc4.id, case_type="api",
                             kind="selfheal", status="draft", before={},
                             after={"expected": "CROSS-PROJECT-APPROVED"})
        db.add(rev); db.commit(); revid, tcid4 = rev.id, tc4.id
    response = c.get("/api/selfheal/revisions", headers=qh)
    rev_read = response.status_code == 200 and any(x.get("id") == revid for x in response.json())
    approve = c.post(f"/api/selfheal/{revid}/approve", headers=qh)
    with SessionLocal() as db:
        applied = db.get(m.TestCase, tcid4).expected == "CROSS-PROJECT-APPROVED"
    check("selfheal 列表/审批不能跨项目且不改写目标", not rev_read and
          approve.status_code == 404 and not applied,
          {"read": rev_read, "approve": approve.status_code, "applied": applied})


def verify_ci_delayed_child() -> None:
    print("== CI 恢复后迟建套件子 run 围栏 ==", flush=True)
    from agents import api_flow
    from web.routers import api_core  # noqa: F401

    with SessionLocal() as db:
        pid = project(db, "R17-CI-SUITE").id
        tid = m.ServiceToken(project_id=pid, name="r17", token_hash="r17-" + str(pid),
                             token_prefix="r17", scopes=["ci:trigger", "ci:read"])
        db.add(tid); db.flush()
        cases = []
        for i in (1, 2):
            row = m.ApiCase(project_id=pid, name=f"R17-case-{i}", steps=[], variables={},
                            status="enabled", version=1, content_hash=f"h{i}")
            db.add(row); db.flush(); cases.append(row)
        env = m.ApiEnvironment(project_id=pid, name="R17-env", base_url="http://127.0.0.1:9")
        db.add(env); db.flush()
        suite = m.ApiSuite(project_id=pid, name="R17-suite", variables={},
                           fail_strategy="continue", environment_id=env.id)
        db.add(suite); db.flush()
        for i, case in enumerate(cases):
            db.add(m.ApiSuiteCase(suite_id=suite.id, case_id=case.id, sort_order=i,
                                  enabled=True, critical=False, variables={}))
        run = m.CiRun(project_id=pid, status="queued", requested_by="service-token:1",
                      worker_owner="", heartbeat_at=datetime.now(), gate={},
                      trigger_snapshot={}, policy_snapshot={})
        db.add(run); db.flush()
        item = m.CiRunItem(ci_run_id=run.id, project_id=pid, target_type="api_suite",
                           target_id=suite.id, target_name="R17-suite", status="queued")
        db.add(item); db.commit()
        rid, iid, c2 = run.id, item.id, cases[1].id

    entered, release = threading.Event(), threading.Event()
    original = api_flow.run_case
    calls = {"n": 0}

    def gated(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            entered.set()
            if not release.wait(30):
                raise TimeoutError("release timeout")
        step = {"name": "ok", "type": "request", "status": "passed", "error": ""}
        return {"status": "passed", "execution_status": "passed", "total": 1,
                "passed": 1, "failed": 0, "error": 0, "timeout": 0, "blocked": 0,
                "skipped": 0, "steps": [step],
                "gate": {"passed": True, "decision": "passed", "exit_code": 0}}

    api_flow.run_case = gated
    errors = []

    def worker() -> None:
        session = SessionLocal()
        try:
            runner.execute_ci_run(session, rid, owner=f"{socket.gethostname()}:999999:r17")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}:{exc}")
        finally:
            session.close()

    thread = threading.Thread(target=worker, name="r17-suite-worker")
    thread.start()
    try:
        assert entered.wait(30), f"second case did not start: {calls} {errors}"
        with SessionLocal() as db:
            recovered = runner.recover_interrupted_runs(db, startup=True, stale_after_seconds=0)
        release.set()
        thread.join(45)
        check("旧 worker 在恢复后停止", not thread.is_alive(), errors)
        with SessionLocal() as db:
            run = db.get(m.CiRun, rid)
            item = db.get(m.CiRunItem, iid)
            rows = [x for x in db.query(m.AssetRun).filter_by(project_id=pid).all()
                    if isinstance(x.context, dict) and
                    str(x.context.get("ci_run_id")) == str(rid)]
            late = [x for x in rows if x.target_type == "api_case" and x.target_id == c2]
            check("恢复成功且 run/item 为 error", rid in recovered and
                  run.status == "error" and item.status == "error",
                  (run.status, item.status))
            check("迟建第二例子 run 不存在或不能提交 passed",
                  not late or all(x.status in ("error", "timeout", "blocked", "cancelled")
                                  for x in late),
                  [(x.id, x.status) for x in late])
            check("旧 worker 未抛出未处理异常", errors == [], errors)
    finally:
        release.set()
        api_flow.run_case = original


def main() -> None:
    init_db()
    with TestClient(app) as c:
        verify_history_auth_delete(c)
    verify_ci_delayed_child()
    print(f"P2 REVIEW R17 PASS: {CHECKS} checks")
    print("DB:", os.environ["DATABASE_URL"])
    print("TMP:", TMP)


if __name__ == "__main__":
    main()
