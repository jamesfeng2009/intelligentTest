"""P0-13 调度真实 HTTP 回调、套件执行、自动 tick 与 CI JUnit 验收。"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="p0_schedule_")
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/schedule.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ.pop("AI_TEST_LLM_API_KEY", None)
sys.path.insert(0, str(ROOT))

import requests
import uvicorn
from fastapi.testclient import TestClient

from web.app import app
from web.db import init_db, SessionLocal
from web import models as m
from examples.demo_api import app as demo_app

PASS = 0


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def must(r, code=200, label=""):
    if r.status_code != code:
        raise AssertionError(f"{label}: {r.status_code} {r.text[:1000]}")
    return r.json() if r.content else None


def main():
    init_db()
    def free_port():
        sock = socket.socket(); sock.bind(("127.0.0.1", 0)); value = sock.getsockname()[1]; sock.close()
        return value

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(demo_app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    web_port = free_port()
    web_server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=web_port, log_level="error"))
    threading.Thread(target=web_server.run, daemon=True).start()
    os.environ["AI_TEST_SELF_URL"] = f"http://127.0.0.1:{web_port}"
    from web.routers import schedules as schedules_router
    schedules_router._TRANSPORT = None
    for _ in range(80):
        try:
            if requests.get(os.environ["AI_TEST_SELF_URL"] + "/docs", timeout=0.3).ok:
                break
        except Exception:
            time.sleep(0.1)
    for _ in range(50):
        try:
            if requests.get(base + "/healthz", timeout=0.3).ok:
                break
        except Exception:
            time.sleep(0.1)

    with TestClient(app) as c:
        token = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}), 200)["token"]
        h = {"Authorization": "Bearer " + token}
        p = must(c.post("/api/projects", headers=h, json={"name": "schedule"}), 201)
        pid = p["id"]
        env = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "demo", "base_url": base}), 201)
        case = must(c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "health", "environment_id": env["id"],
            "status": "enabled", "reviewed_by": "admin",
            "steps": [{"type": "request", "name": "products", "method": "GET",
                       "path": "/api/v1/products",
                       "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200}]}]}), 201)
        suite = must(c.post("/api/api-suites", headers=h, json={
            "project_id": pid, "name": "nightly", "environment_id": env["id"],
            "cases": [{"case_id": case["id"], "sort_order": 0}]}), 201)
        other = must(c.post("/api/projects", headers=h, json={"name": "other"}), 201)

        print("== 调度目标校验 ==")
        bad = c.post("/api/schedules", headers=h, json={
            "project_id": pid, "name": "cross", "target_type": "api_suite",
            "target_id": suite["id"] + 9999, "cron": "*/5 * * * *"})
        check("不存在目标拒绝", bad.status_code == 404, bad.text)
        cross = c.post("/api/schedules", headers=h, json={
            "project_id": other["id"], "name": "cross", "target_type": "api_suite",
            "target_id": suite["id"], "cron": "*/5 * * * *"})
        check("跨项目目标拒绝", cross.status_code == 404, cross.text)

        schedule = must(c.post("/api/schedules", headers=h, json={
            "project_id": pid, "name": "nightly suite", "target_type": "api_suite",
            "target_id": suite["id"], "cron": "*/5 * * * *",
            "params": {"environment_id": env["id"], "variables": {"from_schedule": "yes"}}}), 201)

        print("== 立即运行真实套件（requests -> 真实 uvicorn） ==")
        result = must(c.post(f"/api/schedules/{schedule['id']}/run", headers=h), 200)
        check("真实 HTTP 触发成功且返回 run_id", result.get("ok") and result.get("run_id") and
              result.get("url", "").startswith(os.environ["AI_TEST_SELF_URL"]), result)
        check("触发结果含 passed gate", result.get("gate", {}).get("exit_code") == 0, result)
        listing = must(c.get(f"/api/schedules?project_id={pid}", headers=h), 200)
        saved = next(x for x in listing if x["id"] == schedule["id"])
        check("调度保存最近 run_id/gate", saved["last_result"].get("run_id") == result["run_id"] and
              saved["last_run_at"], saved)
        runs = must(c.get(f"/api/asset-runs?project_id={pid}&target_type=api_suite", headers=h), 200)
        run = next(x for x in runs if x["id"] == result["run_id"])
        check("AssetRun 记录 schedule 触发来源", run["context"].get("schedule_id") == schedule["id"] and
              run["trigger_type"] == "schedule", str(run)[:800])
        child_runs = must(c.get(f"/api/asset-runs?project_id={pid}&target_type=api_case", headers=h), 200)
        check("调度套件的子用例运行可追溯", any(x["context"].get("suite_id") == suite["id"] and
              x["context"].get("schedule_id") == schedule["id"] for x in child_runs),
              str(child_runs)[:800])

        # 失败目标：把断言改成 500 后重新启用（必须评审），再触发；不能只记录 HTTP 200 就当成功。
        steps = case["steps"]
        steps[0]["assertions"][0]["expected"] = 500
        updated = must(c.put(f"/api/api-cases/{case['id']}", headers=h, json={
            "version": case["version"], "status": "enabled", "steps": steps,
            "reviewed_by": "admin", "review_note": "failure injection"}), 200)
        failed = must(c.post(f"/api/schedules/{schedule['id']}/run", headers=h), 200)
        check("失败套件返回 gate exit=1", failed.get("ok") and failed["gate"]["exit_code"] == 1, failed)
        saved = must(c.get(f"/api/schedules?project_id={pid}", headers=h), 200)[0]
        check("调度最近结果保留失败 gate", saved["last_result"]["gate"]["passed"] is False)

        print("== CI 读取同一 run ==")
        import subprocess
        import json
        junit = Path(TMP) / "schedule-junit.xml"
        ci = subprocess.run([sys.executable, "-m", "ci.gate", "--database-url", os.environ["DATABASE_URL"],
                             "--run-id", str(failed["run_id"]), "--junit", str(junit), "--json"],
                            cwd=ROOT, capture_output=True, text=True, timeout=30)
        ci_out = json.loads(ci.stdout)
        check("失败调度 run 的 CI 退出码=1 且 JUnit 有 failure", ci.returncode == 1 and
              ci_out.get("ref") == f"run:{failed['run_id']}" and junit.exists() and
              "<failure" in junit.read_text(), f"rc={ci.returncode}\n{ci.stdout}\n{ci.stderr}\njunit={junit}")

        print("== cron tick 自动触发并保存结果 ==")
        raw = SessionLocal()
        due = raw.get(m.Schedule, schedule["id"])
        due.next_run_at = datetime.now() - timedelta(minutes=1)
        raw.commit(); raw.close()
        schedules_router.tick_once()
        listing = must(c.get(f"/api/schedules?project_id={pid}", headers=h), 200)
        auto = next(x for x in listing if x["id"] == schedule["id"])
        check("到期调度由 tick 真实 HTTP 执行并写 last_result", auto["last_result"].get("run_id") and
              auto["last_result"].get("gate", {}).get("exit_code") == 1 and auto["last_run_at"],
              auto.get("last_result"))

    print(f"\nP0 SCHEDULE VERIFY: {PASS} passed, 0 failed")


if __name__ == "__main__":
    main()
