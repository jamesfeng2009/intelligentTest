"""P0-02 真实故障注入：不可达、慢响应、死循环 pytest、JUnit error/skipped。"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents import api_flow  # noqa: E402
from agents.api_tester import APITester  # noqa: E402

PASS = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS
    if not condition:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


class SlowHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
        else:
            time.sleep(2)
            self.send_response(200); self.end_headers()

    def log_message(self, *args):
        pass


def free_port() -> int:
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close(); return port


def main() -> int:
    print("== 真实 HTTP 故障 ==")
    port = free_port()
    case = {"name": "unreachable", "steps": [{"type": "request", "method": "GET", "path": "/x"}]}
    t0 = time.time()
    r = api_flow.run_case(case, env={"base_url": f"http://127.0.0.1:{port}", "request_timeout": 1})
    elapsed = time.time() - t0
    check("连接失败归类 error", r["status"] == "error" and r["error"] == 1, str(r))
    check("错误步骤有脱敏原因", "请求执行异常" in r["steps"][0].get("error", ""), r["steps"][0])
    check("连接失败快速结束", elapsed < 5, f"{elapsed:.2f}s")
    check("空步骤阻断", api_flow.run_case({"steps": []})["status"] == "blocked")

    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
    import threading
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        case = {"name": "slow", "steps": [{"type": "request", "method": "GET", "path": "/slow"}]}
        t0 = time.time()
        r = api_flow.run_case(case, env={"base_url": base, "request_timeout": 0.2})
        elapsed = time.time() - t0
        check("慢响应归类 timeout", r["status"] == "timeout" and r["timeout"] == 1, str(r))
        check("HTTP 超时按配置生效", elapsed < 1.5, f"{elapsed:.2f}s")
    finally:
        server.shutdown(); server.server_close()

    print("== pytest 死循环与进程组清理 ==")
    health = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
    threading.Thread(target=health.serve_forever, daemon=True).start()
    old_timeout = os.environ.get("AI_TEST_PYTEST_TIMEOUT")
    # 1s 会把解释器/pytest 启动也计入，高负载下可能尚未执行到写 PID 的代码。
    os.environ["AI_TEST_PYTEST_TIMEOUT"] = "5"
    try:
        with tempfile.TemporaryDirectory() as td:
            pid_file = Path(td) / "child.pid"
            code = (
                "import os,time,pathlib\n"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
                "while True:\n    time.sleep(0.2)\n"
            )
            tester = APITester(llm=None)
            t0 = time.time()
            rows = tester._execute(code, f"http://127.0.0.1:{health.server_port}", "timeout-probe")
            elapsed = time.time() - t0
            check("pytest 超时标记 timeout", len(rows) == 1 and rows[0]["status"] == "timeout", str(rows))
            check("pytest 超时在限定时间返回", elapsed < 15, f"{elapsed:.2f}s")
            check("测试代码已启动并记录子进程 PID", pid_file.exists(),
                  "pytest 在收集/启动阶段超时，未进入死循环代码")
            if pid_file.exists():
                pid = int(pid_file.read_text())
                alive = True
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    alive = False
                check("pytest 子进程已终止", not alive, f"pid={pid} still alive")
    finally:
        if old_timeout is None:
            os.environ.pop("AI_TEST_PYTEST_TIMEOUT", None)
        else:
            os.environ["AI_TEST_PYTEST_TIMEOUT"] = old_timeout
        health.shutdown(); health.server_close()

    print("== UI service 无响应 ==")
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from agents.ui_tester import UITester

    class UISlowHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            time.sleep(1)
            self.send_response(200); self.end_headers()

        def log_message(self, *args):
            pass

    ui_server = HTTPServer(("127.0.0.1", 0), UISlowHandler)
    threading.Thread(target=ui_server.serve_forever, daemon=True).start()
    old_ui_timeout = os.environ.get("AI_TEST_UI_SERVICE_TIMEOUT")
    os.environ["AI_TEST_UI_SERVICE_TIMEOUT"] = "0.2"
    try:
        tester = UITester(llm=None)
        tester.settings.ui_service_enabled = True
        tester.settings.ui_service_url = f"http://127.0.0.1:{ui_server.server_port}"
        started = time.monotonic()
        result, _, _ = tester._execute_with_retry("ui-timeout", "// Step 1 click", "http://example.invalid")
        elapsed = time.monotonic() - started
        row = (result.get("results") or [{}])[0]
        check("UI 无响应归类 timeout 且快速返回", result.get("status") == "timeout" and
              row.get("category") == "ui_service_timeout" and elapsed < 1,
              {"result": result, "elapsed": elapsed})
    finally:
        if old_ui_timeout is None:
            os.environ.pop("AI_TEST_UI_SERVICE_TIMEOUT", None)
        else:
            os.environ["AI_TEST_UI_SERVICE_TIMEOUT"] = old_ui_timeout
        ui_server.shutdown(); ui_server.server_close()

    print("== JUnit error/skipped 不得算通过 ==")
    with tempfile.TemporaryDirectory() as td:
        xml = Path(td) / "junit.xml"
        xml.write_text(
            '<testsuite tests="3">'
            '<testcase name="ok" time="0.1"/>'
            '<testcase name="err" time="0.1"><error message="boom"/></testcase>'
            '<testcase name="skip" time="0.1"><skipped message="not now"/></testcase>'
            '</testsuite>', encoding="utf-8")
        rows = APITester._parse_junit(xml)
        statuses = {r["name"]: r["status"] for r in rows}
        check("JUnit passed/error/skipped 正确解析", statuses == {"ok": "passed", "err": "error", "skip": "skipped"}, str(statuses))

    print(f"\nFAILURE INJECTION VERIFY: {PASS} passed, 0 failed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
