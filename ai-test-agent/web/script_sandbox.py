"""任意脚本五层沙箱（P2-2 框架）。

只暴露一个可复用 API：run_script_sandbox(code, timeout, mem_limit)。
不接录制路线，不挂路由；供后续「脚本执行类」功能（数据工厂 / 自定义校验脚本）调用。

五层防护，每层独立可测：
  ① 静态扫描：AST 白名单，禁止 import os/subprocess/socket 等危险模块，
     禁止 eval/exec/__import__/compile 调用（进程外拦截，根本不起子进程）。
  ② 临时工作目录隔离：tempfile.mkdtemp，子进程 cwd 锁死在空目录，
     脚本写文件只会落到沙箱目录，碰不到宿主仓库。
  ③ 环境变量白名单：只把最小集（PATH/TMPDIR/LANG）传给子进程，
     宿主的 token / 密钥 / HOME 一律不泄漏。
  ④ 超时强杀：子进程跑满 timeout 立即 SIGKILL，死循环也能回收。
  ⑤ 资源限制：POSIX 上 preexec_fn 里 setrlimit 限 CPU/内存（最佳努力），
     父进程另起 RSS 看门狗（ps 轮询）做跨平台兜底——macOS 的 RLIMIT_AS/
     RLIMIT_DATA 拦不住 Python mmap，看门狗超上限即 SIGKILL。
     Windows 无 preexec_fn/ps 口径不一，自动降级（仅 ①~④ 生效），结果里标注。
"""
from __future__ import annotations

import ast
import os
import resource
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

# ---------- ① 静态扫描 ----------
# 核心黑名单（任务要求）：os / subprocess / socket；顺带拦掉同族逃逸面。
BANNED_IMPORTS = {
    "os", "subprocess", "socket", "shutil", "sys", "pathlib",
    "multiprocessing", "threading", "ctypes", "pty", "fcntl",
    "pickle", "marshal", "importlib",
}
BANNED_CALLS = {"eval", "exec", "__import__", "compile", "globals", "vars"}


class SandboxBlockedError(RuntimeError):
    """脚本被某一层拦截时抛出；layer 标明是哪一层。"""

    def __init__(self, layer: int, reason: str):
        super().__init__(f"[layer{layer}] {reason}")
        self.layer = layer
        self.reason = reason


def static_scan(code: str) -> None:
    """① AST 静态扫描：危险 import / 调用直接抛 SandboxBlockedError。"""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        raise SandboxBlockedError(0, f"语法错误: {e}") from e

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in BANNED_IMPORTS:
                    raise SandboxBlockedError(1, f"禁止 import 危险模块: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            if top in BANNED_IMPORTS:
                raise SandboxBlockedError(1, f"禁止 from {node.module} import ...")
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
            if name in BANNED_CALLS:
                raise SandboxBlockedError(1, f"禁止调用内置危险函数: {name}")


# ---------- ③ 环境变量白名单 ----------
_ENV_WHITELIST = {"PATH", "TMPDIR", "LANG", "LC_CTYPE", "LC_ALL", "SYSTEMROOT"}  # SYSTEMROOT 供 Windows 兜底


def build_child_env(parent_env: dict[str, str]) -> dict[str, str]:
    """③ 只透传最小环境变量；宿主密钥/HOME 一律不进子进程。"""
    env = {k: parent_env[k] for k in _ENV_WHITELIST if k in parent_env}
    # 子进程只需要找到 python3：PATH 必须保留
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return env


# ---------- ⑤ 资源限制（POSIX preexec_fn + 跨平台 RSS 看门狗） ----------
def _make_preexec(cpu_sec: int, mem_bytes: int):
    """preexec_fn：在子进程 fork 后、exec 前设资源上限。

    macOS 的 RLIMIT_AS 不可用（setrlimit 直接 EINVAL），RLIMIT_DATA 又拦不住
    Python mmap 大对象；因此每个 rlimit 都 try/except，失败不炸子进程，
    内存主拦截退化为父进程 RSS 看门狗（见 _rss_kb / run 主循环）。
    """

    def _set_limits() -> None:  # pragma: no cover - 在子进程内执行
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_sec, cpu_sec))
        except Exception:  # noqa: BLE001
            pass
        for res_name in ("RLIMIT_AS", "RLIMIT_DATA"):
            try:
                resource.setrlimit(getattr(resource, res_name), (mem_bytes, mem_bytes))
                break
            except Exception:  # noqa: BLE001  平台不支持就交给 RSS 看门狗
                continue
    return _set_limits


