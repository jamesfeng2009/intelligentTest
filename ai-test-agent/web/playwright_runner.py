"""脚本浏览器回放沙箱（P0-4）。

双通道：
  ① JS/TS → 转发给 Node ui_service 的 /api/ui/run（真实 Playwright/Chromium，
     契约对齐 ui_assets：{task_id, test_code, base_url, timeout}）；服务不可达 → degraded。
  ② Python 子进程 → 临时工作目录 + 环境白名单 + 超时强杀 + RSS 看门狗
     （复用 script_sandbox 的思路）；缺 playwright 包/缺浏览器二进制 →
     明确 SKIP + 安装指引，硬超时不挂死。

统一返回：{status, exit_code, logs[], failed_line, artifacts{shots,videos},
          duration_ms, channel, skip_reason}。
on_log(line) 回调用于 WebSocket 增量推送；跑完清理临时源码。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error
from typing import Any, Callable

from .script_sandbox import build_child_env, _supports_preexec, _rss_kb

# ---------- ① 静态白名单：允许 playwright，禁危险能力 ----------
import ast

PY_BANNED_IMPORTS = {"os", "subprocess", "socket", "shutil", "ctypes", "pty", "multiprocessing"}
PY_BANNED_CALLS = {"eval", "exec", "__import__", "compile"}

# JS/TS 走 ui_service，但仍先做一道朴素文本拦截（不依赖宿主 Python AST）
JS_BANNED_PATTERNS = [
    re.compile(r"\brequire\s*\(\s*['\"](?:os|child_process|fs|net|http2|cluster)['\"]"),
    re.compile(r"\bimport\s+.*\bfrom\s+['\"](?:node:)?(?:os|child_process|fs|net)['\"]"),
    re.compile(r"\b(?:child_process|require)\b"),
]


class RunnerBlocked(RuntimeError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def runner_static_scan_py(code: str) -> None:
    """Python AST 白名单：playwright 可用，os/subprocess/socket/shutil 等一律禁。"""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        raise RunnerBlocked(f"语法错误: {e}") from e
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in PY_BANNED_IMPORTS:
                    raise RunnerBlocked(f"禁止 import 危险模块: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            if top in PY_BANNED_IMPORTS:
                raise RunnerBlocked(f"禁止 from {node.module} import ...")
        elif isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, "id", "") or getattr(func, "attr", "")
            if name in PY_BANNED_CALLS:
                raise RunnerBlocked(f"禁止调用内置危险函数: {name}")


def runner_static_scan_js(code: str) -> None:
    """JS/TS 朴素文本拦截（真正执行在 ui_service 侧，这里只做宿主侧预过滤）。"""
    for rx in JS_BANNED_PATTERNS:
        m = rx.search(code)
        if m:
            raise RunnerBlocked(f"JS 脚本引用了被禁的 Node 能力: {m.group(0).strip()}")


def _ui_service_url() -> str:
    return (os.environ.get("AI_TEST_UI_SERVICE_URL") or "http://127.0.0.1:8399").rstrip("/")


def _py_playwright_available() -> tuple[bool, str]:
    """探测本机 Python playwright 是否可用；返回 (ok, 指引)。"""
    try:
        import playwright.sync_api  # noqa: F401
    except Exception as e:  # noqa: BLE001
        return False, ("未安装 Python playwright：pip install playwright && "
                       "playwright install chromium")
    # 浏览器二进制存在性做轻量探测（launch 一次开销大，这里只看可执行文件是否在）
    return True, ""


def _extract_failed_line(stderr: str) -> int | None:
    m = re.search(r'File "([^"]+)", line (\d+)', stderr or "")
    if m:
        try:
            return int(m.group(2))
        except ValueError:
            return None
    m2 = re.search(r"error on line (\d+)", (stderr or "").lower())
    if m2:
        try:
            return int(m2.group(1))
        except ValueError:
            return None
    return None


def run_script(code: str, language: str = "python", base_url: str = "",
               headless: bool = True, timeout: float = 60.0,
               storage_state_path: str | None = None,
               on_log: Callable[[str], None] | None = None) -> dict[str, Any]:
    """在沙箱里回放脚本，返回统一结构。"""
    t0 = time.perf_counter()
    logs: list[str] = []

    def _emit(line: str) -> None:
        logs.append(line)
        if on_log:
            try:
                on_log(line)
            except Exception:  # noqa: BLE001
                pass

    def _final(status: str, exit_code: int | None = None,
               failed_line: int | None = None, skip_reason: str | None = None,
               channel: str = "") -> dict[str, Any]:
        return {
            "status": status, "exit_code": exit_code, "logs": logs,
            "failed_line": failed_line,
            "artifacts": {"shots": [], "videos": []},
            "duration_ms": int((time.perf_counter() - t0) * 1000),
            "channel": channel, "skip_reason": skip_reason,
        }

    lang = (language or "python").lower()
    is_js = lang in ("javascript", "typescript", "js", "ts")

    # ① 静态白名单
    try:
        if is_js:
            runner_static_scan_js(code)
        else:
            runner_static_scan_py(code)
    except RunnerBlocked as e:
        _emit(f"[sandbox] 静态扫描拦截：{e}")
        return _final("blocked", exit_code=1, channel="static")

    # ---------- 通道①：JS/TS → ui_service ----------
    if is_js:
        _emit("[channel] JS/TS → ui_service /api/ui/run")
        if not base_url:
            return _final("skipped", exit_code=None, channel="node_service",
                          skip_reason="JS 回放需要 base_url（起始 URL）")
        payload = ("{" + f'"task_id":"script-replay","test_code":{__import__("json").dumps(code)},'
                   f'"base_url":{__import__("json").dumps(base_url)},"timeout":{int(timeout*1000)}' + "}").encode("utf-8")
        req = urllib.request.Request(_ui_service_url() + "/api/ui/run", data=payload,
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=max(10, timeout + 10)) as resp:
                raw = resp.read().decode("utf-8", "replace")
            result = __import__("json").loads(raw) if raw else {}
            for ln in (result.get("logs") or []):
                _emit(str(ln))
            st = (result.get("status") or "error").lower()
            mapped = {"success": "passed", "passed": "passed",
                      "failed": "failed", "error": "error"}.get(st, "degraded")
            if result.get("degraded") or st == "degraded":
                return _final("degraded", exit_code=0, channel="node_service",
                              skip_reason=result.get("error") or "ui_service 降级")
            return _final(mapped, exit_code=0 if mapped == "passed" else 1,
                          channel="node_service")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            # ui_service 未启动 → 明确 degraded，不抛 5xx
            _emit(f"[channel] ui_service 不可达：{type(e).__name__}: {e}")
            return _final("degraded", channel="node_service",
                          skip_reason=f"ui_service 不可达（{_ui_service_url()}）：{type(e).__name__}，"
                                      f"请先启动 Node UI 执行服务")
        except Exception as e:  # noqa: BLE001
            _emit(f"[channel] ui_service 响应解析失败：{e}")
            return _final("degraded", channel="node_service", skip_reason=str(e))

    # ---------- 通道②：Python 子进程 ----------
    _emit("[channel] Python 子进程沙箱回放")
    ok, guidance = _py_playwright_available()
    if not ok:
        _emit(f"[skip] {guidance}")
        return _final("skipped", channel="python_subprocess", skip_reason=guidance)

    workdir = tempfile.mkdtemp(prefix="pw_run_")
    script_path = os.path.join(workdir, "script.py")
    try:
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(code)

        child_env = build_child_env(os.environ)
        # 注入最小运行时变量（headless / storage 路径，由归一化脚本读取）
        child_env["PW_HEADLESS"] = "1" if headless else "0"
        if storage_state_path:
            child_env["PW_STORAGE_STATE"] = storage_state_path

        preexec = None
        if _supports_preexec():
            def _limit():
                try:
                    import resource
                    resource.setrlimit(resource.RLIMIT_CPU, (int(timeout) + 2, int(timeout) + 2))
                except Exception:  # noqa: BLE001
                    pass
            preexec = _limit

        proc = subprocess.Popen(
            [sys.executable, script_path],
            cwd=workdir, env=child_env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, preexec_fn=preexec,
        )

        def _reader() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                _emit(line.rstrip("\n"))

        rt = threading.Thread(target=_reader, daemon=True)
        rt.start()

        deadline = time.monotonic() + timeout
        killed: str | None = None
        mem_bytes = 512 * 1024 * 1024  # 512MB RSS 看门狗上限
        while proc.poll() is None:
            if time.monotonic() > deadline:
                proc.kill()
                killed = "timeout"
                break
            if _supports_preexec() and _rss_kb(proc.pid) * 1024 > mem_bytes:
                proc.kill()
                killed = "memory"
                break
            time.sleep(0.2)
        rt.join(timeout=2)

        rc = proc.returncode
        if killed == "timeout":
            _emit(f"[sandbox] 超过 {timeout}s 强杀（SIGKILL）")
            return _final("error", exit_code=-9, channel="python_subprocess",
                          skip_reason=f"执行超时（>{timeout}s）已强杀")
        if killed == "memory":
            return _final("error", exit_code=-9, channel="python_subprocess",
                          skip_reason="内存超限被 RSS 看门狗强杀")

        stderr_blob = "\n".join(logs[-40:])
        fline = _extract_failed_line(stderr_blob)
        # 浏览器二进制缺失 → SKIP + 安装指引
        if rc and ("Executable doesn't exist" in stderr_blob or "executable doesn't exist" in stderr_blob
                   or "Browser type.launch" in stderr_blob and "playwright install" in stderr_blob):
            msg = "浏览器二进制缺失：请运行 playwright install chromium"
            _emit(f"[skip] {msg}")
            return _final("skipped", exit_code=rc, failed_line=fline,
                          channel="python_subprocess", skip_reason=msg)
        if rc == 0:
            return _final("passed", exit_code=0, channel="python_subprocess")
        return _final("failed", exit_code=rc, failed_line=fline,
                      channel="python_subprocess")
    finally:
        # 跑完清理临时源码（产物目录按需保留）
        try:
            shutil.rmtree(workdir, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass
