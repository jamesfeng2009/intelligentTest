"""启动隔离 Web/demo 并运行 P1-06 调度页真实 Chromium 验证。"""
from __future__ import annotations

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

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="p1_scheduler_browser_")
SHOTS = ROOT / "artifacts" / "p1_scheduler"
SHOTS.mkdir(parents=True, exist_ok=True)
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/browser.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ.pop("AI_TEST_LLM_API_KEY", None)
sys.path.insert(0, str(ROOT))

from web.app import app
from examples.demo_api import app as demo_app


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close(); return port


def wait(url):
    for _ in range(100):
        try:
            if requests.get(url, timeout=0.4).status_code < 500:
                return
        except requests.RequestException:
            pass
        time.sleep(0.1)
    raise RuntimeError("not ready: " + url)


def main():
    demo_port, web_port = free_port(), free_port()
    demo = uvicorn.Server(uvicorn.Config(demo_app, host="127.0.0.1", port=demo_port, log_level="error"))
    web = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=web_port, log_level="error"))
    threading.Thread(target=demo.run, daemon=True).start()
    threading.Thread(target=web.run, daemon=True).start()
    demo_base, web_base = f"http://127.0.0.1:{demo_port}", f"http://127.0.0.1:{web_port}"
    os.environ["AI_TEST_SELF_URL"] = web_base
    wait(demo_base + "/healthz"); wait(web_base + "/api/auth/me")
    env = dict(os.environ, P1_WEB_BASE=web_base, P1_DEMO_BASE=demo_base, P1_SHOT_DIR=str(SHOTS))
    proc = subprocess.run(["node", str(ROOT / "tools/verify_p1_scheduler_browser.js")],
                          cwd=ROOT, env=env, timeout=240)
    print(f"SCREENSHOTS: {SHOTS}")
    print(f"WEB: {web_base} DEMO: {demo_base} DB: {TMP}/browser.db")
    raise SystemExit(proc.returncode)


if __name__ == "__main__":
    main()
