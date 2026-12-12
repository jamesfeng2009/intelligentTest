"""R37 独立 Review 回归：mixed mapping 类型、UI run 收口、setup blocked JUnit。

仅使用临时数据库与 127.0.0.1 接收器。浏览器边界可用显式 fake/loopback 畸形
响应服务隔离；API setup、mixed 预检、授权、run 持久化和 JUnit 均走生产实现。
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r37_"))
os.environ["DATABASE_URL"] = (os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or
                              os.environ.get("DATABASE_URL") or
                              f"sqlite:///{TMP}/review.db")
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ.pop("AI_TEST_ARTIFACTS", None)
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from web import models as m  # noqa: E402
from web.app import app  # noqa: E402
from web.db import SessionLocal, init_db  # noqa: E402
import web.routers.ui_orch as uo  # noqa: E402
import web.routers.rootcause as rc  # noqa: E402
import ci.runner as cr  # noqa: E402
from ci.reports import build_junit, test_rows_for_asset  # noqa: E402
import tools.verify_p2_review_r35 as base  # noqa: E402

PASS = 0
RECEIVED: list[dict] = []


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}", flush=True)


class Receiver(BaseHTTPRequestHandler):
    fail_setup = False

    def _record(self):
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length)
        RECEIVED.append({"method": self.command, "path": self.path,
                         "body": body[:500].decode("utf8", "replace")})
        failed = self.fail_setup and self.path.startswith("/setup-fail")
        payload = b'{"ok":false}' if failed else b'{"ok":true,"token":"r37-token"}'
        self.send_response(500 if failed else 200)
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


class MalformedUI(BaseHTTPRequestHandler):
    calls = 0

    def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        self.rfile.read(length)
        type(self).calls += 1
        payload = b"[]"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


def make_api(client, headers, pid, env_id, name, steps=None, setup_steps=None):
    payload = {
        "project_id": pid, "name": name, "environment_id": env_id,
        "steps": steps if steps is not None else [
            {"type": "request", "name": "main", "method": "GET", "path": "/main",
             "assertions": [{"target": "status_code", "comparator": "equals",
                             "expected": 200}]}],
    }
    if setup_steps is not None:
        payload["setup_steps"] = setup_steps
    aid = base.must(client.post("/api/api-cases", headers=headers, json=payload), 201)["id"]
    with SessionLocal() as db:
        db.get(m.ApiCase, aid).status = "enabled"
        db.commit()
    return aid


def make_ui(client, headers, pid, setup_ids=None):
    uid = base.make_ui(client, headers, pid, setup_ids)
    base.approve_ui(client, headers, uid)
    return uid


def new_run_ids(target_type, target_id):
    with SessionLocal() as db:
        return {x.id for x in db.query(m.AssetRun).filter_by(
            target_type=target_type, target_id=target_id).all()}


def runs_since(target_type, target_id, before):
    with SessionLocal() as db:
        rows = db.query(m.AssetRun).filter_by(
            target_type=target_type, target_id=target_id).order_by(m.AssetRun.id).all()
        return [{"id": x.id, "status": x.status, "error": x.error,
                 "finished_at": x.finished_at, "summary": x.summary}
                for x in rows if x.id not in before]


def main():
    init_db()
    receiver = HTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=receiver.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{receiver.server_port}"
    cr.schedule_run = lambda _id: None

    async def fake_ui(path, payload, timeout=150):
        return {"status": "success", "engine": "fake-ui-boundary",
                "steps": [{"name": "ui-boundary", "status": "passed"}]}

    original_post_ui = uo._post_ui
    original_ingest = uo._ingest_evidence
    original_ui_url = uo.UI_SERVICE_URL
    uo._post_ui = fake_ui
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            login = base.must(client.post("/api/auth/login", json={
                "username": "admin", "password": "123456"}))
            headers = {"Authorization": "Bearer " + login["token"]}

            print("== 1. mixed mappings 非法嵌套类型不得先执行主 API ==")
            pid = base.make_project(client, headers, "r37-mixed-mappings")
            env = base.make_env(client, headers, pid, base_url)
            aid = make_api(client, headers, pid, env["id"], "mixed-main", [{
                "type": "request", "name": "main", "method": "POST",
                "path": "/mixed-main-side-effect",
                "extractors": [{"name": "token", "from": "body", "path": "token"}]}])
            uid = make_ui(client, headers, pid)
            sid = base.must(client.post("/api/ui-suites", headers=headers, json={
                "project_id": pid, "name": "mixed-suite", "case_ids": [uid]}), 201)["id"]
            invalid_mappings = [
                [{"from_api_var": ["token"], "to_ui_var": "x"}],
                [{"from_api_var": {"a": 1}, "to_ui_var": "x"}],
                [{"from_api_var": "token", "to_ui_var": []}],
                [{"from_api_var": "token", "to_ui_var": {"a": 1}}],
                [{"from_api_var": True, "to_ui_var": "x"}],
                [{"from_api_var": 1, "to_ui_var": "x"}],
                [{"from_api_var": "  ", "to_ui_var": "x"}],
                "not-a-list", [1], [None],
            ]
            for index, mappings in enumerate(invalid_mappings):
                before = len(RECEIVED)
                response = client.post("/api/mixed/suite", headers=headers, json={
                    "project_id": pid, "api_case_id": aid, "ui_suite_id": sid,
                    "environment_id": env["id"], "confirm_write_scope": True,
                    "mappings": mappings})
                with SessionLocal() as db:
                    count = db.query(m.AssetRun).filter_by(
                        target_type="mixed", target_id=sid).count()
                check(f"invalid mapping #{index} 4xx/零请求/零 mixed run",
                      400 <= response.status_code < 500 and len(RECEIVED) == before and count == 0,
                      f"http={response.status_code} body={response.text[:300]} "
                      f"recv={RECEIVED[before:]} runs={count}")

            for index, mapping in enumerate(invalid_mappings[:4]):
                try:
                    rc.build_injected_variables({"token": "t"}, mapping)
                except (TypeError, ValueError, HTTPException):
                    direct_ok = True
                except Exception:
                    direct_ok = False
                else:
                    direct_ok = False
                check(f"内部 mapping #{index} 同样拒绝哈希/容器变量名", direct_ok)

            before = len(RECEIVED)
            valid = client.post("/api/mixed/suite", headers=headers, json={
                "project_id": pid, "api_case_id": aid, "ui_suite_id": sid,
                "environment_id": env["id"], "confirm_write_scope": True,
                "mappings": [{"from_api_var": "token", "to_ui_var": "ui_token"}]})
            check("合法 mapping 正向执行且发生真实主 API 请求",
                  valid.status_code == 200 and
                  valid.json().get("status") in ("passed", "success") and
                  any(x["path"] == "/mixed-main-side-effect" for x in RECEIVED[before:]),
                  f"{valid.status_code} {valid.text[:700]} recv={RECEIVED[before:]}")

            print("== 2. UI 参数与异常不得留下永久 running ==")
            closure_pid = base.make_project(client, headers, "r37-ui-closure")
            closure_env = base.make_env(client, headers, closure_pid, base_url)
            bad_timeout_ui = make_ui(client, headers, closure_pid)
            before = new_run_ids("ui_case", bad_timeout_ui)
            ui_before = len(RECEIVED)
            response = client.post(f"/api/ui-cases/{bad_timeout_ui}/run", headers=headers,
                                   json={"environment_id": closure_env["id"],
                                         "timeout_seconds": "bad"})
            new_rows = runs_since("ui_case", bad_timeout_ui, before)
            check("case 非法 timeout 在建 run/浏览器前 400",
                  response.status_code == 400 and not new_rows and len(RECEIVED) == ui_before,
                  f"{response.status_code} {response.text[:300]} runs={new_rows}")

            bad_gate_ui = make_ui(client, headers, closure_pid)
            before = new_run_ids("ui_case", bad_gate_ui)
            response = client.post(f"/api/ui-cases/{bad_gate_ui}/run", headers=headers,
                                   json={"environment_id": closure_env["id"],
                                         "min_pass_rate": "bad"})
            new_rows = runs_since("ui_case", bad_gate_ui, before)
            check("case 非法 min_pass_rate 在建 run/浏览器前 400",
                  response.status_code == 400 and not new_rows,
                  f"{response.status_code} {response.text[:300]} runs={new_rows}")

            suite_ui = make_ui(client, headers, closure_pid)
            suite_id = base.must(client.post("/api/ui-suites", headers=headers, json={
                "project_id": closure_pid, "name": "closure-suite",
                "case_ids": [suite_ui]}), 201)["id"]
            parent_before = new_run_ids("ui_suite", suite_id)
            child_before = new_run_ids("ui_case", suite_ui)
            response = client.post(f"/api/ui-suites/{suite_id}/run", headers=headers,
                                   json={"environment_id": closure_env["id"],
                                         "timeout_seconds": "bad"})
            parents = runs_since("ui_suite", suite_id, parent_before)
            children = runs_since("ui_case", suite_ui, child_before)
            check("suite 非法 timeout 不创建孤儿父子 running",
                  response.status_code == 400 and not parents and not children,
                  f"{response.status_code} parents={parents} children={children}")

            # 真实 loopback HTTP 返回 200 []，验证生产 _post_ui 后的响应校验/收口。
            malformed = HTTPServer(("127.0.0.1", 0), MalformedUI)
            threading.Thread(target=malformed.serve_forever, daemon=True).start()
            uo._post_ui = original_post_ui
            uo.UI_SERVICE_URL = f"http://127.0.0.1:{malformed.server_port}"
            try:
                malformed_ui = make_ui(client, headers, closure_pid)
                before = new_run_ids("ui_case", malformed_ui)
                response = client.post(f"/api/ui-cases/{malformed_ui}/run", headers=headers,
                                       json={"environment_id": closure_env["id"]})
                rows = runs_since("ui_case", malformed_ui, before)
                check("真实 UI 200 []：结构化 error 且 case run 有 finished_at",
                      response.status_code == 200 and response.json().get("status") == "error" and
                      len(rows) == 1 and rows[0]["status"] == "error" and
                      rows[0]["finished_at"] is not None and rows[0]["error"] >= 1,
                      f"{response.status_code} {response.text[:600]} runs={rows}")

                malformed_suite_ui = make_ui(client, headers, closure_pid)
                malformed_sid = base.must(client.post("/api/ui-suites", headers=headers, json={
                    "project_id": closure_pid, "name": "malformed-suite",
                    "case_ids": [malformed_suite_ui]}), 201)["id"]
                pb = new_run_ids("ui_suite", malformed_sid)
                cb = new_run_ids("ui_case", malformed_suite_ui)
                response = client.post(f"/api/ui-suites/{malformed_sid}/run", headers=headers,
                                       json={"environment_id": closure_env["id"]})
                parents = runs_since("ui_suite", malformed_sid, pb)
                children = runs_since("ui_case", malformed_suite_ui, cb)
                check("suite UI 200 []：父子 run 均为终态且子级 error",
                      response.status_code == 200 and len(parents) == 1 and len(children) == 1 and
                      parents[0]["finished_at"] is not None and
                      children[0]["finished_at"] is not None and children[0]["error"] >= 1,
                      f"{response.status_code} {response.text[:500]} parents={parents} children={children}")
            finally:
                malformed.shutdown()
                malformed.server_close()
                uo.UI_SERVICE_URL = original_ui_url
                uo._post_ui = fake_ui

            # 结果处理阶段异常也必须由兜底 except 收口，且收口辅助函数不能二次异常。
            def explode_ingest(*args, **kwargs):
                raise RuntimeError("r37-result-processing-explosion")

            uo._ingest_evidence = explode_ingest
            try:
                broken_ui = make_ui(client, headers, closure_pid)
                before = new_run_ids("ui_case", broken_ui)
                response = client.post(f"/api/ui-cases/{broken_ui}/run", headers=headers,
                                       json={"environment_id": closure_env["id"]})
                rows = runs_since("ui_case", broken_ui, before)
                check("case 结果处理异常返回 500 但 run 已 error/finished",
                      response.status_code == 500 and len(rows) == 1 and
                      rows[0]["status"] == "error" and rows[0]["finished_at"] is not None,
                      f"{response.status_code} {response.text[:300]} runs={rows}")

                broken_suite_ui = make_ui(client, headers, closure_pid)
                broken_sid = base.must(client.post("/api/ui-suites", headers=headers, json={
                    "project_id": closure_pid, "name": "broken-result-suite",
                    "case_ids": [broken_suite_ui]}), 201)["id"]
                pb = new_run_ids("ui_suite", broken_sid)
                cb = new_run_ids("ui_case", broken_suite_ui)
                response = client.post(f"/api/ui-suites/{broken_sid}/run", headers=headers,
                                       json={"environment_id": closure_env["id"]})
                parents = runs_since("ui_suite", broken_sid, pb)
                children = runs_since("ui_case", broken_suite_ui, cb)
                check("suite 结果处理异常父子 run 均 error/finished",
                      response.status_code == 500 and len(parents) == 1 and len(children) == 1 and
                      all(x["status"] == "error" and x["finished_at"] is not None
                          for x in parents + children),
                      f"{response.status_code} parents={parents} children={children}")
            finally:
                uo._ingest_evidence = original_ingest

            auth_aid = make_api(client, headers, closure_pid, closure_env["id"], "auth-login", [{
                "type": "request", "name": "login", "method": "POST",
                "path": "/auth-login", "auth_setup": True,
                "body": {"username": "u", "password": "p"}}])
            auth_ui = make_ui(client, headers, closure_pid, [auth_aid])
            before = len(RECEIVED)
            denied = client.post(f"/api/ui-cases/{auth_ui}/run", headers=headers,
                                 json={"environment_id": closure_env["id"]})
            check("显式 auth_setup 登录 POST 不按普通业务写阻断且真实发出",
                  denied.status_code == 200 and
                  any(x["path"] == "/auth-login" for x in RECEIVED[before:]),
                  f"{denied.status_code} {denied.text[:500]} recv={RECEIVED[before:]}")
            before = len(RECEIVED)
            confirmed = client.post(f"/api/ui-cases/{auth_ui}/run", headers=headers,
                                   json={"environment_id": closure_env["id"],
                                         "confirm_write_scope": True})
            check("auth_setup 显式确认正向对照仍可执行",
                  confirmed.status_code == 200 and
                  any(x["path"] == "/auth-login" for x in RECEIVED[before:]),
                  f"{confirmed.status_code} {confirmed.text[:400]}")

            print("== 3. setup blocked 不得在 JUnit 中伪装成全 skipped ==")
            junit_pid = base.make_project(client, headers, "r37-junit-setup")
            junit_env = base.make_env(client, headers, junit_pid, base_url)
            Receiver.fail_setup = True
            try:
                junit_aid = make_api(
                    client, headers, junit_pid, junit_env["id"], "setup-blocked-case",
                    steps=[{"type": "request", "name": "main must skip", "method": "GET",
                            "path": "/main-must-not-run"}],
                    setup_steps=[{"type": "request", "name": "failing setup", "method": "GET",
                                  "path": "/setup-fail",
                                  "assertions": [{"target": "status_code",
                                                  "comparator": "equals", "expected": 200}]}])
                before = len(RECEIVED)
                ci_headers = base.token_headers(client, headers, junit_pid)
                triggered = client.post("/api/ci/trigger", headers=ci_headers, json={
                    "project_id": junit_pid, "environment_id": junit_env["id"],
                    "case_ids": [junit_aid], "min_pass_rate": 100,
                    "max_failed": 0, "allow_skipped": False})
                check("setup blocked CI trigger accepted", triggered.status_code == 202,
                      f"{triggered.status_code} {triggered.text[:500]}")
                ci_run_id = triggered.json()["ci_run_id"]
                with SessionLocal() as db:
                    cr.execute_ci_run(db, ci_run_id, owner="r37-verify")
                junit_response = client.get(f"/api/ci/runs/{ci_run_id}/junit", headers=ci_headers)
                root = ET.fromstring(junit_response.content)
                statuses = []
                for testcase in root.iter("testcase"):
                    status = ("failure" if testcase.find("failure") is not None else
                              "error" if testcase.find("error") is not None else
                              "skipped" if testcase.find("skipped") is not None else "passed")
                    statuses.append({"name": testcase.get("name"), "status": status,
                                     "error": (testcase.findtext("error") or "")[:300]})
                with SessionLocal() as db:
                    item = db.query(m.CiRunItem).filter_by(ci_run_id=ci_run_id).one()
                    asset = db.get(m.AssetRun, item.run_id)
                    asset_evidence = {"status": asset.status, "total": asset.total,
                                       "blocked": asset.blocked, "skipped": asset.skipped}
                check("真实失败 setup：主请求零执行，资产 blocked>0",
                      not any(x["path"] == "/main-must-not-run" for x in RECEIVED[before:]) and
                      asset_evidence["blocked"] > 0,
                      f"asset={asset_evidence} recv={RECEIVED[before:]}")
                check("JUnit 至少一个 error，后续未执行叶子可 skipped，根门禁仍 blocked",
                      junit_response.status_code == 200 and
                      any(x["status"] == "error" for x in statuses) and
                      any(x["status"] == "skipped" for x in statuses) and
                      root.attrib.get("status") == "blocked" and
                      root.attrib.get("gate_passed") == "false",
                      f"http={junit_response.status_code} cases={statuses} root={root.attrib}")
            finally:
                Receiver.fail_setup = False

            # 反例：asset 明确 blocked=0 的全 skipped 不允许被兜底改成 error。
            skipped_asset = m.AssetRun(
                project_id=pid, target_type="api_case", target_id=aid, status="skipped",
                total=0, blocked=0, skipped=1,
                steps=[{"name": "voluntary-skip", "status": "skipped"}], gate={})
            skipped_item = m.CiRunItem(target_type="api_case", target_id=aid,
                                       target_name="skipped", status="skipped")
            skipped_rows = test_rows_for_asset(skipped_asset, skipped_item)
            run = m.CiRun(project_id=pid, status="blocked", gate={})
            skipped_root = ET.fromstring(build_junit(run, [skipped_item], {0: skipped_asset}))
            xml_statuses = [("error" if x.find("error") is not None else
                             "failure" if x.find("failure") is not None else
                             "skipped" if x.find("skipped") is not None else "passed")
                            for x in skipped_root.iter("testcase")]
            check("blocked=0 的真正全 skipped 反例不被误升级",
                  any(x.get("status") == "skipped" for x in skipped_rows) and
                  "error" not in xml_statuses and "failure" not in xml_statuses,
                  f"rows={skipped_rows} xml={xml_statuses}")
    finally:
        uo._post_ui = original_post_ui
        uo._ingest_evidence = original_ingest
        uo.UI_SERVICE_URL = original_ui_url
        receiver.shutdown()
        receiver.server_close()

    print(f"\nP2 REVIEW R37 VERIFY: {PASS} passed, 0 failed")
    print(f"DATABASE: {os.environ['DATABASE_URL']}")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
