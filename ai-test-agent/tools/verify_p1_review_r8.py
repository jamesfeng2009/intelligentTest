"""P1 第八轮 Review 反例：父套件/清空值/短秘密/幂等前置校验/timeout。"""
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
TMP = Path(tempfile.mkdtemp(prefix="p1_review_r8_"))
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
PARENT_SECRET = "R8-NESTED-PARENT-SECRET-48271"
CLEARED_SECRET = "R8-CLEARED-AFTER-USE-62917"
SHORT_SECRET = "7q"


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

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        type(self).seen.append(self.path)
        body = json.dumps({"ticket": SHORT_SECRET}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        type(self).seen.append(self.path)
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def log_message(self, *args):
        pass


def raw_run(run_id):
    db = SessionLocal(); row = db.get(m.AssetRun, run_id)
    raw = json.dumps({"steps": row.steps, "context": row.context, "gate": row.gate,
                      "summary": row.summary}, ensure_ascii=False)
    db.close()
    return raw


def main():
    init_db()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with TestClient(app) as c:
            token = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}))["token"]
            h = {"Authorization": "Bearer " + token}
            pid = must(c.post("/api/projects", headers=h, json={"name": "review-r8"}), 201)["id"]
            env = must(c.post("/api/api-environments", headers=h, json={
                "project_id": pid, "name": "env", "base_url": base}), 201)
            ci_token = must(c.post("/api/ci/service-tokens", headers=h, json={
                "project_id": pid, "name": "ci", "scopes": ["ci:trigger", "ci:read", "ci:report"]}), 201)["token"]
            cih = {"Authorization": "Bearer " + ci_token}

            print("== 父套件嵌套秘密 + JUnit ==")
            from agents import api_flow
            original = api_flow.run_case
            calls = 0

            def mutate_first(case_obj, *args, **kwargs):
                nonlocal calls
                calls += 1
                pool = kwargs["variable_pool"]
                if calls == 1:
                    pool["config"]["renamed_handle"] = PARENT_SECRET
                return original(case_obj, *args, **kwargs)

            first = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "nested-parent-first", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "variables": {"config": {"renamed_handle": "initial"}},
                "steps": [{"type": "request", "method": "GET", "path": "/first"}]}), 201)
            second = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "nested-parent-second", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "steps": [{"type": "request", "method": "GET", "path": "/second"}]}), 201)
            suite = must(c.post("/api/api-suites", headers=h, json={
                "project_id": pid, "name": "parent-secret-suite", "environment_id": env["id"],
                "status": "enabled", "case_ids": [first["id"], second["id"]]}), 201)
            api_flow.run_case = mutate_first
            try:
                result = must(c.post(f"/api/api-suites/{suite['id']}/run", headers=h,
                                     json={"environment_id": env["id"]}), 200)
            finally:
                api_flow.run_case = original
            check("父套件同步响应不含嵌套秘密", PARENT_SECRET not in json.dumps(result),
                  json.dumps(result, ensure_ascii=False)[:1500])
            check("父套件 ORM steps/context 不含嵌套秘密",
                  PARENT_SECRET not in raw_run(result["run_id"]), raw_run(result["run_id"])[:1500])

            db = SessionLocal(); token_row = db.query(m.ServiceToken).filter_by(project_id=pid).first()
            ci_run = m.CiRun(project_id=pid, status="failed", requested_by=f"service-token:{token_row.id}",
                             trigger_snapshot={}, policy_snapshot={})
            db.add(ci_run); db.commit()
            db.add(m.CiRunItem(ci_run_id=ci_run.id, project_id=pid, target_type="api_suite",
                               target_id=suite["id"], target_name="suite", status="failed",
                               run_id=result["run_id"], result={"cases": result.get("cases") or [],
                                                               "gate": result.get("gate")}))
            db.commit(); ci_id = ci_run.id; db.close()
            junit = c.get(f"/api/ci/runs/{ci_id}/junit", headers=cih)
            check("父套件 CI JUnit 不含嵌套秘密",
                  junit.status_code == 200 and PARENT_SECRET not in junit.text, junit.text[:1500])

            print("== 生成后清空的值 ==")
            cleared = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "cleared-secret", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "steps": [
                    {"type": "request", "name": "generate", "method": "GET", "path": "/gen",
                     "pre_script": f"set_variable('temporary', '{CLEARED_SECRET}')"},
                    {"type": "request", "name": "use-and-clear", "method": "GET",
                     "path": "/use/{{temporary}}",
                     "post_script": "set_variable('temporary', None)"},
                ]}), 201)
            single = must(c.post(f"/api/api-cases/{cleared['id']}/run", headers=h,
                                 json={"environment_id": env["id"]}), 200)
            check("清空后的运行期秘密不在同步响应", CLEARED_SECRET not in json.dumps(single),
                  json.dumps(single, ensure_ascii=False)[:1500])
            check("清空后的运行期秘密不落 ORM", CLEARED_SECRET not in raw_run(single["run_id"]),
                  raw_run(single["run_id"])[:1500])
            check("清空之前真实请求使用了该值",
                  any(f"/use/{CLEARED_SECRET}" in x for x in _Handler.seen), _Handler.seen)

            print("== 短提取值 ==")
            short_case = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "short-secret", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "steps": [
                    {"type": "request", "method": "POST", "path": "/login",
                     "extractors": [{"name": "ticket", "from": "body", "path": "$.ticket"}]},
                    {"type": "request", "method": "GET", "path": "/short/{{ticket}}"},
                ]}), 201)
            short_run = must(c.post(f"/api/api-cases/{short_case['id']}/run", headers=h,
                                    json={"environment_id": env["id"]}), 200)
            check("2 字符提取值在响应/ORM URL 中也脱敏",
                  f"/short/{SHORT_SECRET}" not in json.dumps(short_run) and
                  f"/short/{SHORT_SECRET}" not in raw_run(short_run["run_id"]),
                  json.dumps(short_run, ensure_ascii=False)[:1200])
            check("短提取值仍用于真实请求", any(f"/short/{SHORT_SECRET}" in x for x in _Handler.seen))

            print("== 幂等前语义校验 ==")
            target = second
            idem = "r8-invalid-after-valid"
            first_r = c.post("/api/ci/trigger", headers=cih, json={
                "project_id": pid, "case_ids": [target["id"]], "idempotency_key": idem})
            check("正常同 key 首次 202", first_r.status_code == 202, first_r.text[:400])
            for gate in ([], False, 0):
                r = c.post("/api/ci/trigger", headers=cih, json={
                    "project_id": pid, "case_ids": [target["id"]], "idempotency_key": idem,
                    "gate": gate})
                check(f"同 key 非法 gate={gate!r} 返回 400 而非 409",
                      r.status_code == 400, f"{r.status_code} {r.text[:300]}")
            for payload, expected in (
                ({"case_ids": [999999]}, 404),
                ({"case_ids": [target["id"]], "environment_id": 999999}, 404),
                ({"case_ids": [target["id"]], "base_url": "file:///etc/passwd"}, 400),
            ):
                r = c.post("/api/ci/trigger", headers=cih,
                           json={"project_id": pid, "idempotency_key": idem, **payload})
                check(f"同 key 非法目标/环境/base_url 返回 4xx 而非 409 ({payload})",
                      r.status_code == expected, f"{r.status_code} {r.text[:300]}")

            print("== timeout 校验 ==")
            for value in (0, -1, "abc", [], True, 0.001):
                r = c.post("/api/ci/trigger", headers=cih, json={
                    "project_id": pid, "case_ids": [target["id"]], "timeout_seconds": value})
                check(f"timeout_seconds={value!r} 返回 400",
                      r.status_code == 400 and
                      r.json()["detail"]["code"] == "invalid_timeout_seconds",
                      f"{r.status_code} {r.text[:300]}")
            r = c.post("/api/ci/trigger", headers=cih, json={
                "project_id": pid, "case_ids": [target["id"]], "timeout_seconds": 1})
            check("timeout_seconds=1 合法受理", r.status_code == 202, r.text[:300])
    finally:
        server.shutdown(); server.server_close()

    print(f"\nP1 REVIEW R8 VERIFY: {PASS} passed, 0 failed")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
