"""P1 第九轮 Review：协议状态不可脱敏；脚本异常结构化且不泄密。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p1_review_r9_"))
os.environ["DATABASE_URL"] = f"sqlite:///{TMP / 'review.db'}"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import init_db, SessionLocal  # noqa: E402
from web import models as m  # noqa: E402

PASS = 0
SCRIPT_SECRET = "R9-SCRIPT-EXCEPTION-SECRET-9137"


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


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = b'{"ticket":"failed"}'
        self.send_response(200); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        body = b'{"ok":true}'
        self.send_response(200); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def log_message(self, *args):
        pass


def wait_ci(c, headers, run_id):
    for _ in range(160):
        data = must(c.get(f"/api/ci/runs/{run_id}", headers=headers))
        if data["status"] not in ("queued", "running"):
            return data
        time.sleep(0.05)
    raise AssertionError("CI timeout")


def raw_asset(run_id):
    db = SessionLocal(); row = db.get(m.AssetRun, run_id)
    raw = json.dumps({"steps": row.steps, "context": row.context, "gate": row.gate,
                      "summary": row.summary}, ensure_ascii=False)
    db.close()
    return raw


def main():
    init_db()
    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with TestClient(app) as c:
            login = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}))
            h = {"Authorization": "Bearer " + login["token"]}
            pid = must(c.post("/api/projects", headers=h, json={"name": "review-r9"}), 201)["id"]
            env = must(c.post("/api/api-environments", headers=h, json={
                "project_id": pid, "name": "env", "base_url": base}), 201)
            tok = must(c.post("/api/ci/service-tokens", headers=h, json={
                "project_id": pid, "name": "ci",
                "scopes": ["ci:trigger", "ci:read", "ci:report"]}), 201)["token"]
            ch = {"Authorization": "Bearer " + tok}

            print("== 提取值 failed 不得改写 step.status / JUnit ==")
            case = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "failed-enum-secret", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "steps": [
                    {"type": "request", "method": "POST", "path": "/login",
                     "extractors": [{"name": "ticket", "from": "body", "path": "$.ticket"}]},
                    {"type": "request", "method": "GET", "path": "/check",
                     "assertions": [{"target": "response_body", "path": "$.ok",
                                     "comparator": "equals", "expected": False}]},
                ]}), 201)
            triggered = must(c.post("/api/ci/trigger", headers=ch, json={
                "project_id": pid, "case_ids": [case["id"]],
                "confirm_write_scope": True}), 202)
            ci = wait_ci(c, ch, triggered["ci_run_id"])
            check("CI 总状态 failed/exit 1，失败计数未丢",
                  ci["status"] == "failed" and ci["exit_code"] == 1 and ci["failed"] >= 1,
                  {"status": ci["status"], "exit": ci["exit_code"], "failed": ci["failed"]})
            asset_id = ci["targets"][0]["run_id"]
            db = SessionLocal(); asset = db.get(m.AssetRun, asset_id)
            statuses = [s.get("status") for s in (asset.steps or [])]
            db.close()
            check("ORM step.status 仍为 passed/failed，而不是 ********",
                  "passed" in statuses and "failed" in statuses and "********" not in statuses,
                  statuses)
            jr = c.get(f"/api/ci/runs/{triggered['ci_run_id']}/junit", headers=ch)
            check("JUnit 可下载", jr.status_code == 200, jr.text[:500])
            root = ET.fromstring(jr.text)
            suite = root.find("testsuite") if root.tag != "testsuite" else root
            failures = int(suite.attrib.get("failures", 0))
            errors = int(suite.attrib.get("errors", 0))
            failure_nodes = root.findall(".//failure")
            check("JUnit failures>=1 且有 failure 节点，未写成全通过",
                  failures >= 1 and len(failure_nodes) >= 1 and errors == 0,
                  {"failures": failures, "errors": errors, "xml": jr.text[:1800]})

            print("== 用例级 pre_script 异常 ==")
            pre = (f"set_variable('temporary', '{SCRIPT_SECRET}')\n"
                   "set_variable('temporary', None)\n"
                   f"int('{SCRIPT_SECRET}')")
            script_case = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "script-exception-secret", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa", "pre_script": pre,
                "steps": [{"type": "request", "method": "GET", "path": "/never"}]}), 201)
            r = c.post(f"/api/api-cases/{script_case['id']}/run", headers=h,
                       json={"environment_id": env["id"]})
            check("脚本运行错误返回结构化 200/failed，而非未捕获 500",
                  r.status_code == 200 and r.json().get("status") == "failed" and
                  r.json().get("failed") == 1, f"{r.status_code} {r.text[:1000]}")
            body = r.json()
            check("手动响应 error/steps/variables 不含异常秘密",
                  SCRIPT_SECRET not in json.dumps(body, ensure_ascii=False),
                  json.dumps(body, ensure_ascii=False)[:1600])
            check("AssetRun summary/steps/context 不含异常秘密",
                  SCRIPT_SECRET not in raw_asset(body["run_id"]), raw_asset(body["run_id"])[:1600])

            print("== 节点级 pre_script 异常 + CI/JUnit ==")
            node_case = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "node-script-exception", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "steps": [{"type": "request", "method": "GET", "path": "/never",
                           "pre_script": pre}]}), 201)
            trig2 = must(c.post("/api/ci/trigger", headers=ch, json={
                "project_id": pid, "case_ids": [node_case["id"]],
                "confirm_write_scope": True}), 202)
            ci2 = wait_ci(c, ch, trig2["ci_run_id"])
            raw_ci = json.dumps(ci2, ensure_ascii=False)
            check("CI 批次失败且 target/item error 不含秘密",
                  ci2["status"] == "failed" and SCRIPT_SECRET not in raw_ci,
                  raw_ci[:1800])
            jr2 = c.get(f"/api/ci/runs/{trig2['ci_run_id']}/junit", headers=ch)
            check("CI JUnit error/failure 文本不含秘密，且有用例失败",
                  jr2.status_code == 200 and SCRIPT_SECRET not in jr2.text and
                  ("<failure" in jr2.text or "<error" in jr2.text), jr2.text[:1800])
    finally:
        server.shutdown(); server.server_close()

    print(f"\nP1 REVIEW R9 VERIFY: {PASS} passed, 0 failed")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