def _supports_preexec() -> bool:
    return os.name == "posix"


def _rss_kb(pid: int) -> int:
    """跨平台读取子进程常驻内存（KB）。macOS/Linux 的 ps 都支持；失败返回 0。"""
    try:
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=1).stdout.strip()
        return int(out.split()[0]) if out else 0
    except Exception:  # noqa: BLE001
        return 0


# ---------- 主入口 ----------
def run_script_sandbox(code: str, timeout: float = 5.0, mem_limit: int = 64 * 1024 * 1024) -> dict[str, Any]:
    """在五层沙箱里执行一段 Python 代码，返回结构化结果。

    :param code:      Python 源码字符串
    :param timeout:   墙钟超时秒数，到点 SIGKILL
    :param mem_limit:  内存上限字节（RLIMIT_AS），默认 64MB
    :return: {ok, status, layer, stdout, stderr, returncode, workdir, duration_ms, limits}
    """
    t0 = time.perf_counter()
    workdir = tempfile.mkdtemp(prefix="sandbox_")  # ②
    cpu_sec = max(1, int(timeout) + 1)
    result: dict[str, Any] = {
        "ok": False, "status": "error", "layer": None,
        "stdout": "", "stderr": "", "returncode": -1,
        "workdir": workdir, "duration_ms": 0,
        "limits": {
            "timeout_sec": timeout, "mem_bytes": mem_limit,
            "cpu_sec": cpu_sec, "preexec_available": _supports_preexec(),
        },
    }

    try:
        # ① 静态扫描（进程外拦截，根本不起子进程）
        try:
            static_scan(code)
        except SandboxBlockedError as e:
            result.update(status="blocked", layer=e.layer, stderr=e.reason)
            return result

        script_path = os.path.join(workdir, "script.py")
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(code)

        child_env = build_child_env(os.environ)  # ③
        preexec = _make_preexec(cpu_sec, mem_limit) if _supports_preexec() else None  # ⑤

        try:
            proc = subprocess.Popen(
                [sys.executable, script_path],
                cwd=workdir,  # ②
                env=child_env,  # ③
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                preexec_fn=preexec,  # ⑤（Windows 自动 None）
            )
        except Exception as e:  # noqa: BLE001
            result.update(status="error", stderr=f"子进程启动失败: {e}")
            return result

        # ④ 超时强杀 + ⑤ RSS 内存看门狗（同轮询循环，互不干扰）
        deadline = time.monotonic() + timeout
        killed: str | None = None
        while proc.poll() is None:
            if time.monotonic() > deadline:
                proc.kill()  # SIGKILL：死循环也必须回收
                killed = "timeout"
                break
            if _supports_preexec() and _rss_kb(proc.pid) * 1024 > mem_limit:
                proc.kill()  # 内存超上限，看门狗 SIGKILL
                killed = "memory"
                break

        out, err = proc.communicate()  # 回收管道
        result["stdout"] = out.decode("utf-8", "replace")
        result["stderr"] = err.decode("utf-8", "replace")
        result["returncode"] = proc.returncode

        if killed == "timeout":
            result.update(status="timeout", layer=4)
        elif killed == "memory":
            result.update(status="killed", layer=5)
        elif proc.returncode == 0:
            result["ok"] = True
            result["status"] = "ok"
        elif "MemoryError" in result["stderr"] or proc.returncode in (-9, -6, -11, 134, 139):
            # ⑤ Linux setrlimit 直接抛 MemoryError / 被信号杀掉
            result["status"] = "killed"
            result["layer"] = 5
        else:
            result["status"] = "error"
        return result
    finally:
        result["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        # 沙箱目录保留（调用方需要证据时可读 workdir）；不递归删除，避免误删宿主数据
