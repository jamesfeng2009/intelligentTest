"""P1 第十轮 Review：脚本直接字面量、post 异常、计数与门禁、item.error。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p1_review_r10_"))
os.environ["DATABASE_URL"] = f"sqlite:///{TMP / 'review.db'}"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import init_db, SessionLocal  # noqa: E402
from web import models as m  # noqa: E402
from agents import api_flow  # noqa: E402

PASS = 0
DIRECT = "R10-DIRECT-PRE-LITERAL-99173"
POST = "R10-NODE-POST-SECRET-55281"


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
    def do_GET(self):
        body = b'{"ok":true}'
        self.send_response(200); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def log_message(self, *args):
        pass


def wait_ci(c, h, rid):
    for _ in range(160):
        d = must(c.get(f"/api/ci/runs/{rid}", headers=h))
        if d["status"] not in ("queued", "running"):
            return d
        time.sleep(0.05)
    raise AssertionError("CI timeout")


def raw_asset(rid):
    db = SessionLocal(); row = db.get(m.AssetRun, rid)
    raw = json.dumps({"steps": row.steps, "context": row.context, "summary": row.summary},
                     ensure_ascii=False)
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
            pid = must(c.post("/api/projects", headers=h, json={"name": "review-r10"}), 201)["id"]
            env = must(c.post("/api/api-environments", headers=h, json={
                "project_id": pid, "name": "env", "base_url": base}), 201)
            tok = must(c.post("/api/ci/service-tokens", headers=h, json={
                "project_id": pid, "name": "ci",
                "scopes": ["ci:trigger", "ci:read", "ci:report"]}), 201)["token"]
            ch = {"Authorization": "Bearer " + tok}

            print("== 直接字面量 pre_script 异常 ==")
            direct_case = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "direct-literal", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "pre_script": f"int('{DIRECT}')",
                "steps": [{"type": "request", "method": "GET", "path": "/never"}]}), 201)
            r = c.post(f"/api/api-cases/{direct_case['id']}/run", headers=h,
                       json={"environment_id": env["id"]})
            body = must(r, 200)
            check("直接字面量异常返回结构化 failed 且响应无明文",
                  body["status"] == "failed" and DIRECT not in json.dumps(body),
                  json.dumps(body, ensure_ascii=False)[:1400])
            check("AssetRun 异常 summary/steps 无直接字面量",
                  DIRECT not in raw_asset(body["run_id"]), raw_asset(body["run_id"])[:1400])

            print("== 节点 post_script 异常 + CI/JUnit/item.error ==")
            post_pre = (f"set_variable('temporary', '{POST}')\n"
                        "set_variable('temporary', None)\n"
                        f"int('{POST}')")
            post_case = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "node-post-error", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "steps": [{"type": "request", "method": "GET", "path": "/ok",
                           "post_script": post_pre}]}), 201)
            single = must(c.post(f"/api/api-cases/{post_case['id']}/run", headers=h,
                                 json={"environment_id": env["id"]}), 200)
            check("节点 post 异常响应/ORM/HTML 无秘密且状态 failed",
                  single["status"] == "failed" and POST not in json.dumps(single) and
                  POST not in raw_asset(single["run_id"]),
                  json.dumps(single, ensure_ascii=False)[:1400])
            html = c.get(f"/api/asset-runs/{single['run_id']}/report", headers=h)
            check("AssetRun HTML 无 post 异常秘密", POST not in html.text)
            trig = must(c.post("/api/ci/trigger", headers=ch, json={
                "project_id": pid, "case_ids": [post_case["id"]]}), 202)
            ci = wait_ci(c, ch, trig["ci_run_id"])
            raw_ci = json.dumps(ci, ensure_ascii=False)
            check("CI detail/result 无 post 秘密", POST not in raw_ci, raw_ci[:1600])
            target = ci["targets"][0]
            check("item/target.error 是脚本原因而非计数 '1'，且已脱敏",
                  "脚本" in (target.get("error") or "") and target.get("error") != "1" and
                  POST not in (target.get("error") or ""), target.get("error"))
            jr = c.get(f"/api/ci/runs/{trig['ci_run_id']}/junit", headers=ch)
            check("JUnit 无 post 秘密且保留失败",
                  jr.status_code == 200 and POST not in jr.text and "<failure" in jr.text,
                  jr.text[:1600])

            print("== pre_script 失败只计一次，预算门禁不被重复计数翻转 ==")
            count_case = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "count-once", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "steps": [
                    {"type": "request", "method": "GET", "path": "/ok"},
                    {"type": "request", "method": "GET", "path": "/bad-pre",
                     "pre_script": "int('not-number')"},
                    {"type": "request", "method": "GET", "path": "/skipped"},
                ]}), 201)
            trig2 = must(c.post("/api/ci/trigger", headers=ch, json={
                "project_id": pid, "case_ids": [count_case["id"]],
                "gate": {"min_pass_rate": 40, "max_failed": 1, "allow_skipped": True}}), 202)
            ci2 = wait_ci(c, ch, trig2["ci_run_id"])
            t2 = ci2["targets"][0]["result"]
            check("total=2/passed=1/failed=1/skipped=1，pass rate=50（非 total=3/failed=2）",
                  t2.get("total") == 2 and t2.get("passed") == 1 and
                  t2.get("failed") == 1 and t2.get("skipped") == 1 and
                  t2.get("passed_rate") == 50.0, t2)
            check("预算 min40/max_failed1/allow_skipped 下放行，exit 0",
                  ci2["status"] == "passed" and ci2["exit_code"] == 0 and
                  ci2["gate"]["decision"] == "passed",
                  {"status": ci2["status"], "exit": ci2["exit_code"], "gate": ci2["gate"]})

            print("== missing_variable blocked 只计一次 ==")
            case = {"id": 1, "name": "missing-once", "steps": [
                {"type": "request", "name": "ok", "method": "GET", "path": "/ok"},
                {"type": "request", "name": "missing", "method": "GET",
                 "path": "/missing/{{never_configured}}"},
                {"type": "request", "name": "skip", "method": "GET", "path": "/skip"},
            ]}
            calls = []

            def sender(req):
                calls.append(req["url"])
                return {"status_code": 200, "headers": {}, "body": "{}", "json": {}}

            ev = api_flow.run_case(case, env={"base_url": base}, variable_pool={},
                                   sender=sender, timeout_seconds=10)
            check("blocked=1/total=1（blocked 不计入 total）/skipped=1，且只发送首个请求",
                  ev["blocked"] == 1 and ev["total"] == 1 and ev["skipped"] == 1 and
                  len(calls) == 1,
                  {"blocked": ev["blocked"], "total": ev["total"],
                   "skipped": ev["skipped"], "calls": calls})
    finally:
        server.shutdown(); server.server_close()

    print(f"\nP1 REVIEW R10 VERIFY: {PASS} passed, 0 failed")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
