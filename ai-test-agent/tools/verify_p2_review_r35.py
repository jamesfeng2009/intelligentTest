"""R35 独立 Review 阻断项回归：mixed/CI 写策略、setup 漂移、报告权限、严格 ID。

全部通过真实 HTTP 路由 + 临时 SQLite/PostgreSQL DATABASE_URL 执行；外部请求只
发往本机 HTTP 接收器。浏览器边界用显式 fake UI，仅验证编排/授权，不冒充浏览器。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r35_"))
os.environ["DATABASE_URL"] = (os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or
                              os.environ.get("DATABASE_URL") or
                              f"sqlite:///{TMP}/review.db")
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ.pop("AI_TEST_ARTIFACTS", None)
sys.path.insert(0, str(ROOT))

import ci.runner as cr  # noqa: E402
import web.routers.ui_orch as uo  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from web import models as m  # noqa: E402
from web.app import app  # noqa: E402
from web.db import SessionLocal, init_db  # noqa: E402

PASS = 0
RECEIVED: list[dict] = []


def check(name: str, cond: bool, detail="") -> None:
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}", flush=True)


def must(response, code=200):
    if response.status_code != code:
        raise AssertionError(f"expected {code}, got {response.status_code}: {response.text[:1500]}")
    return response.json() if response.content else None


class Receiver(BaseHTTPRequestHandler):
    def _record(self):
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length)
        RECEIVED.append({"method": self.command, "path": self.path, "body": body[:300]})
        payload = b'{"ok":true,"token":"setup-extracted"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _record
    do_POST = _record
    do_PUT = _record
    do_PATCH = _record
    do_DELETE = _record

    def log_message(self, *args):
        pass


def approve_ui(client, headers, case_id):
    current = must(client.get(f"/api/ui-cases/{case_id}", headers=headers))
    return must(client.post(f"/api/ui-cases/{case_id}/review", headers=headers, json={
        "version": current["version"], "content_hash": current["content_hash"],
        "decision": "approved", "note": "R35 regression"}))


def make_project(client, headers, name):
    return must(client.post("/api/projects", headers=headers, json={"name": name}), 201)["id"]


def make_env(client, headers, project_id, base_url):
    return must(client.post("/api/api-environments", headers=headers, json={
        "project_id": project_id, "name": "local-test", "base_url": base_url,
        "environment_type": "test"}), 201)


def make_api(client, headers, project_id, env_id, path="/write", method="POST"):
    case = must(client.post("/api/api-cases", headers=headers, json={
        "project_id": project_id, "name": f"{method} {path}", "environment_id": env_id,
        "steps": [{"type": "request", "name": "request", "method": method,
                   "path": path, "body": {"x": "1"}}]}), 201)
    with SessionLocal() as db:
        row = db.get(m.ApiCase, case["id"])
        row.status = "enabled"
        db.commit()
    return case["id"]


def make_ui(client, headers, project_id, setup_ids=None):
    return must(client.post("/api/ui-cases", headers=headers, json={
        "project_id": project_id, "name": "ui-case", "api_setup_case_ids": setup_ids or [],
        "steps": [{"action": "goto", "params": {"url": "http://127.0.0.1:9"}}]}), 201)["id"]


def token_headers(client, headers, project_id):
    token = must(client.post("/api/ci/service-tokens", headers=headers, json={
        "project_id": project_id, "name": "r35-ci",
        "scopes": ["ci:trigger", "ci:read", "ci:report"]}), 201)["token"]
    return {"Authorization": "Bearer " + token}


def main():
    init_db()
    server = HTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    cr.schedule_run = lambda _id: None

    async def fake_ui(path, payload, timeout=150):
        # 仅替代浏览器边界；API setup、审批、授权、mixed 编排均为真实实现。
        return {"status": "success", "engine": "fake-ui-boundary",
                "steps": [{"name": "ui-boundary", "status": "passed"}]}

    original_post_ui = uo._post_ui
    uo._post_ui = fake_ui
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            login = must(client.post("/api/auth/login", json={
                "username": "admin", "password": "123456"}))
            headers = {"Authorization": "Bearer " + login["token"]}

            print("== 1. mixed 严格 ID、审批与写确认 ==")
            pid = make_project(client, headers, "r35-mixed")
            env = make_env(client, headers, pid, base_url)
            api_id = make_api(client, headers, pid, env["id"])
            ui_id = make_ui(client, headers, pid)
            suite_id = must(client.post("/api/ui-suites", headers=headers, json={
                "project_id": pid, "name": "unapproved", "case_ids": [ui_id]}), 201)["id"]
            for field, payload in (
                    ("api_case_id", {"api_case_id": "abc", "ui_suite_id": suite_id}),
                    ("ui_suite_id", {"api_case_id": api_id, "ui_suite_id": "abc"}),
                    ("float", {"api_case_id": 1.5, "ui_suite_id": suite_id}),
                    ("null", {"api_case_id": None, "ui_suite_id": suite_id})):
                before = len(RECEIVED)
                response = client.post("/api/mixed/suite", headers=headers,
                                       json={"project_id": pid, **payload})
                check(f"mixed {field} 是 4xx 且非 500/截断",
                      400 <= response.status_code < 500 and len(RECEIVED) == before,
                      response.text[:500])

            before = len(RECEIVED)
            denied = client.post("/api/mixed/suite", headers=headers, json={
                "project_id": pid, "api_case_id": api_id, "ui_suite_id": suite_id,
                "environment_id": env["id"]})
            check("未审批 UI 在 API 请求/AssetRun 前 409",
                  denied.status_code == 409 and
                  (denied.json().get("detail") or {}).get("code") == "ui_review_required" and
                  len(RECEIVED) == before, denied.text[:800])
            with SessionLocal() as db:
                check("审批拒绝前未创建 mixed AssetRun",
                      db.query(m.AssetRun).filter_by(target_type="mixed").count() == 0)

            approve_ui(client, headers, ui_id)
            before = len(RECEIVED)
            write_denied = client.post("/api/mixed/suite", headers=headers, json={
                "project_id": pid, "api_case_id": api_id, "ui_suite_id": suite_id,
                "environment_id": env["id"]})
            check("mixed 主 API 写操作未确认时 409 且零请求",
                  write_denied.status_code == 409 and
                  (write_denied.json().get("detail") or {}).get(
                      "code") == "write_scope_confirmation_required" and
                  len(RECEIVED) == before, write_denied.text[:800])

            invalid_env = client.post("/api/mixed/suite", headers=headers, json={
                "project_id": pid, "api_case_id": api_id, "ui_suite_id": suite_id,
                "environment_id": "not-an-id", "confirm_write_scope": True})
            check("非法 environment 在 AssetRun/请求前 400",
                  invalid_env.status_code == 400 and len(RECEIVED) == before,
                  invalid_env.text[:600])
            with SessionLocal() as db:
                check("运行参数预检失败未留下 running/任何 mixed AssetRun",
                      db.query(m.AssetRun).filter_by(target_type="mixed").count() == 0)

            confirmed = must(client.post("/api/mixed/suite", headers=headers, json={
                "project_id": pid, "api_case_id": api_id, "ui_suite_id": suite_id,
                "environment_id": env["id"], "confirm_write_scope": True}))
            check("审批+显式确认后 mixed 正向执行",
                  confirmed["gate_passed"] is True and confirmed["api_status"] == "passed" and
                  confirmed["ui_passed"] == 1 and len(RECEIVED) == before + 1,
                  json.dumps(confirmed, ensure_ascii=False)[:1200])

            # 主 API 成功并创建父 run 后，setup 失败必须收口父 run，且不启动 UI 边界。
            fail_api = make_api(client, headers, pid, env["id"], "/mixed-failing-setup", "GET")
            fail_ui = make_ui(client, headers, pid, [fail_api])
            approve_ui(client, headers, fail_ui)
            fail_suite = must(client.post("/api/ui-suites", headers=headers, json={
                "project_id": pid, "name": "setup-fails", "case_ids": [fail_ui]}), 201)["id"]
            import web.routers.api_core as api_core
            original_run_api = api_core.run_api_case
            calls = {"setup": 0, "ui": 0}

            def fail_setup(*args, **kwargs):
                calls["setup"] += 1
                return {"status": "failed", "execution_status": "failed", "variables": {}}

            async def counting_ui(*args, **kwargs):
                calls["ui"] += 1
                return await fake_ui(*args, **kwargs)

            api_core.run_api_case = fail_setup
            uo._post_ui = counting_ui
            try:
                setup_failed = client.post("/api/mixed/suite", headers=headers, json={
                    "project_id": pid, "api_case_id": api_id, "ui_suite_id": fail_suite,
                    "environment_id": env["id"], "confirm_write_scope": True})
            finally:
                api_core.run_api_case = original_run_api
                uo._post_ui = fake_ui
            check("mixed UI setup 失败返回 409 且 UI 未启动",
                  setup_failed.status_code == 409 and
                  (setup_failed.json().get("detail") or {}).get("code") == "ui_api_setup_failed"
                  and calls == {"setup": 1, "ui": 0}, f"{setup_failed.text[:500]} {calls}")
            with SessionLocal() as db:
                parent = db.query(m.AssetRun).filter_by(
                    target_type="mixed", target_id=fail_suite).order_by(m.AssetRun.id.desc()).first()
                check("setup 失败后父 AssetRun 已 blocked 收口",
                      parent is not None and parent.status == "blocked" and
                      parent.finished_at is not None and parent.blocked >= 1,
                      f"status={getattr(parent, 'status', None)} "
                      f"finished={getattr(parent, 'finished_at', None)}")

            print("== 2. UI setup 写确认不能被 CI 绕过 ==")
            setup_pid = make_project(client, headers, "r35-ci-setup-write")
            setup_env = make_env(client, headers, setup_pid, base_url)
            setup_api = make_api(client, headers, setup_pid, setup_env["id"], "/ci-setup-write")
            setup_ui = make_ui(client, headers, setup_pid, [setup_api])
            approve_ui(client, headers, setup_ui)
            ci_headers = token_headers(client, headers, setup_pid)
            before = len(RECEIVED)
            denied = client.post("/api/ci/trigger", headers=ci_headers, json={
                "project_id": setup_pid, "ui_case_ids": [setup_ui],
                "environment_id": setup_env["id"]})
            check("CI 未确认 setup 写操作返回 409",
                  denied.status_code == 409 and
                  (denied.json().get("detail") or {}).get(
                      "code") == "write_scope_confirmation_required", denied.text[:800])
            check("CI 写确认拒绝后接收器无请求", len(RECEIVED) == before)

            accepted = must(client.post("/api/ci/trigger", headers=ci_headers, json={
                "project_id": setup_pid, "ui_case_ids": [setup_ui],
                "environment_id": setup_env["id"], "confirm_write_scope": True}), 202)
            with SessionLocal() as db:
                cr.execute_ci_run(db, accepted["ci_run_id"], owner="r35-write-positive")
                ci_run = db.get(m.CiRun, accepted["ci_run_id"])
                ci_item = db.query(m.CiRunItem).filter_by(ci_run_id=ci_run.id).one()
            check("显式确认后 CI setup+UI 正向完成",
                  ci_item.status == "passed" and ci_run.status == "passed" and
                  any(x["path"] == "/ci-setup-write" for x in RECEIVED[before:]),
                  f"run={ci_run.status} item={ci_item.status} error={ci_item.error}")

            print("== 3. 排队后 setup 内容漂移必须阻断 ==")
            drift_pid = make_project(client, headers, "r35-ci-setup-drift")
            drift_env = make_env(client, headers, drift_pid, base_url)
            drift_api = make_api(client, headers, drift_pid, drift_env["id"], "/old", "GET")
            drift_ui = make_ui(client, headers, drift_pid, [drift_api])
            approve_ui(client, headers, drift_ui)
            drift_ci = token_headers(client, headers, drift_pid)
            queued = must(client.post("/api/ci/trigger", headers=drift_ci, json={
                "project_id": drift_pid, "ui_case_ids": [drift_ui],
                "environment_id": drift_env["id"]}), 202)
            with SessionLocal() as db:
                item = db.query(m.CiRunItem).filter_by(ci_run_id=queued["ci_run_id"]).one()
                old_fingerprint = item.content_fingerprint
            current = must(client.get(f"/api/api-cases/{drift_api}", headers=headers))
            edited = must(client.put(f"/api/api-cases/{drift_api}", headers=headers, json={
                "version": current["version"],
                "steps": [{"type": "request", "name": "changed", "method": "GET",
                           "path": "/new"}],
                "status": "enabled", "confirm_review": True, "reviewed_by": "admin"}))
            with SessionLocal() as db:
                ui_row = db.get(m.UiCase, drift_ui)
                new_fingerprint, _ = cr.target_content(
                    db, "ui_case", drift_ui, ui_row,
                    request_snapshot={"environment_id": drift_env["id"]})
            check("setup steps 改变即使 ID/hash 外字段不变也改变完整指纹",
                  old_fingerprint != new_fingerprint and bool(edited.get("content_hash")))
            before = len(RECEIVED)
            with SessionLocal() as db:
                cr.execute_ci_run(db, queued["ci_run_id"], owner="r35-drift")
                item = db.query(m.CiRunItem).filter_by(ci_run_id=queued["ci_run_id"]).one()
            item_result = item.result or {}
            check("漂移项 blocked 且 /new 未执行",
                  item.status == "blocked" and
                  (item.error == "target_content_changed_since_trigger" or
                   item_result.get("reason_code") == "target_content_changed") and
                  not any(x["path"] == "/new" for x in RECEIVED[before:]),
                  f"status={item.status} error={item.error} result={item_result}")

            print("== 4. 统一报告链接支持 CI Token 且隔离项目 ==")
            link_pid = make_project(client, headers, "r35-links")
            other_pid = make_project(client, headers, "r35-links-other")
            with SessionLocal() as db:
                asset = m.AssetRun(project_id=link_pid, target_type="api_case", target_id=1,
                                   status="passed", total=1, passed=1,
                                   gate={"passed": True, "exit_code": 0},
                                   steps=[{"name": "ok", "status": "passed"}])
                task = m.Task(project_id=link_pid, title="t", task_type="api", status="done",
                              result={"status": "passed", "total": 1, "passed": 1,
                                      "gate": {"passed": True, "exit_code": 0}})
                db.add_all([asset, task])
                db.commit()
                asset_id, task_id = asset.id, task.id
            link_ci = token_headers(client, headers, link_pid)
            other_ci = token_headers(client, headers, other_pid)
            for ref_type, ref_id in (("run", asset_id), ("task", task_id)):
                status = must(client.get(
                    f"/api/ci/unified-status?ref_type={ref_type}&ref_id={ref_id}",
                    headers=link_ci))
                url = status.get("report_url") or ""
                downloaded = client.get(url, headers=link_ci)
                check(f"{ref_type} 报告链接可由同一 CI Token 真实下载",
                      url.startswith("/api/ci/") and downloaded.status_code == 200 and
                      "<html" in downloaded.text.lower(), f"{url} {downloaded.status_code}")
                cross = client.get(url, headers=other_ci)
                check(f"{ref_type} 报告跨项目 Token 被拒绝且不泄露内容",
                      cross.status_code == 404 and "运行报告 #" not in cross.text,
                      f"{cross.status_code} {cross.text[:200]}")
                no_scope = {"Authorization": "Bearer " + must(client.post(
                    "/api/ci/service-tokens", headers=headers, json={
                        "project_id": link_pid, "name": "read-only",
                        "scopes": ["ci:read"]}), 201)["token"]}
                forbidden = client.get(url, headers=no_scope)
                check(f"{ref_type} 报告要求 ci:report 权限", forbidden.status_code == 403,
                      str(forbidden.status_code))

            print("== 5. 写扫描不误伤请求体/断言，也不漏 IF 内写节点 ==")
            with SessionLocal() as db:
                readonly = m.ApiCase(project_id=setup_pid, name="body-method-readonly", steps=[{
                    "type": "request", "method": "GET", "path": "/readonly",
                    "body": {"method": "POST"},
                    "assertions": [{"type": "body_json", "path": "$.method",
                                    "expected": "DELETE"}]}])
                nested_write = m.ApiCase(project_id=setup_pid, name="if-delete", steps=[{
                    "type": "if", "condition": "True",
                    "then": [{"type": "request", "method": "DELETE", "path": "/nested"}]}])
                db.add_all([readonly, nested_write])
                db.commit()
                check("请求体/断言中的 method 不被当成写操作",
                      cr._api_case_has_write(db, readonly) is False)
                check("IF then 内真实 DELETE 必须要求写确认",
                      cr._api_case_has_write(db, nested_write) is True)
    finally:
        uo._post_ui = original_post_ui
        server.shutdown()
        server.server_close()
    print(f"\nP2 REVIEW R35 VERIFY: {PASS} passed, 0 failed")
    print(f"DATABASE: {os.environ['DATABASE_URL']}")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
