"""真实 Chromium：敏感 UI 断言可执行，日志/响应/落库证据不得回显秘密。

启动隔离数据库、仅含临时密码页的 HTTP 服务、真实 UI service 和 FastAPI。
不使用 Mock 执行器；未安装 Chromium 时失败，不跳过、不模拟通过。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import requests
import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="p0_ui_secret_browser_")
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/browser.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

SECRET = "real-browser-secret-9f3a"
PAGE = """<!doctype html><html><body>
<label for="token">Token</label><input id="token" type="password" autocomplete="off">
</body></html>"""


def free_port() -> int:
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    return port


def wait(url: str) -> None:
    for _ in range(150):
        try:
            if requests.get(url, timeout=0.5).status_code < 500:
                return
        except Exception:
            pass
        time.sleep(0.1)
    raise RuntimeError("service not ready: " + url)


def main() -> None:
    page_port, web_port = free_port(), free_port()
    ui_port = free_port()
    page_app = FastAPI()

    @page_app.get("/", response_class=HTMLResponse)
    def page():
        return PAGE

    servers = []
    for app, port in ((page_app, page_port),):
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        threading.Thread(target=server.run, daemon=True).start()
        servers.append(server)

    env = dict(os.environ, PORT=str(ui_port), AI_TEST_UI_FORCE_SIMULATED="false")
    ui_log = open(Path(TMP) / "ui_service.log", "w")
    ui_proc = subprocess.Popen(["node", "server.js"], cwd=ROOT / "ui_service",
                               env=env, stdout=ui_log, stderr=subprocess.STDOUT)
    os.environ["AI_TEST_UI_SERVICE_URL"] = f"http://127.0.0.1:{ui_port}"

    from web.app import app
    from web.db import SessionLocal
    from web import models as m

    web = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=web_port, log_level="error"))
    threading.Thread(target=web.run, daemon=True).start()
    servers.append(web)
    try:
        wait(f"http://127.0.0.1:{page_port}/")
        wait(f"http://127.0.0.1:{ui_port}/api/health")
        wait(f"http://127.0.0.1:{web_port}/api/auth/me")
        health = requests.get(f"http://127.0.0.1:{ui_port}/api/health", timeout=2).json()
        if health.get("mode") != "playwright":
            raise AssertionError(f"要求真实 playwright，实际={health}")

        base = f"http://127.0.0.1:{web_port}"
        token = requests.post(base + "/api/auth/login", json={"username": "admin", "password": "123456"},
                              timeout=5).json()["token"]
        h = {"Authorization": "Bearer " + token}
        pid = requests.post(base + "/api/projects", headers=h, json={"name": "ui-secret-browser"},
                            timeout=5).json()["id"]
        payload = {
            "project_id": pid, "name": "真实密码断言", "engine": "playwright", "browser": "chromium",
            "variables": {"token": SECRET},
            "steps": [
                {"seq": 1, "action": "goto", "target": {"locator_type": "url", "locator_value": f"http://127.0.0.1:{page_port}/"}},
                {"seq": 2, "action": "input", "target": {"locator_type": "css", "locator_value": "#token"},
                 "params": {"value": "{{token}}"},
                 "assert": {"type": "value_equals", "expected": "{{token}}"}},
            ],
        }
        r = requests.post(base + "/api/ui-cases", headers=h, json=payload, timeout=10)
        if r.status_code != 201:
            raise AssertionError(f"创建 UI 用例失败 {r.status_code}: {r.text}")
        case = r.json()
        r = requests.post(f"{base}/api/ui-cases/{case['id']}/run", headers=h, json={}, timeout=90)
        if r.status_code != 200:
            raise AssertionError(f"运行失败 {r.status_code}: {r.text}")
        out = r.json()
        text = json.dumps(out, ensure_ascii=False)
        if out.get("status") not in {"success", "passed"} or out.get("passed") != 2 or not out.get("gate_passed"):
            raise AssertionError(f"真实 Chromium 断言未成功: {text}")
        if SECRET in text:
            raise AssertionError("运行响应泄漏密码: " + text)
        if "断言: value_equals = " in text:
            raise AssertionError("执行器仍记录断言期望值: " + text)

        db = SessionLocal()
        try:
            run = db.get(m.AssetRun, out["run_id"])
            persisted = json.dumps(run.steps or {}, ensure_ascii=False) + (run.summary or "")
            if SECRET in persisted:
                raise AssertionError("AssetRun 落库证据泄漏密码: " + persisted)
            if run.status not in {"success", "passed"} or run.passed != 2 or run.total != 2:
                raise AssertionError(f"AssetRun 统计不一致: {run.status}/{run.passed}/{run.total}")
        finally:
            db.close()
        print(f"P0 UI SECRET BROWSER VERIFY: PASS (2 real Chromium steps, run={out['run_id']})")
        print(f"DB: {TMP}/browser.db; UI log: {TMP}/ui_service.log")
    finally:
        ui_proc.terminate()
        try:
            ui_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            ui_proc.kill()
        ui_log.close()


if __name__ == "__main__":
    main()
