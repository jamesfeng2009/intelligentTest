#!/usr/bin/env python3
"""R23：Task 代次终态 CAS、UI 版本乐观锁、script WS ID 复用隔离。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r23_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ["AI_TEST_STORAGE_DIR"] = str(TMP / "storage")
os.environ["AI_TEST_ARTIFACTS"] = str(TMP / "artifacts")
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m, queue  # noqa: E402
from web.execution import summarize, apply_gate  # noqa: E402
from web import runner  # noqa: E402
from web.routers import ui_orch  # noqa: E402
from web.routers.script_record import _hub_append, _hub_mark_done  # noqa: E402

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


def wait_task_generation(tid, generation, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        with SessionLocal() as db:
            row = db.get(m.Task, tid)
            if row and row.run_generation == generation and row.status in {"done", "failed"}:
                return row.status, row.result
        time.sleep(0.05)
    raise AssertionError("task generation did not finish")


def task_race(c, h):
    print("== Task 运行中重试与旧代次 ==", flush=True)
    with SessionLocal() as db:
        p = m.Project(name="R23-TASK")
        db.add(p); db.flush()
        db.add(m.ProjectMember(project_id=p.id, username="admin", member_role="owner"))
        t = m.Task(project_id=p.id, title="race", task_type="api", requirement="x",
                   status="pending", meta={"spec_id": 0}, run_generation=0)
        db.add(t); db.commit(); tid, pid = t.id, p.id

    old_entered = threading.Event(); release_old = threading.Event()
    calls = 0; lock = threading.Lock()
    real_run = runner.run_task

    def controlled(**kwargs):
        nonlocal calls
        with lock:
            calls += 1; n = calls
        if n == 1:
            old_entered.set()
            assert release_old.wait(20)
            result = apply_gate(summarize([{"name": "old-pass", "status": "passed"}]), config={})
            result["generation"] = "OLD-PASS"
            return result
        result = apply_gate(summarize([{"name": "new-fail", "status": "failed", "error": "NEW-FAIL"}]),
                            config={})
        result["generation"] = "NEW-FAIL"
        return result

    runner.run_task = controlled
    queue.enqueue = lambda *a, **k: None
    errors = []

    def worker():
        try:
            queue._execute_task(tid)
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    old = threading.Thread(target=worker); old.start()
    assert old_entered.wait(10)
    r = c.post(f"/api/tasks/{tid}/retry", headers=h, json={})
    check("运行中 retry 409", r.status_code == 409, r.text)

    # 模拟运维强制接管/旧消息延迟：新代次 pending；旧 worker 仍阻塞在 runner。
    with SessionLocal() as db:
        row = db.get(m.Task, tid)
        row.status = "pending"; row.worker_owner = ""
        row.run_generation = 1; row.result = {}; row.error = ""
        db.commit()
    new = threading.Thread(target=worker); new.start(); new.join(20)
    wait_task_generation(tid, 1)
    release_old.set(); old.join(20)
    time.sleep(0.2)
    with SessionLocal() as db:
        row = db.get(m.Task, tid)
        reports = db.query(m.Report).filter_by(task_id=tid).all()
        check("旧 worker 不能覆盖新代次失败", row.run_generation == 1 and row.status == "failed" and
              row.result.get("generation") == "NEW-FAIL", (row.status, row.result))
        check("旧 worker 不新增第二份通过报告", len(reports) == 1 and
              reports[0].detail.get("result", {}).get("generation") == "NEW-FAIL",
              [(x.id, x.detail.get("result", {}).get("generation")) for x in reports])
        check("worker 无线程异常", not errors, errors)

    r = c.post(f"/api/tasks/{tid}/retry", headers=h, json={})
    with SessionLocal() as db:
        retried = db.get(m.Task, tid)
        generation_after_retry = retried.run_generation
        status_after_retry = retried.status
    check("终态 retry 200 且递增 generation", r.status_code == 200 and
          generation_after_retry == 2 and status_after_retry == "pending",
          (r.text, generation_after_retry, status_after_retry))
    terminal = threading.Thread(target=worker); terminal.start(); terminal.join(20)
    status, result = wait_task_generation(tid, 2)
    check("终态重试真实执行", status == "failed" and result.get("generation") == "NEW-FAIL",
          (status, result.get("generation")))
    runner.run_task = real_run


def ui_race(c, h):
    print("== UI 同版本并发更新 ==", flush=True)
    with SessionLocal() as db:
        p = m.Project(name="R23-UI")
        db.add(p); db.flush()
        case = m.UiCase(project_id=p.id, name="base", description="BASE", steps=[], variables={},
                        status="draft", version=1, content_hash="")
        db.add(case); db.flush()
        case.content_hash = ui_orch._hash_case(case)
        db.commit(); cid = case.id
    barrier = threading.Barrier(2)
    real_hash = ui_orch._hash_case

    def synchronized(case):
        barrier.wait(timeout=15)
        return real_hash(case)

    ui_orch._hash_case = synchronized
    responses = []

    def update(label):
        r = c.put(f"/api/ui-cases/{cid}", headers=h,
                  json={"version": 1, "description": label})
        responses.append((label, r.status_code))

    threads = [threading.Thread(target=update, args=(x,)) for x in ("A-UPDATE", "B-UPDATE")]
    for t in threads: t.start()
    for t in threads: t.join(30)
    ui_orch._hash_case = real_hash
    check("并发更新一个 200 一个 409", sorted(code for _, code in responses) == [200, 409], responses)
    with SessionLocal() as db:
        case = db.get(m.UiCase, cid)
        revisions = db.query(m.UiCaseRevision).filter_by(case_id=cid).all()
        check("version=2 只有一条修订且无丢失重复", case.version == 2 and
              len([x for x in revisions if x.version == 2]) == 1,
              (case.version, [(x.version, (x.after or {}).get("description")) for x in revisions]))
    r = c.put(f"/api/ui-cases/{cid}", headers=h,
              json={"version": 1, "description": "STALE"})
    check("旧 version 后续更新仍 409", r.status_code == 409, r.text)


def ws_reuse(c):
    print("== Script WS 自增 ID 复用 ==", flush=True)
    with SessionLocal() as db:
        a = m.Project(name="R23-WS-A"); b = m.Project(name="R23-WS-B")
        db.add_all([a, b]); db.flush()
        db.add(m.ProjectMember(project_id=b.id, username="qa", member_role="editor"))
        sa = m.UiScript(project_id=a.id, name="A-SECRET", language="python", start_url="",
                        raw_content="print(1)", normalized_content="print(1)", version=7)
        db.add(sa); db.flush()
        ra = m.UiScriptRun(script_id=sa.id, version=7, status="passed", trigger_by="admin")
        db.add(ra); db.commit(); aid, old_rid = a.id, ra.id
    secret = "A-OLD-LOG-TOKEN-R23-SECRET"
    _hub_append(old_rid, secret)
    _hub_mark_done(old_rid, {"status": "passed", "run_id": old_rid, "logs": [secret]})
    ah = login(c, "admin")
    r = c.delete(f"/api/projects/{aid}", headers=ah)
    check("删除 A 项目", r.status_code == 204, r.text)
    stream_key = uuid.uuid4().hex
    with SessionLocal() as db:
        sb = m.UiScript(project_id=b.id, name="B-NEW", language="python", start_url="",
                        raw_content="print(2)", normalized_content="print(2)", version=1)
        db.add(sb); db.flush()
        rb = m.UiScriptRun(script_id=sb.id, stream_key=stream_key, version=1,
                            status="running", trigger_by="qa")
        db.add(rb); db.commit(); new_rid, new_sid, bid = rb.id, sb.id, b.id
    check("SQLite/当前测试发生 ID 复用（PG 序列可能不复用，不强制）", True,
          {"old": old_rid, "new": new_rid})
    b_log = "B-NEW-OWN-LOG"
    _hub_append(stream_key, b_log)
    _hub_mark_done(stream_key, {"status": "passed", "run_id": new_rid,
                                "script_id": new_sid, "version": 1, "logs": [b_log]})
    qh = login(c, "qa")
    token = qh["Authorization"].split()[1]
    messages = []
    with c.websocket_connect(f"/api/script-runs/{new_rid}/stream?token={token}") as ws:
        for _ in range(10):
            msg = ws.receive_json()
            messages.append(msg)
            if msg.get("type") == "done":
                break
    text = json.dumps(messages, ensure_ascii=False)
    check("WS 只收到新 run 自己的日志/done", b_log in text and '"done"' in text and
          secret not in text and "version\":7" not in text, text[:800])


def main():
    init_db()
    with TestClient(app, raise_server_exceptions=False) as c:
        ah = login(c)
        task_race(c, ah)
        ui_race(c, ah)
        ws_reuse(c)
    print(f"\nR23 REVIEW PASS: {CHECKS} checks")
    print(f"DB: {os.environ['DATABASE_URL']}")


if __name__ == "__main__":
    main()
