"""P1 第十一轮 Review：嵌套 JUnit、WS error 预算、IF/wait/loop/WS 异常。"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p1_review_r11_"))
os.environ["DATABASE_URL"] = f"sqlite:///{TMP / 'review.db'}"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import init_db  # noqa: E402

PASS = 0
SECRET = "R11-NODE-EXPRESSION-SECRET-77291"


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}", flush=True)


def must(r, code=200):
    if r.status_code != code:
        raise AssertionError(f"{r.status_code} {r.text[:1000]}")
    return r.json() if r.content else None


def wait_ci(c, h, rid):
    for _ in range(160):
        d = must(c.get(f"/api/ci/runs/{rid}", headers=h))
        if d["status"] not in ("queued", "running"):
            return d
        time.sleep(0.05)
    raise AssertionError("CI timeout")


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    return port


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"ok":true}'
        self.send_response(200); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    init_db()
    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        _main(server, base)
    finally:
        server.shutdown(); server.server_close()


def _main(server, base):
    with TestClient(app) as c:
        login = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}))
        h = {"Authorization": "Bearer " + login["token"]}
        pid = must(c.post("/api/projects", headers=h, json={"name": "review-r11"}), 201)["id"]
        env = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "env", "base_url": base}), 201)
        tok = must(c.post("/api/ci/service-tokens", headers=h, json={
            "project_id": pid, "name": "ci",
            "scopes": ["ci:trigger", "ci:read", "ci:report"]}), 201)["token"]
        ch = {"Authorization": "Bearer " + tok}

        def create(name, steps, base_url=None):
            payload = {"project_id": pid, "name": name, "environment_id": env["id"],
                       "status": "enabled", "reviewed_by": "qa", "steps": steps}
            if base_url:
                payload["base_url"] = base_url
            return must(c.post("/api/api-cases", headers=h, json=payload), 201)

        def trigger(case, gate=None):
            body = {"project_id": pid, "case_ids": [case["id"]],
                    "confirm_write_scope": True}
            if gate is not None:
                body["gate"] = gate
            return wait_ci(c, ch, must(c.post("/api/ci/trigger", headers=ch, json=body), 202)["ci_run_id"])

        print("== IF children 失败进入 JUnit ==")
        if_case = create("if-child-failure", [{
            "type": "if", "name": "IF-分支", "condition": "True",
            "then": [{"type": "request", "name": "child-request", "method": "GET",
                      "path": "/ok", "assertions": [
                          {"target": "response_body", "path": "$.ok",
                           "comparator": "equals", "expected": False}]}],
        }])
        ci = trigger(if_case)
        check("CI failed/exit1 且有失败", ci["status"] == "failed" and ci["failed"] == 1,
              {"status": ci["status"], "failed": ci["failed"], "gate": ci["gate"]})
        jr = c.get(f"/api/ci/runs/{ci['id']}/junit", headers=ch)
        root = ET.fromstring(jr.text)
        suite = root.find("testsuite") if root.tag != "testsuite" else root
        names = [x.attrib.get("name", "") for x in root.findall(".//testcase")]
        check("JUnit 展开 child-request 且 failures>=1/有 failure 节点",
              "child-request" in " ".join(names) and
              int(suite.attrib.get("failures", 0)) >= 1 and
              len(root.findall(".//failure")) >= 1,
              {"names": names, "xml": jr.text[:1800]})

        print("== WS 连接拒绝不可被 failed 预算放行 ==")
        ws_case = create("ws-connection-error", [{
            "type": "request", "name": "ws-connect", "protocol": "ws",
            "path": f"ws://127.0.0.1:{free_port()}/socket",
        }])
        ci_ws = trigger(ws_case, {"min_pass_rate": 0, "max_failed": 1})
        check("WS connection error 为 error/exit2，CI error，而非 passed/0",
              ci_ws["status"] == "error" and ci_ws["exit_code"] == 2 and
              ci_ws["error"] >= 1 and ci_ws["failed"] == 0,
              {"status": ci_ws["status"], "exit": ci_ws["exit_code"],
               "error": ci_ws["error"], "failed": ci_ws["failed"], "gate": ci_ws["gate"]})

        print("== IF/wait/loop/WS pre 异常结构化且不泄密 ==")
        variants = {
            "if": [{"type": "if", "name": "bad-if",
                    "condition": f"int('{SECRET}')", "then": []}],
            "wait": [{"type": "wait", "name": "bad-wait",
                      "ms": f"int('{SECRET}')"}],
            "loop": [{"type": "loop", "name": "bad-loop",
                      "count": f"int('{SECRET}')", "body": []}],
            "ws": [{"type": "request", "name": "bad-ws-pre", "protocol": "ws",
                    "path": "ws://127.0.0.1:9/ws",
                    "pre_script": f"int('{SECRET}')"}],
        }
        for kind, steps in variants.items():
            case = create(f"error-{kind}", steps)
            r = c.post(f"/api/api-cases/{case['id']}/run", headers=h,
                       json={"environment_id": env["id"]})
            body = must(r, 200)
            check(f"{kind} 异常返回结构化 failed/error 而非 500，且响应无秘密",
                  body.get("status") in ("failed", "error", "blocked") and
                  SECRET not in json.dumps(body, ensure_ascii=False),
                  f"{r.status_code} {json.dumps(body, ensure_ascii=False)[:1200]}")
            ci_bad = trigger(case)
            raw = json.dumps(ci_bad, ensure_ascii=False)
            jr_bad = c.get(f"/api/ci/runs/{ci_bad['id']}/junit", headers=ch)
            check(f"{kind} CI 详情/JUnit 无秘密且批次非 passed",
                  ci_bad["status"] != "passed" and SECRET not in raw and
                  SECRET not in jr_bad.text,
                  {"status": ci_bad["status"], "raw": raw[:1000], "junit": jr_bad.text[:1000]})

    print(f"\nP1 REVIEW R11 VERIFY: {PASS} passed, 0 failed")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
