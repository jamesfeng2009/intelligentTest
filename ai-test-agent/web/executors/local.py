"""LocalProcessExecutor（P2-1 框架版）：本机子进程执行驱动。

封装：
  * 五期 `web/script_sandbox.run_script_sandbox`（五层防护的 Python 脚本执行）；
  * 六期浏览器回放：仓库当前尚未提供 `playwright_runner`，
    这里先定义 `BrowserReplayRunner` 接口桩（TODO 接入），保持上层编排零改动。

框架版约定：
  * 运行记录落进程内注册表（dict），status/logs 可读；
    TODO：接入 SQLite/PG 持久化（与现有 web/models 对齐）；
  * 不连任何远端，不产容器。
"""
from __future__ import annotations

import time
import uuid
from typing import Any

from ..script_sandbox import run_script_sandbox
from .base import ExecutorDriver, ExecutorError


# ---------------------------------------------------------------------------
# 六期浏览器回放：优先复用真实 playwright_runner；不存在则退化为接口桩。
# ---------------------------------------------------------------------------
def _load_playwright_runner():
    """动态 import web.playwright_runner.run_script；模块不存在则返回 None。"""
    try:
        from .. import playwright_runner as _pw
        return getattr(_pw, "run_script")
    except Exception:  # noqa: BLE001  模块缺失/依赖不全 → 用桩
        return None


class BrowserReplayRunner:
    """浏览器回放执行器。

    仓库已提供 `web/playwright_runner.run_script`（P0-4，双通道 JS/Python 沙箱回放），
    本类直接把 case/run_cfg 翻译过去；若该模块在某环境缺失，则退化为 simulated 桩。
    """

    name = "browser-replay"

    def __init__(self) -> None:
        self._real = _load_playwright_runner()

    def run(self, case_steps: list[dict[str, Any]], run_cfg: dict[str, Any]) -> dict[str, Any]:
        if self._real is not None:
            code = str(run_cfg.get("browser_code") or run_cfg.get("code") or "")
            # case_steps 无现成脚本时退化为标记，避免空跑
            if not code and case_steps:
                code = "".join(f"# step {i}: {s}\n" for i, s in enumerate(case_steps))
            try:
                rep = self._real(
                    code,
                    language=str(run_cfg.get("language", "python")),
                    base_url=str(run_cfg.get("base_url", "")),
                    headless=bool(run_cfg.get("headless", True)),
                    timeout=float(run_cfg.get("timeout", 60.0)),
                )
                return {
                    "status": rep.get("status", "simulated"),
                    "channel": rep.get("channel", ""),
                    "exit_code": rep.get("exit_code"),
                    "logs": rep.get("logs", []),
                    "evidence": rep.get("artifacts", {}),
                    "duration_ms": rep.get("duration_ms", 0),
                }
            except Exception as e:  # noqa: BLE001  真实回放出错也不影响框架闭环
                return {"status": "error", "todo": f"playwright_runner 调用失败: {e}",
                        "evidence": []}
        # 桩：playwright_runner 不可用
        return {
            "status": "simulated",
            "todo": "playwright_runner 不可用，按框架版模拟",
            "steps": len(case_steps or []),
            "evidence": [],
        }


# ---------------------------------------------------------------------------
# LocalProcessExecutor
# ---------------------------------------------------------------------------
class LocalProcessExecutor(ExecutorDriver):
    """本机子进程执行器：脚本走五层沙箱，浏览器回放走桩。"""

    name = "local"
    kind = "process"
    label = "本机进程执行器（五层沙箱）"
    phase = "framework"
    requires_cluster = False

    def __init__(self) -> None:
        self._runs: dict[str, dict[str, Any]] = {}
        self._browser = BrowserReplayRunner()

    # ---- ExecutorDriver 接口 ----
    def submit(self, script: str, run_cfg: dict[str, Any] | None = None) -> str:
        run_cfg = dict(run_cfg or {})
        run_id = f"local-{uuid.uuid4().hex[:12]}"
        mode = str(run_cfg.get("mode", "script"))

        t0 = time.perf_counter()
        if mode == "browser_replay":
            # 六期浏览器回放（当前为桩）
            rep = self._browser.run(run_cfg.get("case_steps") or [], run_cfg)
            rec = {
                "run_id": run_id, "driver": self.name, "mode": mode,
                "status": rep.get("status", "simulated"),
                "stdout": "", "stderr": rep.get("todo", ""),
                "exit_code": 0, "result": rep,
                "duration_ms": int((time.perf_counter() - t0) * 1000),
            }
        else:
            timeout = float(run_cfg.get("timeout", 30.0))
            mem_limit = int(run_cfg.get("mem_limit", 64 * 1024 * 1024))
            r = run_script_sandbox(script or "", timeout=timeout, mem_limit=mem_limit)
            rec = {
                "run_id": run_id, "driver": self.name, "mode": "script",
                "status": r["status"], "ok": r.get("ok", False),
                "stdout": r["stdout"], "stderr": r["stderr"],
                "exit_code": r["returncode"], "layer": r.get("layer"),
                "workdir": r.get("workdir"),
                "duration_ms": r.get("duration_ms", 0),
            }
        self._runs[run_id] = rec
        return run_id

    def status(self, run_id: str) -> dict[str, Any]:
        rec = self._runs.get(run_id)
        if rec is None:
            raise ExecutorError(f"未知 run_id: {run_id}", status="invalid_input")
        return {k: rec[k] for k in ("run_id", "driver", "mode", "status",
                                    "ok", "exit_code", "layer", "duration_ms") if k in rec}

    def logs(self, run_id: str) -> dict[str, Any]:
        rec = self._runs.get(run_id)
        if rec is None:
            raise ExecutorError(f"未知 run_id: {run_id}", status="invalid_input")
        return {
            "run_id": run_id,
            "stdout": rec.get("stdout", ""),
            "stderr": rec.get("stderr", ""),
            "workdir": rec.get("workdir"),
            "artifacts": (rec.get("result") or {}).get("evidence", []),
        }

    def todo_note(self) -> str:
        return (
            "框架版：本机五层沙箱脚本真实可跑；浏览器回放优先复用 web/playwright_runner"
            "（P0-4 双通道沙箱），缺失时退化为 simulated 桩；运行记录暂存内存，待接 SQLite/PG。"
        )
