"""P0-06/01/02 任务快照、真实队列子进程、超时终止与报告一致性验收。

临时 SQLite；不启动 Web 服务，直接通过 FastAPI TestClient 创建任务，
queue.enqueue 使用真实 spawn 子进程。LLM 为 MockLLM，只验证执行链。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = os.environ.get("P0_TASK_VERIFY_TMP") or tempfile.mkdtemp(prefix="p0_task_runtime_")
os.environ["P0_TASK_VERIFY_TMP"] = TMP
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/tasks.db"
os.environ["AI_TEST_ARTIFACTS"] = f"{TMP}/artifacts"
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


def check(name, condition, detail=""):
    global PASS
    if not condition:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def must(resp, code=200, label=""):
    if resp.status_code != code:
        raise AssertionError(f"{label}: {resp.status_code} {resp.text[:1000]}")
    return resp.json() if resp.content else None


def wait_task(c, h, tid, seconds=90):
    end = time.time() + seconds
    last = None
    while time.time() < end:
        last = must(c.get(f"/api/tasks/{tid}", headers=h), 200)
        if last["status"] in ("done", "failed"):
            return last
        time.sleep(0.25)
    raise AssertionError(f"task {tid} timeout waiting: {last}")


def main():
    init_db()
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    server = uvicorn.Server(uvicorn.Config(demo_app, host="127.0.0.1", port=port, log_level="error"))
    import threading
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            if requests.get(base + "/healthz", timeout=0.3).ok:
                break
        except Exception:
            time.sleep(0.1)

    with TestClient(app) as c:
        login = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}), 200)
        h = {"Authorization": f"Bearer {login.get('token')}"}
        p = must(c.post("/api/projects", headers=h, json={"name": "task runtime"}), 201)
        pid = p["id"]
        env = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "demo", "base_url": base, "is_default": True,
            "variables": {"from_env": "yes"}, "headers": {"X-Task-Env": "1"}}), 201)
        spec_text = (ROOT / "examples/openapi_demo.yaml").read_text()
        spec = must(c.post("/api/api-specs", headers=h, json={
            "project_id": pid, "source_type": "upload", "content": spec_text,
            "name": "task spec", "import_endpoints": True}), 200)
        selected = ["POST /api/v1/login"]
        # 使用独立 spec 范围，避免 MockLLM 对全部接口生成后长时间执行。
        spec_sel = must(c.post("/api/api-specs", headers=h, json={
            "project_id": pid, "source_type": "upload", "content": spec_text,
            "endpoint_keys": selected, "import_endpoints": False}), 200)

        print("== P0-06 任务输入快照 ==")
        created = must(c.post("/api/tasks", headers=h, json={
            "project_id": pid, "title": "api snapshot", "task_type": "api",
            "requirement": "验证登录", "meta": {"spec_id": spec_sel["id"],
            "environment_id": env["id"], "endpoint_keys": selected,
            "generation_options": {"max_cases": 1}, "confirm_write_scope": True}}), 201)
        tid = created["id"]
        check("任务保存 spec 快照路径与范围", created["meta"]["spec_id"] == spec_sel["id"] and
              created["meta"]["input_snapshot"]["endpoint_keys"] == selected and
              Path(created["meta"]["openapi_path"]).exists(), str(created["meta"])[:800])
        snapshot_path = created["meta"]["openapi_path"]
        original = json.loads(Path(snapshot_path).read_text())
        with SessionLocal() as db:
            row = db.get(m.ApiSpec, spec["id"])
            row.name = "changed-after-submit"
            db.commit()
        final = wait_task(c, h, tid, 120)
        check("API 任务经真实队列完成", final["status"] in ("done", "failed") and
              final["result"].get("total", 0) >= 1, str(final)[:1200])
        check("任务统计非假绿：pytest 有真实通过/失败结果",
              final["result"].get("passed", 0) + final["result"].get("failed", 0) >= 1,
              final["result"])
        reports = must(c.get(f"/api/tasks/{tid}/reports", headers=h), 200)
        check("Task 与 Report 统计一致", len(reports) >= 1 and
              reports[-1]["total"] == final["result"].get("total") and
              reports[-1]["failed"] == final["result"].get("failed"),
              str(reports)[:800])
        check("快照文件未被运行修改", json.loads(Path(snapshot_path).read_text()) == original)
        check("任务 meta 不持久化鉴权头/密钥", "auth_headers" not in final["meta"] and
              "AI_TEST_HTTP_HEADERS" not in json.dumps(final["meta"]), str(final["meta"])[:500])

        print("== P0-02 队列总超时、进程终止与槽释放 ==")
        # 直接构造会阻塞的 runner，验证父进程 kill 进程组；使用真实 Task/Report 落库。
        # 通过 sitecustomize 不可控，因此用 127.0.0.1 黑洞 + 极短任务超时验证 HTTP 超时分类后，
        # 再用子进程内 sleep 钩子验证强制终止（不等待 120s pytest）。
        old_task_timeout = os.environ.get("AI_TEST_TASK_TIMEOUT")
        os.environ["AI_TEST_TASK_TIMEOUT"] = "2"
        blocked = must(c.post("/api/tasks", headers=h, json={
            "project_id": pid, "title": "blocked input", "task_type": "api",
            "requirement": "缺少 base_url 应阻断", "meta": {"spec_id": spec_sel["id"],
            "endpoint_keys": selected, "confirm_write_scope": True}}), 201)
        # 该任务应在启动前阻断，而不是请求默认 demo。
        bf = wait_task(c, h, blocked["id"], 30)
        check("有 spec 无 base_url 明确 blocked", bf["status"] == "failed" and
              bf["result"].get("blocked", 0) >= 1 and
              bf["result"]["gate"]["exit_code"] == 2, str(bf)[:1000])

        # 真实队列内 Agent 卡死：父进程必须在总时限后杀进程组并落 timeout/report。
        os.environ["AI_TEST_FAULT_SLEEP"] = "30"
        timed = must(c.post("/api/tasks", headers=h, json={
            "project_id": pid, "title": "must timeout", "task_type": "api",
            "requirement": "模拟卡死", "meta": {"spec_id": spec_sel["id"],
            "use_demo_api": True, "base_url": "", "endpoint_keys": selected,
            # 给真实 uvicorn 启动留出时间；故障注入会在 ready 后 sleep，8s 时由队列强杀。
            "timeout_seconds": 8, "confirm_write_scope": True}}), 201)
        # 等待 runner 真正启动 demo API，再验证强杀后同一端口被释放。
        deadline = time.time() + 10
        saw_listener = False
        while time.time() < deadline:
            with socket.socket() as sock:
                sock.settimeout(0.2)
                if sock.connect_ex(("127.0.0.1", 8100)) == 0:
                    saw_listener = True
                    break
            time.sleep(0.1)
        tf = wait_task(c, h, timed["id"], 40)
        os.environ.pop("AI_TEST_FAULT_SLEEP", None)
        if old_task_timeout is None:
            os.environ.pop("AI_TEST_TASK_TIMEOUT", None)
        else:
            os.environ["AI_TEST_TASK_TIMEOUT"] = old_task_timeout
        check("运行中任务总超时被标记 timeout exit=3", tf["status"] == "failed" and
              tf["result"].get("timeout", 0) >= 1 and
              tf["result"]["gate"]["exit_code"] == 3, str(tf)[:1200])
        treports = must(c.get(f"/api/tasks/{timed['id']}/reports", headers=h), 200)
        check("超时任务报告已落库且统计一致", len(treports) >= 1 and
              treports[-1]["failed"] == 0 and treports[-1]["total"] == tf["result"]["total"] and
              treports[-1]["detail"].get("gate", {}).get("exit_code") == 3,
              str(treports)[:1000])
        import subprocess
        leftover = subprocess.run(["lsof", "-nP", "-iTCP:8100", "-sTCP:LISTEN"],
                                  capture_output=True, text=True)
        check("故障注入确实启动过 demo API，且强杀后无监听", saw_listener and leftover.returncode != 0,
              {"saw_listener": saw_listener, "lsof": leftover.stdout[:500]})

        # 连续真实任务验证执行器在超时/阻断后仍可消费。
        again = must(c.post("/api/tasks", headers=h, json={
            "project_id": pid, "title": "after block", "task_type": "api",
            "requirement": "再次验证", "meta": {"spec_id": spec_sel["id"],
            "environment_id": env["id"], "endpoint_keys": selected,
            "confirm_write_scope": True}}), 201)
        af = wait_task(c, h, again["id"], 120)
        check("阻断任务后队列仍可执行后续任务", af["result"].get("total", 0) >= 1,
              str(af)[:800])

        print("== Orchestrator 参数透传 ==")
        orch = must(c.post("/api/tasks", headers=h, json={
            "project_id": pid, "title": "orch api only", "task_type": "orchestrator",
            "requirement": "仅执行登录 API", "scope": ["api"],
            "meta": {"spec_id": spec_sel["id"], "environment_id": env["id"],
                     "endpoint_keys": selected, "confirm_write_scope": True}}), 201)
        of = wait_task(c, h, orch["id"], 180)
        orch_results = of["result"].get("results")
        check("Orchestrator 仅执行选定 API 范围并产生真实结果",
              of["result"].get("total", 0) >= 1 and isinstance(orch_results, dict) and
              isinstance(orch_results.get("api"), dict), str(of["result"])[:1600])

    print(f"\nTASK RUNTIME VERIFY: {PASS} passed, 0 failed")


if __name__ == "__main__":
    main()
