#!/usr/bin/env python3
"""P2-05：API+UI 混合 CI、证据、重试、版本/变量快照与关联下钻。

真实 CI Service Token/后台 runner/JUnit、真实 Chromium、本地 API demo。
仅“浏览器故障后恢复”使用执行函数注入制造首次基础设施错误；恢复后的通过
仍调用真实 UI 执行器，不伪造截图或成功。
"""
from __future__ import annotations

import functools
import http.server
import importlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p2_ui_ci_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/verify.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ["AI_TEST_STORAGE_DIR"] = str(TMP / "storage")
os.environ["AI_TEST_ARTIFACTS"] = str(TMP / "storage")
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from web.app import app  # noqa: E402
from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m  # noqa: E402

PASS = 0
SECRET = "ui-ci-secret-7fa2"


def check(name, condition, detail=""):
    global PASS
    if not condition:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def must(resp, code=200, label=""):
    if resp.status_code != code:
        raise AssertionError(f"{label}: {resp.status_code} {resp.text[:2000]}")
    return resp.json() if resp.content else None


def freeport():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def wait_ci(c, h, run_id, timeout=180):
    end = time.time() + timeout
    while time.time() < end:
        data = must(c.get(f"/api/ci/runs/{run_id}", headers=h), 200)
        if data["status"] not in ("queued", "running"):
            return data
        time.sleep(.15)
    raise AssertionError(f"CI 超时：{json.dumps(data, ensure_ascii=False)[:3000]}")


def ui_steps(base, text="CI完成", assertion=True):
    steps = [
        {"seq": 1, "action": "goto", "target": {"locator_type": "url", "locator_value": ""},
         "params": {"url": base + "/"}, "assert": None, "on_fail": "abort"},
        {"seq": 2, "action": "input",
         "target": {"locator_type": "label", "locator_value": "关键词", "params": {}},
         "params": {"value": "${keyword}"}, "assert": None, "on_fail": "abort"},
        {"seq": 3, "action": "click",
         "target": {"locator_type": "role", "locator_value": "button",
                    "params": {"name": "搜索"}}, "params": {}, "assert": None,
         "on_fail": "abort"},
    ]
    if assertion:
        steps.append({"seq": 4, "action": "wait",
                      "target": {"locator_type": "css", "locator_value": "body", "params": {}},
                      "params": {}, "assert": {"type": "text_visible", "expected": text},
                      "on_fail": "abort"})
    return steps


def approve(c, h, case):
    return must(c.post(f"/api/ui-cases/{case['id']}/review", headers=h,
                       json={"version": case["version"], "content_hash": case["content_hash"],
                             "decision": "approved", "note": "P2-05 验证"}), 200)


