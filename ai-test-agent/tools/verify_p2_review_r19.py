#!/usr/bin/env python3
"""R19 对象授权回归：业务实体、脚本导入、Task repo、评测/Trace、MCP/WS。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r19_"))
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


def login(c: TestClient, user="qa") -> dict:
    r = c.post("/api/auth/login", json={"username": user, "password": "123456"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def project(db, name) -> m.Project:
    p = m.Project(name=name); db.add(p); db.flush()
    db.add(m.ProjectMember(project_id=p.id, username="admin", member_role="owner"))
    return p


def main() -> None:
    init_db()
    with TestClient(app) as c:
        ah, qh = login(c, "admin"), login(c)
        with SessionLocal() as db:
            a, b = project(db, "R19-A"), project(db, "R19-B")
            db.add(m.ProjectMember(project_id=a.id, username="qa", member_role="editor"))
            repo = m.Repository(project_id=b.id, name="B-repo")
            ent = m.BusinessEntity(project_id=b.id, name="B-ENTITY", etype="order",
                                   status="published")
            doc = m.KnowledgeDoc(project_id=b.id, name="b.md", doc_type="prd", status="ready")
            db.add_all([repo, ent, doc]); db.flush()
            task = m.Task(project_id=b.id, title="B-TASK", task_type="api", status="done",
                          result={"secret": "B-TASK-RESULT"})
            db.add(task); db.flush()
            rt = m.ReviewTask(task_id=task.id, kind="report", status="pending")
            ms = m.MetricSnapshot(project_id=b.id, name="B-METRIC", value=37.5, period="week")
            trace = m.TraceEntry(trace_id="B-TRACE", agent="x", step="read",
                                 input="B-INPUT", output="B-OUTPUT")
            db.add_all([rt, ms, trace]); db.commit()
            aid, bid, rid, eid, docid = a.id, b.id, repo.id, ent.id, doc.id
            tid, reviewid, traceid = task.id, rt.id, trace.trace_id

        print("== 业务实体全链 ==", flush=True)
        endpoints = [
            ("GET entities", f"/api/business-entities?project_id={bid}", "get", None),
            ("GET entity", f"/api/business-entities/{eid}", "get", None),
            ("GET lineage", f"/api/business-entities/{eid}/lineage", "get", None),
            ("GET context", f"/api/business-context?project_id={bid}&requirement=x", "get", None),
            ("POST review", f"/api/business-entities/{eid}/review", "post", {"decision": "deprecated"}),
            ("POST touch", f"/api/business-entities/{eid}/touch", "post", {"reason": "x"}),
        ]
        for name, url, method, body in endpoints:
            r = getattr(c, method)(url, headers=qh, json=body) if body is not None else getattr(c, method)(url, headers=qh)
            check(name + " 非成员拒绝", r.status_code == 404, r.status_code)
        r = c.post("/api/business-entities", headers=qh, json={"project_id": bid, "name": "x",
                                                       "etype": "order"})
        check("POST entity 不能写入 B", r.status_code == 404, r.status_code)
        r = c.post("/api/business-entities/extract", headers=qh, json={"project_id": bid, "doc_id": docid})
        check("POST extract 不能读取 B 文档/写入 B", r.status_code == 404, r.status_code)

        print("== 脚本导入与 Task repo ==", flush=True)
        script_body = {"project_id": bid, "name": "B-IMPORT", "language": "python",
                       "content": "print('x')", "source_format": "python"}
        r = c.post("/api/scripts/import", headers=qh, json=script_body)
        check("脚本不能导入 B", r.status_code == 404, r.status_code)
        r = c.post("/api/tasks", headers=qh, json={"project_id": aid, "repo_id": rid,
                                                    "title": "A-task-B-repo", "task_type": "api",
                                                    "requirement": "x"})
        check("Task 不能绑定 B repo", r.status_code == 404, r.status_code)
        r = c.post("/api/cases/batch", headers=qh, json={"project_id": aid, "repo_id": rid,
                                                         "case_type": "api", "cases": []})
        check("用例收编不能绑定 B repo", r.status_code == 404, r.status_code)

        print("== 评测/Trace/指标 ==", flush=True)
        r = c.get(f"/api/evals/reviews?status=pending", headers=qh)
        leaked = r.status_code == 200 and any(x.get("id") == reviewid for x in r.json())
        check("评测队列不显示 B 复核", not leaked, r.text[:200])
        r = c.post(f"/api/evals/reviews/{reviewid}", headers=qh,
                   json={"status": "approved", "feedback": "x"})
        check("评测复核不能改 B Task", r.status_code == 404, r.status_code)
        for url in (f"/api/evals/traces/{traceid}", f"/api/metrics?project_id={bid}",
                    f"/api/metrics/history?project_id={bid}",
                    f"/api/evals/paths?project_id={bid}"):
            r = c.get(url, headers=qh)
            check(url + " 非成员 404", r.status_code == 404, (r.status_code, r.text[:200]))
        r = c.get(f"/api/evals/paths?project_id={aid}", headers=qh)
        check("本项目 evals paths 正常 200", r.status_code == 200, r.text[:200])
        r = c.get(f"/api/metrics?project_id={aid}", headers=qh)
        check("本项目 metrics 正常 200", r.status_code == 200, r.text[:200])

        print("== MCP 与 chat WS ==", flush=True)
        r = c.post("/api/mcp/test-connection", json={"transport": "http",
                                                      "endpoint": "http://127.0.0.1:9/hook"})
        check("匿名 MCP 探测 401", r.status_code == 401, r.status_code)
        r = c.post("/api/mcp/test-connection", headers=qh,
                   json={"transport": "http", "endpoint": "http://127.0.0.1:9/hook"})
        check("非管理员不能探测 MCP", r.status_code == 403, r.status_code)
        r = c.post("/api/mcp/servers", headers=qh, json={"name": "x", "transport": "stdio",
                                                         "config": {"command": "true"}})
        check("非管理员不能创建全局 MCP", r.status_code == 403, r.status_code)

        with SessionLocal() as db:
            own = m.ChatSession(user_id="qa", project_id=aid, title="own", messages=[])
            other = m.ChatSession(user_id="admin", project_id=bid, title="other", messages=[])
            db.add_all([own, other]); db.commit(); otherid = other.id
        try:
            with c.websocket_connect(f"/api/chat/ws?token={qh['Authorization'][7:]}&session_id={otherid}") as ws:
                msg = ws.receive()
            closed = msg.get("type") == "websocket.close" and msg.get("code") == 4404
        except Exception:
            closed = True
        check("chat WS 不能使用他人会话", closed)

    print(f"P2 REVIEW R19 PASS: {CHECKS} checks")
    print("DB:", os.environ["DATABASE_URL"])


if __name__ == "__main__":
    main()
