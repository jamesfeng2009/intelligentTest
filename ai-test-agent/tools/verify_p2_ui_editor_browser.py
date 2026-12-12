#!/usr/bin/env python3
"""启动隔离 Web 服务并运行 R14 UI 步骤编辑器真实 Chromium 回归。"""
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
TMP = Path(tempfile.mkdtemp(prefix="p2_ui_editor_browser_"))
OUT = ROOT / "artifacts" / "p1_p2_browser"
OUT.mkdir(parents=True, exist_ok=True)
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/editor.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ["AI_TEST_STORAGE_DIR"] = str(TMP / "storage")
os.environ["AI_TEST_ARTIFACTS"] = str(TMP / "storage")
sys.path.insert(0, str(ROOT))

from web.app import app  # noqa: E402


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close(); return port


def wait(url):
    for _ in range(100):
        try:
            if requests.get(url, timeout=.4).status_code < 500:
                return
        except requests.RequestException:
            pass
        time.sleep(.1)
    raise RuntimeError("web not ready: " + url)


def main():
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    wait(base + "/api/health")
    env = dict(os.environ, R14_WEB_BASE=base, R14_OUT_DIR=str(OUT))
    try:
        proc = subprocess.run(["node", str(ROOT / "tools/verify_p2_ui_editor_browser.js")],
                              cwd=ROOT, env=env, timeout=240)
        print(f"UI EDITOR ARTIFACTS: {OUT}")
        raise SystemExit(proc.returncode)
    finally:
        server.should_exit = True


if __name__ == "__main__":
    main()
