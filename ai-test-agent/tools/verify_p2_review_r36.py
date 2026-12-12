"""R36 独立 Review 阻断回归：普通 UI setup 写确认、mixed 输入预检、API JUnit 身份。

真实 HTTP 路由 + 本机 HTTP 接收器；UI 浏览器边界使用显式 fake，仅隔离浏览器，
setup API 请求和授权/预检均走生产实现。
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r36_"))
os.environ["DATABASE_URL"] = (os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or
                              os.environ.get("DATABASE_URL") or
                              f"sqlite:///{TMP}/review.db")
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ.pop("AI_TEST_ARTIFACTS", None)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web import models as m  # noqa: E402
from web.app import app  # noqa: E402
from web.db import SessionLocal, init_db  # noqa: E402
from ci.reports import build_junit, test_rows_for_asset  # noqa: E402
import tools.verify_p2_review_r35 as base  # noqa: E402

PASS = 0


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}", flush=True)


def main():
    init_db()
    server = base.HTTPServer(("127.0.0.1", 0), base.Receiver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    base.cr.schedule_run = lambda _id: None

    async def fake_ui(path, payload, timeout=150):
        return {"status": "success", "engine": "fake-ui-boundary",
                "steps": [{"name": "ui-boundary", "status": "passed"}]}

    original_post_ui = base.uo._post_ui
    base.uo._post_ui = fake_ui
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            login = base.must(client.post("/api/auth/login", json={
                "username": "admin", "password": "123456"}))
            headers = {"Authorization": "Bearer " + login["token"]}

            print("== 1. 普通 UI case/suite setup 写确认 ==")
            pid = base.make_project(client, headers, "r36-direct-ui-write")
            env = base.make_env(client, headers, pid, base_url)
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                setup_id = base.make_api(client, headers, pid, env["id"],
                                         f"/direct-{method.lower()}", method)
                ui_id = base.make_ui(client, headers, pid, [setup_id])
                base.approve_ui(client, headers, ui_id)
                suite_id = base.must(client.post("/api/ui-suites", headers=headers, json={
                    "project_id": pid, "name": f"suite-{method}", "case_ids": [ui_id]}), 201)["id"]
                before = len(base.RECEIVED)
                case_response = client.post(f"/api/ui-cases/{ui_id}/run", headers=headers,
                                            json={"environment_id": env["id"]})
                suite_response = client.post(f"/api/ui-suites/{suite_id}/run", headers=headers,
                                             json={"environment_id": env["id"]})
                check(f"{method} 普通 UI case/suite 未确认均 409 且零请求",
                      case_response.status_code == 409 and
                      suite_response.status_code == 409 and
                      (case_response.json().get("detail") or {}).get(
                          "code") == "write_scope_confirmation_required" and
                      len(base.RECEIVED) == before,
                      f"case={case_response.status_code}:{case_response.text[:300]} "
                      f"suite={suite_response.status_code}:{suite_response.text[:300]} "
                      f"received={base.RECEIVED[before:]}")

            # 多 setup 必须在第一个 GET 前发现第二个 POST，不能产生部分副作用。
            get_setup = base.make_api(client, headers, pid, env["id"], "/must-not-run-first", "GET")
            post_setup = base.make_api(client, headers, pid, env["id"], "/second-write", "POST")
            multi_ui = base.make_ui(client, headers, pid, [get_setup, post_setup])
            base.approve_ui(client, headers, multi_ui)
            before = len(base.RECEIVED)
            multi = client.post(f"/api/ui-cases/{multi_ui}/run", headers=headers,
                                json={"environment_id": env["id"]})
            check("setup 列表在首个 GET 前整批预检",
                  multi.status_code == 409 and len(base.RECEIVED) == before,
                  f"{multi.status_code} {multi.text[:500]} recv={base.RECEIVED[before:]}")

            nested = base.must(client.post("/api/api-cases", headers=headers, json={
                "project_id": pid, "name": "nested-writes", "environment_id": env["id"],
                "steps": [
                    {"type": "if", "condition": "True",
                     "then": [{"type": "request", "method": "POST", "path": "/nested-if-then"}],
                     "else": [{"type": "request", "method": "PUT", "path": "/nested-if-else"}]},
                    {"type": "loop", "items": [1],
                     "body": [{"type": "request", "method": "PATCH", "path": "/nested-loop"}]},
                ]}), 201)["id"]
            with SessionLocal() as db:
                db.get(m.ApiCase, nested).status = "enabled"
                db.commit()
            nested_ui = base.make_ui(client, headers, pid, [nested])
            base.approve_ui(client, headers, nested_ui)
            before = len(base.RECEIVED)
            nested_denied = client.post(f"/api/ui-cases/{nested_ui}/run", headers=headers,
                                        json={"environment_id": env["id"]})
            check("IF then/else 与 LOOP body 写节点均不能绕过 UI 确认",
                  nested_denied.status_code == 409 and len(base.RECEIVED) == before,
                  f"{nested_denied.status_code} {nested_denied.text[:500]}")

            confirmed_setup = base.make_api(client, headers, pid, env["id"], "/direct-confirmed", "POST")
            confirmed_ui = base.make_ui(client, headers, pid, [confirmed_setup])
            base.approve_ui(client, headers, confirmed_ui)
            before = len(base.RECEIVED)
            confirmed = client.post(f"/api/ui-cases/{confirmed_ui}/run", headers=headers, json={
                "environment_id": env["id"], "confirm_write_scope": True})
            check("普通 UI 显式确认后 setup+UI 正向执行",
                  confirmed.status_code == 200 and confirmed.json().get("status") == "passed" and
                  any(x["path"] == "/direct-confirmed" for x in base.RECEIVED[before:]),
                  f"{confirmed.status_code} {confirmed.text[:700]}")

            print("== 2. mixed 非法类型必须在副作用前 400 ==")
            mixed_pid = base.make_project(client, headers, "r36-mixed-types")
            mixed_env = base.make_env(client, headers, mixed_pid, base_url)
            mixed_api = base.make_api(client, headers, mixed_pid, mixed_env["id"],
                                      "/mixed-invalid-side-effect", "POST")
            mixed_ui = base.make_ui(client, headers, mixed_pid)
            base.approve_ui(client, headers, mixed_ui)
            mixed_suite = base.must(client.post("/api/ui-suites", headers=headers, json={
                "project_id": mixed_pid, "name": "mixed-types", "case_ids": [mixed_ui]}), 201)["id"]
            invalid_fields = [
                ("ui_case_content_hashes", ["not", "an", "object"]),
                ("variables", []), ("variables", "abc"),
                ("base_url", 123), ("base_url", "file:///etc/passwd"),
                ("mappings", {}), ("api_content_hash", 123),
            ]
            for field, value in invalid_fields:
                before = len(base.RECEIVED)
                response = client.post("/api/mixed/suite", headers=headers, json={
                    "project_id": mixed_pid, "api_case_id": mixed_api,
                    "ui_suite_id": mixed_suite, "environment_id": mixed_env["id"],
                    "confirm_write_scope": True, field: value})
                with SessionLocal() as db:
                    runs = db.query(m.AssetRun).filter_by(
                        target_type="mixed", target_id=mixed_suite).count()
                check(f"mixed {field}={value!r} 4xx、零请求、零 run",
                      400 <= response.status_code < 500 and
                      len(base.RECEIVED) == before and runs == 0,
                      f"{response.status_code} {response.text[:400]} recv="
                      f"{base.RECEIVED[before:]} runs={runs}")

            print("== 3. API JUnit 保留 case 身份且失败不重复计数 ==")
            passed_asset = m.AssetRun(
                project_id=mixed_pid, target_type="api_suite", target_id=1,
                status="passed", total=1, passed=1,
                steps=[{"name": "request-step", "status": "passed"}],
                context={"case_summaries": [{
                    "case_id": mixed_api, "name": "api-critical", "status": "passed",
                    "run_id": 99, "ref_type": "api_case", "suite_item_id": 77,
                    "step_count": 1, "executed": True}]}, gate={"passed": True})
            item = m.CiRunItem(target_type="api_suite", target_id=1,
                               target_name="api-s", status="passed")
            rows = test_rows_for_asset(passed_asset, item)
            run = m.CiRun(project_id=mixed_pid, status="passed", gate={})
            root = ET.fromstring(build_junit(run, [item], {0: passed_asset}))
            names = [x.get("name") for x in root.iter("testcase")]
            check("通过 API 同时保留 case 汇总和请求叶子",
                  len(rows) == 2 and "api-critical" in names and "request-step" in names,
                  f"rows={rows} names={names}")

            failed_asset = m.AssetRun(
                project_id=mixed_pid, target_type="api_suite", target_id=1,
                status="failed", total=1, failed=1, blocked=1,
                steps=[{"name": "real-failed-request", "status": "failed", "error": "injected"}],
                context={"case_summaries": [
                    {"case_id": mixed_api, "name": "failed-case", "status": "failed",
                     "run_id": 100, "ref_type": "api_case", "suite_item_id": 81,
                     "step_count": 1, "executed": True},
                    {"case_id": mixed_api + 1, "name": "blocked-case", "status": "blocked",
                     "run_id": 101, "ref_type": "api_case", "suite_item_id": 82,
                     "step_count": 0, "error": "abort"}]}, gate={"passed": False})
            failed_rows = test_rows_for_asset(failed_asset, item)
            failed = [x for x in failed_rows if x.get("status") == "failed"]
            blocked = [x for x in failed_rows if x.get("status") == "blocked"]
            check("失败叶子继承唯一 case 身份且不重复生成失败行，blocked 仍保留",
                  len(failed) == 1 and failed[0].get("case_id") == mixed_api and
                  failed[0].get("case_name") == "failed-case" and len(blocked) == 1 and
                  blocked[0].get("case_id") == mixed_api + 1,
                  f"rows={failed_rows}")
    finally:
        base.uo._post_ui = original_post_ui
        server.shutdown()
        server.server_close()
    print(f"\nP2 REVIEW R36 VERIFY: {PASS} passed, 0 failed")
    print(f"DATABASE: {os.environ['DATABASE_URL']}")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
