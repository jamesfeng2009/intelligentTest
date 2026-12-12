#!/usr/bin/env python3
"""R20 真实端到端回归：Hermes 授权、追溯水合、成员正常流程。

默认使用全新 SQLite；设置 AI_TEST_VERIFY_DATABASE_URL 可在全新 PostgreSQL 运行。
chat 使用确定性假 LLM（model=mock），HTTP 用例执行访问本机临时接收器。
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r20_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ["AI_TEST_STORAGE_DIR"] = str(TMP / "storage")
os.environ["AI_TEST_ARTIFACTS"] = str(TMP / "artifacts")
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m  # noqa: E402

CHECKS = 0
SEEN: list[dict] = []
BID = 0
AID = 0


def check(name: str, ok: bool, detail="") -> None:
    global CHECKS
    if not ok:
        raise AssertionError(f"{name}: {detail}")
    CHECKS += 1
    print(f"  ok - {name}", flush=True)


class Receiver(BaseHTTPRequestHandler):
    def do_GET(self):
        SEEN.append({"path": self.path, "secret": self.headers.get("X-B-SECRET", "")})
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class ToolCallLLM:
    model = "r20-mock"

    def __init__(self, *args, **kwargs):
        self.round = 0

    def chat_with_tools(self, messages, schemas):
        self.round += 1
        if self.round == 1:
            return {"content": "", "tool_calls": [{
                "id": "call_r20", "name": "run_suite",
                "arguments": {"target_type": "api_case", "target_id": BID}}]}
        return {"content": "done", "tool_calls": []}

    def chat_text(self, *args, **kwargs):
        return "mock summary"


def login(c: TestClient, username="qa") -> dict:
    r = c.post("/api/auth/login", json={"username": username, "password": "123456"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def wait_confirm(c: TestClient, token: str, sid: int) -> int:
    with c.websocket_connect(f"/api/chat/ws?token={token}&session_id={sid}") as ws:
        ws.send_json({"type": "user_message", "content": "run target"})
        while True:
            event = ws.receive_json()
            if event.get("type") == "confirm":
                return int(event["pending_id"])
            if event.get("type") in {"done", "error"}:
                raise AssertionError(f"未出现确认: {event}")


def main() -> None:
    global BID, AID
    server = HTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    import core.llm
    core.llm.create_llm = lambda *a, **k: ToolCallLLM()
    init_db()
    try:
        with SessionLocal() as db:
            a = m.Project(name="R20-A")
            b = m.Project(name="R20-B")
            db.add_all([a, b]); db.flush()
            db.add(m.ProjectMember(project_id=a.id, username="qa", member_role="editor"))
            env_a = m.ApiEnvironment(project_id=a.id, name="A-ENV",
                                     base_url=f"http://127.0.0.1:{port}",
                                     headers={"X-PROJECT": "A"})
            env_b = m.ApiEnvironment(project_id=b.id, name="B-ENV",
                                     base_url=f"http://127.0.0.1:{port}",
                                     headers={"X-B-SECRET": "B-SECRET"})
            db.add_all([env_a, env_b]); db.flush()
            case_a = m.ApiCase(project_id=a.id, name="A-CHAT", status="enabled",
                               environment_id=env_a.id,
                               steps=[{"name": "A", "type": "request", "method": "GET",
                                       "path": "/r20-a", "assertions": [
                                           {"target": "status_code", "comparator": "equals", "expected": 200}]}])
            case_b = m.ApiCase(project_id=b.id, name="B-CHAT", status="enabled",
                               environment_id=env_b.id,
                               steps=[{"name": "B", "type": "request", "method": "GET",
                                       "path": "/r20-b", "assertions": [
                                           {"target": "status_code", "comparator": "equals", "expected": 200}]}])
            req_b = m.RequirementItem(project_id=b.id, req_key="B-REQ", title="B-SECRET-TITLE",
                                      description="B-REQUIREMENT-DESCRIPTION")
            doc_b = m.KnowledgeDoc(project_id=b.id, name="B-SECRET-DOC", doc_type="prd", status="ready")
            db.add_all([case_a, case_b, req_b, doc_b]); db.flush()
            case_a.source = {"requirement_db_id": req_b.id, "requirement_id": "B-REQ"}
            db.commit()
            AID, BID = a.id, b.id
            aid, bid, case_a_id = a.id, b.id, case_a.id
            req_b_id, doc_b_id = req_b.id, doc_b.id

        with TestClient(app, raise_server_exceptions=False) as c:
            qh = login(c)
            print("== Hermes 跨项目与撤权 ==", flush=True)
            r = c.post("/api/chat/sessions", headers=qh,
                       json={"project_id": aid, "title": "R20"})
            check("创建 A 会话", r.status_code == 201, r.text)
            sid = r.json()["id"]
            pending = wait_confirm(c, qh["Authorization"].split()[1], sid)
            r = c.post(f"/api/chat/pending-actions/{pending}/approve", headers=qh)
            body = r.json()
            check("跨项目批准不执行", r.status_code == 200 and body.get("ok") is False and
                  body.get("result", {}).get("error") == "not_found", r.text[:400])
            check("B 环境未收到请求", not any(x["path"] == "/r20-b" for x in SEEN), SEEN)
            with SessionLocal() as db:
                check("跨项目动作 rejected 且无 run", db.get(m.PendingAction, pending).status == "rejected"
                      and db.query(m.AssetRun).count() == 0)

            with SessionLocal() as db:
                db.query(m.ProjectMember).filter_by(project_id=aid, username="qa").delete()
                action = m.PendingAction(user_id="qa", project_id=aid, tool_name="query_reports",
                                          args={"run_id": 0}, status="draft")
                db.add(action); db.commit(); revoked_id = action.id
            r = c.post(f"/api/chat/pending-actions/{revoked_id}/approve", headers=qh)
            check("撤权后旧草稿拒绝", r.status_code == 200 and r.json().get("error") == "forbidden", r.text)
            with SessionLocal() as db:
                check("撤权动作未执行且 rejected", db.get(m.PendingAction, revoked_id).status == "rejected")

            # 恢复成员，验证 A 项目真实执行，避免“全部拒绝”的假绿。
            with SessionLocal() as db:
                db.add(m.ProjectMember(project_id=aid, username="qa", member_role="editor")); db.commit()
            # 直接构造同项目待确认动作，走同一批准入口。
            with SessionLocal() as db:
                action = m.PendingAction(user_id="qa", project_id=aid, tool_name="run_suite",
                                         args={"target_type": "api_case", "target_id": case_a_id},
                                         status="draft")
                db.add(action); db.commit(); own_id = action.id
            r = c.post(f"/api/chat/pending-actions/{own_id}/approve", headers=qh)
            body = r.json()
            check("A 成员可执行本项目用例", r.status_code == 200 and body.get("ok") is True and
                  body.get("result", {}).get("passed") == 1, r.text[:500])
            check("A 请求真实到达本机接收器", any(x["path"] == "/r20-a" for x in SEEN), SEEN)
            with SessionLocal() as db:
                run = db.query(m.AssetRun).filter_by(project_id=aid).one()
                run_id = run.id
                check("run 归属 A", run.target_id == case_a_id and run.passed == 1)
            r = c.get(f"/api/asset-runs/{run_id}", headers=qh)
            check("成员可读取本项目 run", r.status_code == 200 and r.json()["project_id"] == aid, r.text)
            r = c.get(f"/api/asset-runs/{run_id}", headers=login(c, "developer"))
            check("非成员不能读取 A run", r.status_code == 404, r.status_code)

            print("== Hermes 工具参数不可越界 ==", flush=True)
            import asyncio
            from agents.hermes.tools import DEFAULT_REGISTRY
            with SessionLocal() as db:
                ctx = {"db": db, "user_id": "qa", "role": "editor",
                       "project_id": aid, "project_default": aid}
                result = asyncio.run(DEFAULT_REGISTRY.execute(
                    "query_project_info", {"project_id": bid}, ctx))
                check("LLM project_id 参数不能切换 B", result.get("error") == "no_project" and
                      "B-SECRET" not in str(result), result)
                result = asyncio.run(DEFAULT_REGISTRY.execute(
                    "query_reports", {"run_id": run_id, "project_id": bid}, ctx))
                check("报告拒绝冲突的 B 项目参数", result.get("error") == "forbidden", result)
                b_case_id = db.query(m.ApiCase).filter_by(project_id=bid).one().id
                result = asyncio.run(DEFAULT_REGISTRY.execute(
                    "review_testcase", {"cases_ref": str(b_case_id), "align_prd": False}, ctx))
                check("评审显式 B 用例不返回 B 内容", "B-CHAT" not in str(result), str(result)[:400])
                result = asyncio.run(DEFAULT_REGISTRY.execute(
                    "query_reports", {"run_id": 999999}, ctx))
                check("无效 run_id 仅回退本项目最新 run", result.get("run", {}).get("id") == run_id,
                      result)

            print("== 追溯跨项目水合 ==", flush=True)
            r = c.post(f"/api/trace/sync", headers=qh, json={"project_id": aid})
            check("A trace sync 成功", r.status_code == 200, r.text)
            r = c.get(f"/api/trace/cases/{case_a_id}", headers=qh)
            text = r.text
            check("case trace 不含 B 需求", r.status_code == 200 and "B-SECRET-TITLE" not in text and
                  "B-REQUIREMENT-DESCRIPTION" not in text, text[:500])
            r = c.get(f"/api/trace/matrix?project_id={aid}", headers=qh)
            check("matrix 不含 B 需求", r.status_code == 200 and "B-SECRET-TITLE" not in r.text and
                  str(req_b_id) not in {str(x.get("id")) for x in r.json().get("requirements", [])},
                  r.text[:500])
            r = c.post("/api/trace/requirements", headers=qh,
                       json={"project_id": aid, "req_key": "A-DOC", "source_doc_id": doc_b_id})
            check("需求不能绑定 B 文档", r.status_code == 404, r.status_code)

            print("== 成员正常流程与 500 修复 ==", flush=True)
            r = c.get(f"/api/evals/paths?project_id={aid}", headers=qh)
            check("evals paths 本项目 200", r.status_code == 200, r.text[:300])
            r = c.get(f"/api/metrics?project_id={aid}", headers=qh)
            check("metrics 本项目 200", r.status_code == 200, r.text[:300])
            r = c.post("/api/scripts/import", headers=qh,
                       json={"project_id": aid, "name": "NO-GOTO", "language": "python",
                             "content": "print(1)"})
            check("无 goto 脚本导入 201", r.status_code == 201 and r.json()["id"], r.text[:300])
            r = c.get(f"/api/trace/requirements?project_id={aid}", headers=qh)
            check("需求列表本项目 200", r.status_code == 200, r.text[:300])
            r = c.post("/api/trace/requirements", headers=qh,
                       json={"project_id": aid, "req_key": "A-REQ", "title": "A"})
            check("成员可维护本项目需求", r.status_code == 201, r.text[:300])
    finally:
        server.shutdown()
        server.server_close()
    print(f"\nR20 REVIEW PASS: {CHECKS} checks")
    print(f"DB: {os.environ['DATABASE_URL']}")


if __name__ == "__main__":
    main()
