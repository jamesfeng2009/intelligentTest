"""P1 第六轮独立 Review 反例回归：共享/脚本秘密、PR 空值、短归档列。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p1_review_r6_"))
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
EXTRACT = "SHARED-EXTRACT-91827"
SCRIPT_TOKEN = "SCRIPT-GENERATED-TOKEN-7734"
SCRIPT_LOG = "SCRIPT-LOG-SECRET-5510"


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


class _Handler(BaseHTTPRequestHandler):
    seen = []

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        type(self).seen.append(self.path)
        self._json({"ticket": EXTRACT, "other": "BODY-EXTRACT-OTHER"})

    def do_GET(self):
        type(self).seen.append(self.path)
        self._json({"ok": True})

    def log_message(self, *args):
        pass


def assert_run_masked(run_id, label):
    db = SessionLocal()
    row = db.get(m.AssetRun, run_id)
    raw = json.dumps({"steps": row.steps, "context": row.context, "gate": row.gate,
                      "summary": row.summary}, ensure_ascii=False)
    db.close()
    detail = None
    for secret in (EXTRACT, SCRIPT_TOKEN, SCRIPT_LOG):
        check(f"{label} ORM 不含 {secret[:18]}", secret not in raw, raw[:1400])
    return raw


def migration_probe(name, ddl, rows, expect_success):
    path = TMP / name
    con = sqlite3.connect(path)
    con.execute(ddl)
    con.executemany("INSERT INTO schedule_runs(id,schedule_id,dedupe_key,run_id,task_id) "
                    "VALUES(?,?,?,?,?)", rows)
    con.commit(); con.close()
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{path}",
           "AI_TEST_DISABLE_SCHEDULER": "1"}
    proc = subprocess.run([sys.executable, "-c", "from web.db import init_db; init_db()"],
                          cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)
    if expect_success:
        check(f"{name}: 合法 VARCHAR(32) 可完成归档", proc.returncode == 0, proc.stderr[-1200:])
        raw = sqlite3.connect(path)
        actual = raw.execute("SELECT id,dedupe_key,run_id,task_id FROM schedule_runs ORDER BY id").fetchall()
        indexes = raw.execute("PRAGMA index_list('schedule_runs')").fetchall()
        raw.close()
        check(f"{name}: 历史行/关联保留且唯一索引建立",
              len(actual) == len(rows) and len({r[1] for r in actual}) == len(rows) and
              all(len(r[1]) <= 32 for r in actual) and
              any("uq_schedule_run_dedupe" in str(x) for x in indexes), actual)
    else:
        check(f"{name}: VARCHAR(1) 明确拒绝而非数据库截断/500",
              proc.returncode != 0 and "请先扩宽" in proc.stderr, proc.stderr[-1200:])


def main():
    init_db()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with TestClient(app) as c:
            token = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}))["token"]
            h = {"Authorization": "Bearer " + token}
            pid = must(c.post("/api/projects", headers=h, json={"name": "review-r6"}), 201)["id"]
            env = must(c.post("/api/api-environments", headers=h, json={
                "project_id": pid, "name": "env", "base_url": base}), 201)

            print("== 套件跨用例共享提取值 ==")
            first = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "extract-first", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "steps": [{"type": "request", "method": "POST", "path": "/login",
                           "extractors": [{"name": "ticket", "from": "body", "path": "$.ticket"}]}]}), 201)
            second = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "use-shared", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "steps": [{"type": "request", "method": "GET",
                           "path": "/use/{{ticket}}"}]}), 201)
            suite = must(c.post("/api/api-suites", headers=h, json={
                "project_id": pid, "name": "shared-suite", "environment_id": env["id"],
                "status": "enabled", "case_ids": [first["id"], second["id"]]}), 201)
            result = must(c.post(f"/api/api-suites/{suite['id']}/run", headers=h, json={
                "environment_id": env["id"]}), 200)
            child_ids = [x["run_id"] for x in result.get("cases") or [] if x.get("run_id")]
            check("套件执行产生父子 AssetRun", len(child_ids) == 2 and result.get("run_id"), result)
            for rid in child_ids + [result["run_id"]]:
                assert_run_masked(rid, f"suite-run-{rid}")
            check("第二请求实际使用共享提取值",
                  any(f"/use/{EXTRACT}" in x for x in _Handler.seen), _Handler.seen)

            print("== pre/post 脚本生成值、响应 variables/logs ==")
            script_case = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "script-secrets", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "pre_script": f"set_variable('renamed_script', '{SCRIPT_TOKEN}')",
                "post_script": f"log('{SCRIPT_LOG}')",
                "steps": [{"type": "request", "method": "GET",
                           "path": "/script/{{renamed_script}}"}]}), 201)
            single = must(c.post(f"/api/api-cases/{script_case['id']}/run", headers=h, json={
                "environment_id": env["id"]}), 200)
            raw_response = json.dumps(single, ensure_ascii=False)
            check("单次执行响应 variables/logs/steps 不含脚本秘密",
                  SCRIPT_TOKEN not in raw_response and SCRIPT_LOG not in raw_response and
                  "********" in raw_response, raw_response[:1600])
            assert_run_masked(single["run_id"], "single-script")
            check("脚本生成值仍用于真实请求",
                  any(f"/script/{SCRIPT_TOKEN}" in x for x in _Handler.seen), _Handler.seen)

            print("== 空 PR 号与幂等规范化 ==")
            canonical = runner.canonical_request
            variants = [{"project_id": pid, "case_ids": [first["id"]]},
                        {"project_id": pid, "case_ids": [first["id"]], "pr_number": None},
                        {"project_id": pid, "case_ids": [first["id"]], "pr_number": ""}]
            hashes = {runner.request_hash(x) for x in variants}
            check("省略/null/空串 pr_number 幂等 hash 一致", len(hashes) == 1, hashes)
            ci_token = must(c.post("/api/ci/service-tokens", headers=h,
                                    json={"project_id": pid, "name": "r6-ci"}), 201)["token"]
            cih = {"Authorization": "Bearer " + ci_token}
            for pr in ("", None):
                r = c.post("/api/ci/trigger", headers=cih, json={
                    "project_id": pid, "case_ids": [second["id"]], "pr_number": pr,
                    "idempotency_key": f"empty-pr-{pr!r}"})
                check(f"pr_number={pr!r} 正常受理而非 ORM/DB 500",
                      r.status_code == 202, f"{r.status_code} {r.text[:500]}")
                if r.status_code == 202:
                    rid = r.json()["ci_run_id"]
                    db = SessionLocal(); row = db.get(m.CiRun, rid)
                    check(f"pr_number={pr!r} 落库为 NULL", row.pr_number is None, row.pr_number)
                    db.close()
    finally:
        server.shutdown(); server.server_close()

    print("== 归档列真实长度 ==")
    ddl32 = ("CREATE TABLE schedule_runs (id INTEGER PRIMARY KEY, schedule_id INTEGER, "
             "dedupe_key VARCHAR(32), run_id INTEGER, task_id INTEGER)")
    migration_probe("archive32.db", ddl32,
                    [(1, 7, "same", 11, 22), (2, 7, "same", 42, 99),
                     (3, 7, "same", 55, 66), (4, 8, "other", 1, 2)], True)
    ddl1 = ddl32.replace("VARCHAR(32)", "VARCHAR(1)")
    migration_probe("archive1.db", ddl1,
                    [(1, 7, "x", 11, 22), (2, 7, "x", 42, 99)], False)

    print(f"\nP1 REVIEW R6 VERIFY: {PASS} passed, 0 failed")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
