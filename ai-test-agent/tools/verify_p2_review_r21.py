#!/usr/bin/env python3
"""R21 回归：实体 chunk 跨项目、并发 approve 原子性、撤权后聊天会话。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r21_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ["AI_TEST_STORAGE_DIR"] = str(TMP / "storage")
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m  # noqa: E402

CHECKS = 0


def check(name: str, ok: bool, detail="") -> None:
    global CHECKS
    if not ok:
        raise AssertionError(f"{name}: {detail}")
    CHECKS += 1
    print(f"  ok - {name}", flush=True)


def login(c: TestClient, username="qa") -> dict:
    r = c.post("/api/auth/login", json={"username": username, "password": "123456"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def main() -> None:
    init_db()
    with TestClient(app, raise_server_exceptions=False) as c:
        qh = login(c)
        with SessionLocal() as db:
            a = m.Project(name="R21-A"); b = m.Project(name="R21-B")
            db.add_all([a, b]); db.flush()
            db.add(m.ProjectMember(project_id=a.id, username="qa", member_role="editor"))
            doc_a = m.KnowledgeDoc(project_id=a.id, name="A", doc_type="prd", status="ready")
            doc_b = m.KnowledgeDoc(project_id=b.id, name="B", doc_type="prd", status="ready")
            db.add_all([doc_a, doc_b]); db.flush()
            chunk_b = m.KnowledgeChunk(doc_id=doc_b.id, seq=0,
                                       content="B-SECRET-CHUNK-R21", vector=[])
            chunk_a = m.KnowledgeChunk(doc_id=doc_a.id, seq=0,
                                       content="A-OWN-CHUNK-R21", vector=[])
            db.add_all([chunk_a, chunk_b]); db.flush()
            action = m.PendingAction(user_id="qa", project_id=a.id, tool_name="memory_store",
                                      args={"topic": "r21-concurrent", "content": "ONCE", "priority": 1},
                                      status="draft")
            session = m.ChatSession(user_id="qa", project_id=a.id, title="A",
                                    messages=[{"role": "assistant", "content": "A-SECRET-CHAT-REPLY"}])
            db.add_all([action, session]); db.commit()
            aid, bid, doc_a_id = a.id, b.id, doc_a.id
            chunk_a_id, chunk_b_id = chunk_a.id, chunk_b.id
            action_id, session_id = action.id, session.id

        print("== 实体 chunk 项目归属 ==", flush=True)
        r = c.post("/api/business-entities", headers=qh,
                   json={"project_id": aid, "name": "BAD-CHUNK", "etype": "order",
                         "source_doc_id": doc_a_id, "source_chunk_id": chunk_b_id})
        check("A doc + B chunk 创建被拒", r.status_code in (404, 422), r.text[:300])
        r = c.post("/api/business-entities", headers=qh,
                   json={"project_id": aid, "name": "GOOD-CHUNK", "etype": "order",
                         "source_doc_id": doc_a_id, "source_chunk_id": chunk_a_id,
                         "status": "published"})
        check("A doc + A chunk 正常创建", r.status_code == 201, r.text[:300])
        ent_id = r.json()["id"]
        r = c.get(f"/api/business-context?project_id={aid}&requirement=x", headers=qh)
        check("context 含水合 A 片段且无 B", r.status_code == 200 and
              "A-OWN-CHUNK-R21" in r.text and "B-SECRET-CHUNK-R21" not in r.text, r.text[:400])
        # 历史脏数据：直接把 A 实体指向 B chunk，读取仍不得跨项目水合。
        with SessionLocal() as db:
            ent = db.get(m.BusinessEntity, ent_id)
            ent.source_chunk_id = chunk_b_id
            db.commit()
        r = c.get(f"/api/business-context?project_id={aid}&requirement=x", headers=qh)
        check("历史 A 实体指向 B chunk 不泄露", r.status_code == 200 and
              "B-SECRET-CHUNK-R21" not in r.text, r.text[:400])

        print("== 并发批准原子认领 ==", flush=True)
        barrier = threading.Barrier(2)
        responses: list[tuple[int, int, str]] = []

        def approve(index: int) -> None:
            barrier.wait()
            resp = c.post(f"/api/chat/pending-actions/{action_id}/approve", headers=qh)
            responses.append((index, resp.status_code, resp.text[:500]))

        threads = [threading.Thread(target=approve, args=(i,)) for i in range(2)]
        for t in threads: t.start()
        for t in threads: t.join()
        payloads = [json.loads(x[2]) for x in responses if x[1] == 200]
        check("并发批准一个成功一个状态冲突",
              sum(1 for x in payloads if x.get("ok") is True) == 1 and
              sum(1 for x in payloads if x.get("error") == "bad_state") == 1,
              responses)
        with SessionLocal() as db:
            memories = db.query(m.ChatMemory).filter_by(topic="r21-concurrent").all()
            act = db.get(m.PendingAction, action_id)
            check("副作用只执行一次且动作 executed", len(memories) == 1 and act.status == "executed",
                  [(x.id, x.content) for x in memories])

        print("== 撤权后的聊天会话/动作 ==", flush=True)
        with SessionLocal() as db:
            db.query(m.ProjectMember).filter_by(project_id=aid, username="qa").delete()
            draft = m.PendingAction(user_id="qa", project_id=aid, tool_name="query_reports",
                                     args={}, status="draft")
            db.add(draft); db.commit(); draft_id = draft.id
        r = c.get(f"/api/chat/sessions/{session_id}", headers=qh)
        check("撤权后 GET 会话 404", r.status_code == 404 and "A-SECRET-CHAT" not in r.text, r.text[:200])
        r = c.delete(f"/api/chat/sessions/{session_id}", headers=qh)
        check("撤权后 DELETE 会话 404 且未删除", r.status_code == 404, r.status_code)
        with SessionLocal() as db:
            check("会话仍存在", db.get(m.ChatSession, session_id) is not None)
        r = c.get("/api/chat/pending-actions", headers=qh)
        check("撤权后 pending 列表不显示 A 动作", r.status_code == 200 and
              all(x["id"] != draft_id for x in r.json()), r.text[:300])
        r = c.post(f"/api/chat/pending-actions/{draft_id}/reject", headers=qh)
        check("撤权后 reject 404", r.status_code == 404, r.status_code)
        r = c.post(f"/api/chat/pending-actions/{draft_id}/approve", headers=qh)
        check("撤权后 approve 拒绝", r.status_code == 200 and r.json().get("error") == "forbidden", r.text)
        # 恢复成员后所有者仍可读取，证明对象未被误删且正常流程可用。
        with SessionLocal() as db:
            db.add(m.ProjectMember(project_id=aid, username="qa", member_role="editor")); db.commit()
        r = c.get(f"/api/chat/sessions/{session_id}", headers=qh)
        check("恢复成员后会话正常可读", r.status_code == 200 and
              "A-SECRET-CHAT-REPLY" in r.text, r.status_code)

    print(f"\nR21 REVIEW PASS: {CHECKS} checks")
    print(f"DB: {os.environ['DATABASE_URL']}")


if __name__ == "__main__":
    main()
