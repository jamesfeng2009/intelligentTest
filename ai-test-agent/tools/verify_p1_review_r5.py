"""P1 第五轮独立 Review 反例回归：真实 HTTP 链路、迁移冲突与 CI 边界。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p1_review_r5_"))
DB_PATH = TMP / "review.db"
os.environ["DATABASE_URL"] = f"sqlite:///{DB_PATH}"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from web.app import app  # noqa: E402
from web.db import init_db, SessionLocal  # noqa: E402
from web import models as m  # noqa: E402
from ci import runner  # noqa: E402

PASS = 0


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}", flush=True)


def must(r, code=200):
    if r.status_code != code:
        raise AssertionError(f"{r.status_code} {r.text[:1200]}")
    return r.json() if r.content else None


class _LoginHandler(BaseHTTPRequestHandler):
    seen_urls = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        type(self).seen_urls.append(self.path)
        body = json.dumps({"ticket": "EXTRACTED-ACCESS-9271"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        type(self).seen_urls.append(self.path)
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    init_db()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LoginHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with TestClient(app) as c:
            token = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}))["token"]
            h = {"Authorization": "Bearer " + token}
            pid = must(c.post("/api/projects", headers=h, json={"name": "review-r5"}), 201)["id"]
            env = must(c.post("/api/api-environments", headers=h, json={
                "project_id": pid, "name": "env", "base_url": base}), 201)
            ci_token = must(c.post("/api/ci/service-tokens", headers=h,
                                   json={"project_id": pid, "name": "r5-ci",
                                         "scopes": ["ci:trigger", "ci:read", "ci:report"]}), 201)["token"]
            cih = {"Authorization": "Bearer " + ci_token}

            print("== 真实 HTTP：改名提取凭证不得进入证据/CI ==")
            case = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "login-extract", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "steps": [
                    {"type": "request", "name": "login", "method": "POST", "path": "/login",
                     "extractors": [{"name": "ticket", "from": "body", "path": "$.ticket"}]},
                    {"type": "request", "name": "use-ticket", "method": "GET",
                     "path": "/use/{{ticket}}",
                     "assertions": [{"target": "response_body", "path": "$.missing",
                                     "comparator": "exists", "expected": True}]},
                ]}), 201)
            evidence = must(c.post(f"/api/api-cases/{case['id']}/run", headers=h, json={
                "environment_id": env["id"], "defer_quality_gate": True}), 200)
            detail = must(c.get(f"/api/asset-runs/{evidence['run_id']}", headers=h), 200)
            raw_detail = json.dumps(detail, ensure_ascii=False)
            check("提取值被改名为 ticket 后，URL/actual/error/extracted 均不明文回显",
                  "EXTRACTED-ACCESS-9271" not in raw_detail and "********" in raw_detail,
                  raw_detail[:1600])
            check("后续请求确实使用了真实提取值（不是把掩码发出）",
                  any("/use/EXTRACTED-ACCESS-9271" in x for x in _LoginHandler.seen_urls),
                  _LoginHandler.seen_urls)
            run = SessionLocal()
            db_row = run.get(m.AssetRun, evidence["run_id"])
            raw_db = json.dumps({"steps": db_row.steps, "context": db_row.context,
                                 "gate": db_row.gate, "summary": db_row.summary}, ensure_ascii=False)
            run.close()
            check("AssetRun ORM 落库内容也不含提取凭证", "EXTRACTED-ACCESS-9271" not in raw_db)

            print("== CI feedback / pr_number / secret 引用超大 ID ==")
            huge = 10 ** 30
            for body in ({"ref_type": "ci", "ref_id": huge, "dry_run": True},
                         {"ref_type": "task", "ref_id": huge, "dry_run": True}):
                r = c.post("/api/ci/feedback", headers=cih, json=body)
                check(f"feedback {body['ref_type']} ref_id=10^30 返回 400 而非 500",
                      r.status_code == 400, f"{r.status_code} {r.text[:300]}")
            r = c.post("/api/ci/trigger", headers=cih, json={
                "project_id": pid, "case_ids": [case["id"]], "pr_number": huge})
            check("trigger pr_number=10^30 返回 400 而非 500",
                  r.status_code == 400, f"{r.status_code} {r.text[:300]}")
            r = c.post(f"/api/api-cases/{case['id']}/run", headers=h, json={
                "environment_id": env["id"],
                "variables": {"x": f"secret://pool/{huge}/token"}})
            check("secret://pool/10^30/token 返回 409/4xx 而非 500",
                  400 <= r.status_code < 500, f"{r.status_code} {r.text[:300]}")

            print("== 幂等 project_id 字符串规范化 ==")
            idem = "r5-project-normalize"
            first = c.post("/api/ci/trigger", headers=cih, json={
                "project_id": pid, "case_ids": [case["id"]], "idempotency_key": idem,
                "confirm_write_scope": True})
            check("首次 trigger 202", first.status_code == 202, first.text[:300])
            second = c.post("/api/ci/trigger", headers=cih, json={
                "project_id": str(pid), "case_ids": [str(case["id"])], "idempotency_key": idem,
                "confirm_write_scope": True})
            check("仅 project_id/case_id 的十进制表示变化仍视为同一合法请求",
                  second.status_code == 202 and second.json().get("replayed") is True,
                  f"{second.status_code} {second.text[:400]}")

        print("== fail-fast：普通 failed 也必须立即停止后续目标 ==")
        from ci import runner as ci_runner
        from web.db import SessionLocal as SL
        db = SL()
        p = db.query(m.Project).filter_by(name="review-r5").first()
        rows = db.query(m.ApiCase).filter_by(project_id=p.id).all()
        other = m.ApiCase(project_id=p.id, name="second", status="enabled", version=1,
                          review={"status": "approved", "reviewed_by": "qa"},
                          steps=[{"type": "request", "method": "GET", "path": "/second"}])
        db.add(other); db.commit()
        token_row = db.query(m.ServiceToken).filter_by(project_id=p.id).first()
        run_row = m.CiRun(project_id=p.id, status="queued", trigger_source="ci",
                          requested_by=f"service-token:{token_row.id}",
                          trigger_snapshot={"fail_fast": True}, policy_snapshot={})
        db.add(run_row); db.commit()
        for cid in (rows[0].id, other.id):
            db.add(m.CiRunItem(ci_run_id=run_row.id, project_id=p.id, target_type="api_case",
                               target_id=cid, target_name=str(cid), status="queued"))
        db.commit()
        calls = []
        real_execute = ci_runner._execute_item

        def fake_execute(db_, run_, item_, token_):
            calls.append(item_.target_id)
            if len(calls) == 1:
                return {"status": "failed", "execution_status": "failed", "total": 1,
                        "passed": 0, "failed": 1, "error": 0, "timeout": 0, "blocked": 0,
                        "skipped": 0, "cases": [{"case_id": item_.target_id, "status": "failed"}],
                        "gate": {"passed": False, "reason_code": "quality_gate_deferred_failure"}}
            raise AssertionError("fail-fast 后第二个目标不应执行")

        ci_runner._execute_item = fake_execute
        try:
            ci_runner.execute_ci_run(db, run_row.id)
        finally:
            ci_runner._execute_item = real_execute
        db.expire_all()
        items = db.query(m.CiRunItem).filter_by(ci_run_id=run_row.id).order_by(m.CiRunItem.id).all()
        check("只调用首个目标，第二项 blocked；批次 blocked/exit 2",
              len(calls) == 1 and items[1].status == "blocked" and
              run_row.status == "blocked" and run_row.gate.get("exit_code") == 2,
              {"calls": calls, "statuses": [x.status for x in items], "run": run_row.status,
               "gate": run_row.gate})
        db.close()
    finally:
        server.shutdown()
        server.server_close()

    print("== 归档键与已有遗留键冲突仍可迁移 ==")
    conflict_db = TMP / "archive-conflict.db"
    con = sqlite3.connect(conflict_db)
    con.execute("CREATE TABLE schedule_runs (id INTEGER PRIMARY KEY, schedule_id INTEGER, "
                "dedupe_key VARCHAR(128), run_id INTEGER, task_id INTEGER)")
    con.execute("INSERT INTO schedule_runs(id,schedule_id,dedupe_key,run_id,task_id) "
                "VALUES(1,7,'same',11,22),(2,7,'same',42,99),"
                "(3,8,'__legacy_dup__:2:same',77,88)")
    con.commit(); con.close()
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{conflict_db}",
           "AI_TEST_DISABLE_SCHEDULER": "1"}
    import subprocess
    code = "from web.db import init_db; init_db(); print('OK')"
    proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=180)
    check("预置 __legacy_dup__:2:same 占用键时 init_db 仍成功",
          proc.returncode == 0, proc.stderr[-1200:])
    raw = sqlite3.connect(conflict_db)
    rows = raw.execute("SELECT id,dedupe_key,run_id,task_id FROM schedule_runs ORDER BY id").fetchall()
    indexes = raw.execute("PRAGMA index_list('schedule_runs')").fetchall()
    raw.close()
    check("三行历史及关联全部保留，归档键唯一，唯一索引建立",
          len(rows) == 3 and rows[1][2:] == (42, 99) and rows[2][2:] == (77, 88) and
          len({x[1] for x in rows}) == 3 and
          any("uq_schedule_run_dedupe" in str(x) for x in indexes), rows)

    print(f"\nP1 REVIEW R5 VERIFY: {PASS} passed, 0 failed")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