def main():
    init_db()
    ui_port = freeport()
    ui_log = open(TMP / "ui_service.log", "w")
    ui_proc = subprocess.Popen(["node", "server.js"], cwd=ROOT / "ui_service",
                               env={**os.environ, "PORT": str(ui_port),
                                    "AI_TEST_UI_FORCE_SIMULATED": "false"},
                               stdout=ui_log, stderr=subprocess.STDOUT)
    static_port = freeport()
    site = TMP / "site"; site.mkdir()
    (site / "index.html").write_text("""<!doctype html><html><head><meta charset="utf-8"></head><body>
<label for='kw'>关键词</label><input id='kw'/>
<button id='search' onclick='document.getElementById("result").innerText="CI完成";'>搜索</button>
<div id='result'>等待</div></body></html>""", encoding="utf-8")
    class DemoHandler(http.server.SimpleHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?", 1)[0] == "/healthz":
                body = b'{"status":"ok"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers(); self.wfile.write(body)
            else:
                super().do_GET()

        def log_message(self, *args):
            pass

    received_hooks = []

    class NotifyHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            received_hooks.append(self.rfile.read(length).decode("utf-8", "replace"))
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.end_headers(); self.wfile.write(b'{"errcode":0}')

        def log_message(self, *args):
            pass

    notify_port = freeport()
    notify_server = http.server.ThreadingHTTPServer(("127.0.0.1", notify_port), NotifyHandler)
    import threading
    threading.Thread(target=notify_server.serve_forever, daemon=True).start()
    static_server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", static_port), functools.partial(DemoHandler, directory=str(site)))
    threading.Thread(target=static_server.serve_forever, daemon=True).start()
    app_port = freeport()
    os.environ["AI_TEST_SELF_URL"] = f"http://127.0.0.1:{app_port}"
    import uvicorn
    app_server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=app_port,
                                                log_level="error"))
    app_thread = threading.Thread(target=app_server.run, daemon=True)
    app_thread.start()
    for _ in range(100):
        try:
            if requests.get(f"http://127.0.0.1:{app_port}/api/health", timeout=.3).ok:
                break
        except requests.RequestException:
            time.sleep(.1)
    os.environ["AI_TEST_UI_SERVICE_URL"] = f"http://127.0.0.1:{ui_port}"
    import web.routers.ui_orch as ui_orch
    importlib.reload(ui_orch)
    import ci.runner as ci_runner
    for _ in range(100):
        try:
            if requests.get(f"http://127.0.0.1:{ui_port}/api/health", timeout=.5).ok:
                break
        except requests.RequestException:
            time.sleep(.1)
    else:
        raise RuntimeError("UI 服务未启动：" + (TMP / "ui_service.log").read_text()[-2000:])

    try:
        with TestClient(app) as c:
            login = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}))
            ah = {"Authorization": "Bearer " + login["token"]}
            pid = must(c.post("/api/projects", headers=ah,
                              json={"name": "P2-05 CI", "key": "P205"}), 201)["id"]
            other = must(c.post("/api/projects", headers=ah,
                                json={"name": "P2-05 other", "key": "P205O"}), 201)["id"]
            env = must(c.post("/api/api-environments", headers=ah, json={
                "project_id": pid, "name": "local", "base_url": f"http://127.0.0.1:{static_port}",
                "variables": {"api_env": "env-value"}}), 201)
            # 独立 API demo 用于真实 API setup，避免静态站点只有 GET /。
            from examples.demo_api import app as demo_app
            import uvicorn
            demo_port = freeport()
            demo_server = uvicorn.Server(uvicorn.Config(demo_app, host="127.0.0.1",
                                                         port=demo_port, log_level="error"))
            import threading
            threading.Thread(target=demo_server.run, daemon=True).start()
            for _ in range(100):
                try:
                    if requests.get(f"http://127.0.0.1:{demo_port}/healthz", timeout=.3).ok:
                        break
                except requests.RequestException:
                    time.sleep(.1)
            api_env = must(c.post("/api/api-environments", headers=ah, json={
                "project_id": pid, "name": "demo", "base_url": f"http://127.0.0.1:{demo_port}"}), 201)
            api_case = must(c.post("/api/api-cases", headers=ah, json={
                "project_id": pid, "name": "health", "environment_id": api_env["id"],
                "steps": [{"type": "request", "name": "health", "method": "GET", "path": "/healthz",
                           "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200}]}]
            }), 201)
            token_row = must(c.post("/api/ci/service-tokens", headers=ah, json={
                "project_id": pid, "name": "p205",
                "scopes": ["ci:trigger", "ci:read", "ci:report"]}), 201)
            ch = {"Authorization": "Bearer " + token_row["token"]}
            other_token = must(c.post("/api/ci/service-tokens", headers=ah, json={
                "project_id": other, "name": "other",
                "scopes": ["ci:trigger", "ci:read", "ci:report"]}), 201)
            oh = {"Authorization": "Bearer " + other_token["token"]}
            req = must(c.post("/api/trace/requirements", headers=ah, json={
                "project_id": pid, "req_key": "REQ-UI-CI", "title": "混合 CI"}), 201)
            element = must(c.post("/api/ui-elements", headers=ah, json={
                "project_id": pid, "name": "搜索按钮", "locator_type": "role",
                "locator_value": "button", "params": {"name": "搜索"}}), 201)
            base = f"http://127.0.0.1:{static_port}"
            ui = must(c.post("/api/ui-cases", headers=ah, json={
                "project_id": pid, "name": "ui-ci-pass", "browser": "chromium",
                "steps": ui_steps(base), "variables": {"keyword": "case-value", "password": SECRET},
                "requirement_ids": [req["id"]], "element_ids": [element["id"]],
                "api_setup_case_ids": [api_case["id"]]}), 201)
            approve(c, ah, ui)
            suite = must(c.post("/api/ui-suites", headers=ah, json={
                "project_id": pid, "name": "mixed-ui-suite", "case_ids": [ui["id"]],
                "variables": {"keyword": "suite-value"}}), 201)

            print("== 混合 CI 分组、JUnit、退出码与关联 ==")
            triggered = must(c.post("/api/ci/trigger", headers=ch, json={
                "project_id": pid, "case_ids": [api_case["id"]], "ui_suite_ids": [suite["id"]],
                "environment_id": env["id"], "variables": {"keyword": "ci-value"},
                "browser": "chromium", "trace": "retain-on-failure",
                "commit": "c" * 40, "target_commit": "c" * 40,
                "gate": {"min_pass_rate": 100, "max_failed": 0}}), 202)
            ci_id = triggered["ci_run_id"]
            data = wait_ci(c, ch, ci_id)
            check("API+UI 混合批次真实执行并通过", data["status"] == "passed" and
                  data["exit_code"] == 0 and len(data["targets"]) == 2, json.dumps(data, ensure_ascii=False)[:2500])
            types = {x["target_type"] for x in data["targets"]}
            check("API/UI 目标分别统计，UI 套件有真实 run", types == {"api_case", "ui_suite"} and
                  all(x["run_id"] for x in data["targets"]), data["targets"])
            junit = c.get(f"/api/ci/runs/{ci_id}/junit", headers=ch)
            assert junit.status_code == 200, junit.text[:1000]
            root = ET.fromstring(junit.content)
            names = [x.attrib.get("name", "") for x in root.findall("testsuite")]
            check("JUnit 含 api_case/ui_suite 独立 testsuite 且 0 failure/error",
                  any("api_case:" in x for x in names) and any("ui_suite:" in x for x in names) and
                  root.get("failures") == "0" and root.get("errors") == "0",
                  f"{names} failures={root.get('failures')} errors={root.get('errors')}")
            attempts = must(c.get(f"/api/ci/runs/{ci_id}/attempts", headers=ch))
            check("每个目标均有首轮 attempt，不伪造重试", attempts["total"] == 2 and
                  all(x["attempt"] == 1 for x in attempts["items"]), attempts)
            artifacts = must(c.get(f"/api/ci/runs/{ci_id}/artifacts", headers=ch))
            check("混合 CI 产物索引包含真实截图", artifacts["total"] >= 4 and
                  any(x["kind"] == "screenshot" for x in artifacts["items"]), artifacts)
            artifact = next(x for x in artifacts["items"] if x["kind"] == "screenshot")
            dl = c.get(f"/api/ci/artifacts/{artifact['artifact_id']}/download", headers=ch)
            check("CI token 鉴权下载截图且内容为 PNG", dl.status_code == 200 and
                  dl.content.startswith(b"\x89PNG") and len(dl.content) > 1000,
                  f"artifact={artifact} status={dl.status_code} len={len(dl.content)} body={dl.text[:300]}")
            user_dl = c.get(f"/api/asset-artifacts/{artifact['artifact_id']}/download", headers=ah)
            anon_dl = c.get(f"/api/asset-artifacts/{artifact['artifact_id']}/download")
            # qa 对 pid 无项目成员关系；即使用户角色有 report 读权限也必须被对象级拒绝。
            other_login = must(c.post("/api/auth/login", json={
                "username": "qa", "password": "123456"}))
            other_user_h = {"Authorization": "Bearer " + other_login["token"]}
            cross_dl = c.get(f"/api/asset-artifacts/{artifact['artifact_id']}/download",
                             headers=other_user_h)
            cross_ci_dl = c.get(f"/api/ci/artifacts/{artifact['artifact_id']}/download", headers=oh)
            storage_anon = c.get("/storage/" + artifact["filename"])
            media_ok = c.get(f"/api/asset-runs/{artifact['run_id']}/media",
                             params={"key": "ui-evidence/" + str(artifact["run_id"]) + "/" + artifact["filename"]},
                             headers=ah)
            media_cross_run = c.get(f"/api/asset-runs/{ci_id}/media",
                                    params={"key": "ui-evidence/" + str(artifact["run_id"]) + "/" + artifact["filename"]},
                                    headers=ah)
            check("登录用户可下载，匿名/跨项目拒绝；匿名 /storage 与跨 run media 均拒绝",
                  user_dl.status_code == 200 and
                  anon_dl.status_code == 401 and cross_dl.status_code == 404 and
                  cross_ci_dl.status_code == 404 and storage_anon.status_code in (401, 404) and
                  media_ok.status_code == 200 and media_cross_run.status_code in (404, 422),
                  f"user={user_dl.status_code} anon={anon_dl.status_code} cross={cross_dl.status_code} "
                  f"ci={cross_ci_dl.status_code} storage={storage_anon.status_code} "
                  f"media={media_ok.status_code} cross_run={media_cross_run.status_code}")
            trace = must(c.get(f"/api/ui-cases/{ui['id']}/trace", headers=ah))
            check("需求/元素/API setup/run 版本与产物链接可下钻",
                  trace["requirements"][0]["req_key"] == "REQ-UI-CI" and
                  trace["elements"][0]["id"] == element["id"] and
                  trace["api_setups"][0]["id"] == api_case["id"] and
                  trace["runs"][0]["api_setup_runs"][0]["run_id"] and
                  trace["runs"][0]["case_version"] == ui["version"], trace)
            db = SessionLocal()
            ui_parent = db.get(m.AssetRun, next(x["run_id"] for x in data["targets"]
                                                  if x["target_type"] == "ui_suite"))
            child_id = (ui_parent.context or {}).get("child_run_ids")[0]
            ui_asset = db.get(m.AssetRun, child_id)
            snap = (ui_asset.context or {}).get("runtime_snapshot") or {}
            raw_db = json.dumps({"parent": ui_parent.context, "context": ui_asset.context,
                                 "steps": ui_asset.steps}, ensure_ascii=False)
            check("运行保存环境/浏览器/资产版本和脱敏变量快照，秘密不落库",
                  snap.get("environment_id") == env["id"] and snap.get("browser") == "chromium" and
                  snap.get("asset_version") == ui["version"] and
                  snap.get("variables", {}).get("keyword") == "ci-value" and
                  SECRET not in raw_db and "********" in raw_db, snap)
            db.close()

            print("== 断言失败不重试、阻断与首轮证据 ==")
            bad = must(c.post("/api/ui-cases", headers=ah, json={
                "project_id": pid, "name": "ui-assert-fail",
                "steps": ui_steps(base, "不存在的完成文本")}), 201)
            approve(c, ah, bad)
            fail_ci = must(c.post("/api/ci/trigger", headers=ch, json={
                "project_id": pid, "ui_case_ids": [bad["id"]],
                "browser": "chromium", "retry": {"max_attempts": 3,
                                                   "ui_infrastructure": True},
                "gate": {"max_failed": 0}}), 202)
            fail_data = wait_ci(c, ch, fail_ci["ci_run_id"])
            fail_attempts = must(c.get(f"/api/ci/runs/{fail_ci['ci_run_id']}/attempts", headers=ch))
            check("真实断言失败阻断且即使允许重试也只执行 1 次",
                  fail_data["status"] == "failed" and fail_data["exit_code"] == 1 and
                  len(fail_attempts["items"]) == 1 and
                  fail_attempts["items"][0]["category"] == "assertion", fail_data)
            fail_artifacts = must(c.get(f"/api/ci/runs/{fail_ci['ci_run_id']}/artifacts", headers=ch))
            check("失败截图/错误可定位", any(x["kind"] == "screenshot" for x in fail_artifacts["items"]) and
                  "不存在的完成文本" in json.dumps(fail_data, ensure_ascii=False), fail_data)

            print("== 基础设施失败重试保留首轮，最终通过不掩盖历史 ==")
            recover = must(c.post("/api/ui-cases", headers=ah, json={
                "project_id": pid, "name": "ui-infra-retry",
                "steps": ui_steps(base)}), 201)
            approve(c, ah, recover)
            original_execute_item = ci_runner._execute_item
            calls = {"n": 0}

            def flaky(db, run, item, token):
                if item.target_type == "ui_case" and item.target_id == recover["id"]:
                    calls["n"] += 1
                    if calls["n"] == 1:
                        # 模拟浏览器启动失败且无 AssetRun；第二次走真实执行器。
                        return {"run_id": None, "status": "error", "execution_status": "error",
                                "degraded": True, "error_count": 1, "total": 0, "passed": 0,
                                "failed": 0, "error": "browser launch unavailable (injected)",
                                "gate": {"passed": False, "reason_code": "execution_error"}}
                return original_execute_item(db, run, item, token)

            ci_runner._execute_item = flaky
            try:
                retry_ci = must(c.post("/api/ci/trigger", headers=ch, json={
                    "project_id": pid, "ui_case_ids": [recover["id"]],
                    "browser": "chromium", "trace": "on",
                    "retry": {"max_attempts": 2, "ui_infrastructure": True, "backoff_seconds": 0},
                    "gate": {"max_failed": 0}}), 202)
                retry_data = wait_ci(c, ch, retry_ci["ci_run_id"])
            finally:
                ci_runner._execute_item = original_execute_item
            retry_attempts = must(c.get(f"/api/ci/runs/{retry_ci['ci_run_id']}/attempts", headers=ch))
            check("首次 error 后重试成功，CI 最终通过但 attempts=2",
                  retry_data["status"] == "passed" and retry_data["exit_code"] == 0 and
                  len(retry_attempts["items"]) == 2 and
                  [x["status"] for x in retry_attempts["items"]] == ["error", "passed"] and
                  retry_attempts["items"][0]["run_id"] is None, retry_data)
            check("门禁/API/JUnit 明确首轮失败与重试恢复",
                  retry_data["attempt_summary"]["first_attempt_failed"] == 1 and
                  retry_data["attempt_summary"]["recovered_by_retry"] == 1 and
                  retry_data["targets"][0]["result"]["first_attempt"]["status"] == "error" and
                  retry_data["targets"][0]["run_id"] == retry_attempts["items"][1]["run_id"],
                  retry_data.get("attempt_summary"))
            retry_junit = c.get(f"/api/ci/runs/{retry_ci['ci_run_id']}/junit", headers=ch)
            retry_root = ET.fromstring(retry_junit.content)
            props = {x.attrib.get("name"): x.attrib.get("value")
                     for x in retry_root.iter("property")}
            check("重试 JUnit 保留 attempts/first-attempt 属性且最终无 failure",
                  props.get("ai-test-attempts") == "2" and
                  '"status": "error"' in props.get("ai-test-first-attempt", "") and
                  retry_root.get("failures") == "0" and retry_root.get("errors") == "0", props)
            retry_artifacts = must(c.get(f"/api/ci/runs/{retry_ci['ci_run_id']}/artifacts", headers=ch))
            check("trace=on 生成可下载 ZIP 并登记", any(
                x["kind"] == "trace" and x["filename"].endswith(".zip") and x["size_bytes"] > 1000
                for x in retry_artifacts["items"]), retry_artifacts)

            print("== CI 通知与产物路径/大小边界 ==")
            channel = must(c.post("/api/notify-channels", headers=ah, json={
                "project_id": pid, "name": "p205-hook", "channel_type": "dingtalk",
                "config": {"webhook": f"http://127.0.0.1:{notify_port}/hook"}}), 201)
            rule = must(c.post("/api/notify-rules", headers=ah, json={
                "project_id": pid, "name": "p205-ci", "channel_ids": [channel["id"]],
                "on_success": True, "on_failure": True}), 201)
            # 通知在 CI 终态同步派发；新批次用于验证成功通知，失败批次验证失败通知。
            notify_ci = must(c.post("/api/ci/trigger", headers=ch, json={
                "project_id": pid, "ui_case_ids": [recover["id"]], "browser": "chromium",
                "gate": {"max_failed": 0}}), 202)
            notify_data = wait_ci(c, ch, notify_ci["ci_run_id"])
            deadline = time.time() + 5
            while len(received_hooks) < 1 and time.time() < deadline:
                time.sleep(.1)
            hook_text = ""
            if received_hooks:
                hook_payload = json.loads(received_hooks[-1])
                hook_text = (hook_payload.get("text") or {}).get("content") or ""
            check("CI 成功终态发送项目通知且不含秘密/变量值",
                  notify_data["status"] == "passed" and len(received_hooks) >= 1 and
                  f"CI 批次 passed (#{notify_ci['ci_run_id']})" in hook_text and
                  SECRET not in hook_text and "ci-value" not in hook_text,
                  hook_text or (received_hooks[-1] if received_hooks else "no hook"))
            with SessionLocal() as db:
                art = db.get(m.RunArtifact, artifact["artifact_id"])
                original_path, original_size = art.storage_path, art.size_bytes
                art.storage_path = "../../../../etc/passwd"
                db.commit()
            traversal = c.get(f"/api/asset-artifacts/{artifact['artifact_id']}/download", headers=ah)
            with SessionLocal() as db:
                art = db.get(m.RunArtifact, artifact["artifact_id"])
                art.storage_path = original_path; art.size_bytes = original_size + 1
                db.commit()
            wrong_size = c.get(f"/api/asset-artifacts/{artifact['artifact_id']}/download", headers=ah)
            with SessionLocal() as db:
                art = db.get(m.RunArtifact, artifact["artifact_id"])
                art.size_bytes = original_size
                db.commit()
            check("路径穿越与文件大小变化均拒绝，不泄露任意本地文件",
                  traversal.status_code == 404 and wrong_size.status_code == 404 and
                  b"root:" not in traversal.content)

            print("== 手动/定时同一版本、变量与冻结快照 ==")
            sched = must(c.post("/api/schedules", headers=ah, json={
                "project_id": pid, "name": "p205-ui-schedule", "target_type": "ui_case",
                "target_id": recover["id"], "cron": "0 3 * * *", "enabled": False,
                "params": {"environment_id": env["id"], "browser": "chromium",
                           "trace": "off", "variables": {"keyword": "schedule-value"},
                           "manual_wait_seconds": 60}}), 201)
            sr1 = must(c.post(f"/api/schedules/{sched['id']}/run", headers=ah,
                              json={"wait_seconds": 60}), 200)
            check("真实调度 HTTP 自调用执行 UI 并成功",
                  sr1["status"] in ("success", "passed") and
                  sr1.get("target_status") == "passed" and sr1.get("run_id"), sr1)
            with SessionLocal() as db:
                row1 = db.get(m.ScheduleRun, sr1["id"])
                snap1 = row1.execution_snapshot or {}
                asset1 = db.get(m.AssetRun, row1.run_id or sr1["run_id"])
                context1 = asset1.context or {}
            check("ScheduleRun 冻结资产版本/环境/浏览器，AssetRun 同值且变量脱敏",
                  snap1["asset"]["asset_version"] == recover["version"] and
                  snap1["params"]["variables"]["keyword"] == "schedule-value" and
                  context1["case_version"] == recover["version"] and
                  context1["runtime_snapshot"]["environment_id"] == env["id"] and
                  context1["runtime_snapshot"]["browser"] == "chromium" and
                  context1["runtime_snapshot"]["variables"]["keyword"] == "schedule-value",
                  {"snapshot": snap1, "context": context1})
            recover_updated = must(c.put(f"/api/ui-cases/{recover['id']}", headers=ah, json={
                "version": recover["version"], "name": recover["name"],
                "description": "schedule-after-run"}), 200)
            sr2 = must(c.post(f"/api/schedules/{sched['id']}/run", headers=ah,
                              json={"wait_seconds": 60}), 200)
            with SessionLocal() as db:
                row2 = db.get(m.ScheduleRun, sr2["id"])
                snap2 = row2.execution_snapshot or {}
                asset2 = db.get(m.AssetRun, row2.run_id or sr2["run_id"])
                context2 = asset2.context or {}
                hash1 = context1["case_content_hash"]
            check("再次调度使用当前 v2，历史 sr1/run1 仍为 v1；修改描述升版正确",
                  recover_updated["version"] == 2 and snap2["asset"]["asset_version"] == 2 and
                  context2["case_version"] == 2 and
                  snap1["asset"]["asset_version"] == 1 and
                  context1["case_version"] == 1 and
                  context1["case_content_hash"] == hash1 and
                  context2["case_content_hash"] != hash1)

            print("== 运行后修改不影响历史；跨项目与非法浏览器 ==")
            old_run = trace["runs"][0]
            updated = must(c.put(f"/api/ui-cases/{ui['id']}", headers=ah, json={
                "version": ui["version"], "name": ui["name"], "description": "after-run",
                "steps": ui_steps(base, "改过的断言")}), 200)
            check("运行后修改升版并回 draft", updated["version"] == ui["version"] + 1 and
                  updated["status"] == "draft")
            trace_after = must(c.get(f"/api/ui-cases/{ui['id']}/trace", headers=ah))
            check("历史 run 仍冻结 v1/hash/变量，不显示成新版本",
                  trace_after["runs"][0]["run_id"] == old_run["run_id"] and
                  trace_after["runs"][0]["case_version"] == ui["version"] and
                  trace_after["runs"][0]["case_content_hash"] == ui["content_hash"] and
                  trace_after["runs"][0]["runtime_snapshot"]["variables"]["keyword"] == "ci-value")
            invalid_browser = c.post(f"/api/ui-cases/{recover['id']}/run", headers=ah,
                                      json={"browser": "mosaic"})
            check("非法浏览器明确 400，不静默回退", invalid_browser.status_code == 400)
            cross_trigger = c.post("/api/ci/trigger", headers=oh, json={
                "project_id": other, "ui_case_ids": [ui["id"]]})
            check("跨项目 UI target 不能触发", cross_trigger.status_code == 404)

            print("== 项目删除清理派生数据 ==")
            with SessionLocal() as db:
                deleted_ci_ids = [x[0] for x in db.query(m.CiRun.id).filter_by(project_id=pid).all()]
            deleted = c.delete(f"/api/projects/{pid}", headers=ah)
            check("含 CI attempts/子 run/通知/关联的项目可删除", deleted.status_code in (200, 204),
                  f"{deleted.status_code} {deleted.text[:1200]}")
            with SessionLocal() as db:
                remaining = {
                    "ci_runs": db.query(m.CiRun).filter_by(project_id=pid).count(),
                    "ci_items": db.query(m.CiRunItem).filter_by(project_id=pid).count(),
                    "attempts": db.query(m.CiRunAttempt).filter(
                        m.CiRunAttempt.ci_run_id.in_(deleted_ci_ids or [-1])).count(),
                    "runs": db.query(m.AssetRun).filter_by(project_id=pid).count(),
                    "ui_cases": db.query(m.UiCase).filter_by(project_id=pid).count(),
                    "requirements": db.query(m.RequirementItem).filter_by(project_id=pid).count(),
                    "notify_rules": db.query(m.NotifyRule).filter_by(project_id=pid).count(),
                }
                orphan_attempts = db.query(m.CiRunAttempt).filter(
                    ~m.CiRunAttempt.ci_run_id.in_(db.query(m.CiRun.id))).count()
            check("项目删除后无本项目派生记录/孤儿 attempts", all(v == 0 for v in remaining.values()) and
                  orphan_attempts == 0, remaining)

            evidence = {"passed": PASS, "ci_run_id": ci_id, "retry_ci_run_id": retry_ci["ci_run_id"],
                        "tmp": str(TMP), "database": os.environ["DATABASE_URL"]}
            (TMP / "p2_ui_ci_evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2))
            print(f"\nP2-05 PASS: {PASS} checks (本地承诺范围；真实 GitHub/付费模型/Firefox/WebKit/外部 IM 云未验证); "
                  f"evidence={TMP / 'p2_ui_ci_evidence.json'}")
            return PASS
    finally:
        ui_proc.terminate()
        try:
            ui_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            ui_proc.kill()
        static_server.shutdown()
        static_server.server_close()
        notify_server.shutdown()
        notify_server.server_close()
        app_server.should_exit = True
        app_thread.join(timeout=10)
        ui_log.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\nP2-05 FAIL: {type(exc).__name__}: {exc}")
        raise
