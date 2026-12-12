#!/usr/bin/env python3
"""R22 状态机回归：chat reject 不得覆盖执行态；selfheal approve/reject CAS 互斥。"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r22_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ["AI_TEST_STORAGE_DIR"] = str(TMP / "storage")
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m  # noqa: E402

CHECKS = 0


def check(name, ok, detail=""):
    global CHECKS
    if not ok:
        raise AssertionError(f"{name}: {detail}")
    CHECKS += 1
    print(f"  ok - {name}", flush=True)


def main():
    init_db()
    with SessionLocal() as db:
        p = m.Project(name="R22-STATE")
        db.add(p); db.flush()
        db.add(m.ProjectMember(project_id=p.id, username="qa", member_role="owner"))
        case = m.TestCase(project_id=p.id, case_type="functional", title="state",
                          expected="ORIGINAL", status="ready")
        db.add(case); db.flush()
        ids = []
        for label in ("reject-first", "approve-first", "race"):
            rev = m.CaseRevision(project_id=p.id, case_id=case.id, case_type="functional",
                                 kind="expected", before={"expected": "ORIGINAL"},
                                 after={"expected": label}, status="draft")
            db.add(rev); db.flush(); ids.append(rev.id)
        executed = m.PendingAction(user_id="qa", project_id=p.id, tool_name="memory_store",
                                    args={}, status="executed", result_ref="claimed")
        rejected = m.PendingAction(user_id="qa", project_id=p.id, tool_name="query_reports",
                                    args={}, status="rejected")
        db.add_all([executed, rejected]); db.commit()
        pid, cid = p.id, case.id
        rid_reject, rid_approve, rid_race = ids
        executed_id, rejected_id = executed.id, rejected.id

    with TestClient(app, raise_server_exceptions=False) as c:
        token = c.post("/api/auth/login", json={"username": "qa", "password": "123456"}).json()["token"]
        h = {"Authorization": "Bearer " + token}

        r = c.post(f"/api/chat/pending-actions/{executed_id}/reject", headers=h)
        check("已认领/执行中动作不能驳回 409", r.status_code == 409, r.text)
        with SessionLocal() as db:
            row = db.get(m.PendingAction, executed_id)
            check("执行态不被 reject 覆盖", row.status == "executed" and row.result_ref == "claimed")
        r = c.post(f"/api/chat/pending-actions/{rejected_id}/reject", headers=h)
        check("重复 reject 幂等 200", r.status_code == 200, r.text)

        r = c.post(f"/api/selfheal/{rid_reject}/reject", headers=h)
        check("先 reject 200", r.status_code == 200, r.text)
        r = c.post(f"/api/selfheal/{rid_reject}/approve", headers=h)
        check("rejected 后 approve 409", r.status_code == 409, r.text)
        with SessionLocal() as db:
            check("rejected 终态及原文未变", db.get(m.CaseRevision, rid_reject).status == "rejected"
                  and db.get(m.TestCase, cid).expected == "ORIGINAL")

        r = c.post(f"/api/selfheal/{rid_approve}/approve", headers=h)
        check("先 approve 200", r.status_code == 200, r.text)
        r = c.post(f"/api/selfheal/{rid_approve}/reject", headers=h)
        check("approved 后 reject 409", r.status_code == 409, r.text)
        with SessionLocal() as db:
            check("approved 写回保留且终态不翻转",
                  db.get(m.CaseRevision, rid_approve).status == "approved" and
                  db.get(m.TestCase, cid).expected == "approve-first")

        barrier = threading.Barrier(2)
        out = []

        def call(action):
            barrier.wait()
            resp = c.post(f"/api/selfheal/{rid_race}/{action}", headers=h)
            out.append((action, resp.status_code))

        threads = [threading.Thread(target=call, args=(a,)) for a in ("approve", "reject")]
        for t in threads: t.start()
        for t in threads: t.join()
        statuses = sorted(code for _, code in out)
        check("并发 approve/reject 恰一成功一冲突", statuses == [200, 409], out)
        winner = next(action for action, code in out if code == 200)
        with SessionLocal() as db:
            rev = db.get(m.CaseRevision, rid_race)
            case = db.get(m.TestCase, cid)
            check("并发终态与赢家一致且只写回一次", rev.status == "approved" if winner == "approve"
                  else rev.status == "rejected", (winner, rev.status))
            if winner == "approve":
                check("approve 赢家写回 race", case.expected == "race", case.expected)
            else:
                check("reject 赢家不写回", case.expected == "approve-first", case.expected)

        # 重复 approve 仍是既有幂等语义。
        r = c.post(f"/api/selfheal/{rid_approve}/approve", headers=h)
        check("重复 approve 幂等 200", r.status_code == 200, r.text)

    print(f"\nR22 STATE PASS: {CHECKS} checks")
    print(f"DB: {os.environ['DATABASE_URL']}")


if __name__ == "__main__":
    main()
