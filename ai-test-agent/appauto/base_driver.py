"""APP 自动化驱动抽象基类（P2-1 框架桩）。

设计目标：
- 对上层（用例编排 / 运行器）只暴露统一动作语义：connect / click / input /
  assert_exists / screenshot / swipe，不关心底层是 Airtest 真机还是桩。
- 每次动作都落一条结构化日志（timestamp / action / target / status / evidence），
  即使在「无真机」降级模式下也产出完整证据骨架，便于前端展示与报告追溯。
- 真实接入时，只需写一个子类把动作翻译成 airtest.core.api 调用即可，
  上层运行逻辑（run_steps）零改动。
"""
from __future__ import annotations

import abc
import time
from dataclasses import dataclass, field
from typing import Any


class DriverError(RuntimeError):
    """驱动层统一异常（断言失败 / 设备断开 / 动作超时）。"""


@dataclass
class StepEvidence:
    """单步动作的结构化证据（桩模式与真机模式同构）。"""

    seq: int
    action: str
    target: dict[str, Any] = field(default_factory=dict)
    status: str = "pending"          # passed / failed / skipped
    duration_ms: int = 0
    screenshot: str = ""              # 真机截图产物 key；桩模式为空串
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "action": self.action,
            "target": self.target,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "screenshot": self.screenshot,
            "note": self.note,
        }


class BaseDriver(abc.ABC):
    """APP 驱动抽象接口。子类实现六个原子动作；本类负责结构化日志与计时。"""

    #: 子类覆盖："real"（已连真机）或 "simulated"（桩降级）
    mode: str = "simulated"
    #: 设备序列号（连接后回填）
    serial: str = ""

    def __init__(self) -> None:
        self.evidences: list[StepEvidence] = []
        self._seq = 0

    # ---------- 子类实现的原子动作 ----------
    @abc.abstractmethod
    def connect(self, serial: str) -> None:
        """连接设备（adb / airtest connect）。"""

    @abc.abstractmethod
    def click(self, target: dict[str, Any]) -> None:
        """点击：target 形如 {"text": "登录"} / {"image": "btn.png"} / {"pos": [0.5, 0.5]}。"""

    @abc.abstractmethod
    def input_text(self, target: dict[str, Any], text: str) -> None:
        """在 target 定位的输入框输入文本。"""

    @abc.abstractmethod
    def assert_exists(self, target: dict[str, Any], timeout: float = 5.0) -> None:
        """断言元素存在；不存在抛 DriverError。"""

    @abc.abstractmethod
    def screenshot(self) -> str:
        """截屏，返回产物 key（桩模式返回空串）。"""

    @abc.abstractmethod
    def swipe(self, start: list[float], end: list[float], duration: float = 0.3) -> None:
        """滑动：start/end 为归一化坐标 [x, y]（0~1）。"""

    # ---------- 模板方法：统一计时 + 结构化证据 ----------
    def _record(self, action: str, target: dict[str, Any], fn) -> Any:
        self._seq += 1
        ev = StepEvidence(seq=self._seq, action=action, target=dict(target or {}))
        t0 = time.perf_counter()
        try:
            ret = fn()
            ev.status = "passed"
            if action == "screenshot" and isinstance(ret, str):
                ev.screenshot = ret
        except DriverError as e:
            ev.status = "failed"
            ev.note = str(e)
            raise
        except Exception as e:  # noqa: BLE001  真机驱动异常统一归一化
            ev.status = "failed"
            ev.note = f"{type(e).__name__}: {e}"
            raise DriverError(ev.note) from e
        finally:
            ev.duration_ms = int((time.perf_counter() - t0) * 1000)
            self.evidences.append(ev)
        return ret

    # ---------- 对外封装（自动落证据） ----------
    def do_click(self, target: dict[str, Any]) -> None:
        self._record("click", target, lambda: self.click(target))

    def do_input(self, target: dict[str, Any], text: str) -> None:
        self._record("input", {**(target or {}), "text": text}, lambda: self.input_text(target, text))

    def do_assert_exists(self, target: dict[str, Any], timeout: float = 5.0) -> None:
        self._record("assert_exists", target, lambda: self.assert_exists(target, timeout))

    def do_screenshot(self) -> str:
        return self._record("screenshot", {}, lambda: self.screenshot())

    def do_swipe(self, start: list[float], end: list[float]) -> None:
        self._record("swipe", {"start": start, "end": end}, lambda: self.swipe(start, end))

    def evidence_dump(self) -> dict[str, Any]:
        """汇总本次会话全部证据（供 AppRun.result 落库）。"""
        return {
            "driver_mode": self.mode,
            "serial": self.serial,
            "steps": [ev.to_dict() for ev in self.evidences],
            "passed": sum(1 for ev in self.evidences if ev.status == "passed"),
            "failed": sum(1 for ev in self.evidences if ev.status == "failed"),
        }


def run_steps(driver: BaseDriver, steps: list[dict[str, Any]]) -> dict[str, Any]:
    """用例步骤解释器：按顺序执行，单步失败即中止并返回结构化结果。

    step 协议（dict）：
      {"action": "click",        "target": {...}}
      {"action": "input",         "target": {...}, "text": "admin"}
      {"action": "assert_exists", "target": {...}, "timeout": 5}
      {"action": "swipe",        "start": [x,y], "end": [x,y]}
      {"action": "screenshot"}
    """
    if not isinstance(steps, list):
        raise DriverError("steps 必须是数组")

    t0 = time.perf_counter()
    try:
        for raw in steps:
            action = str(raw.get("action", "")).lower()
            if action == "click":
                driver.do_click(raw.get("target") or {})
            elif action == "input":
                driver.do_input(raw.get("target") or {}, str(raw.get("text", "")))
            elif action == "assert_exists":
                driver.do_assert_exists(raw.get("target") or {}, float(raw.get("timeout", 5.0)))
            elif action == "swipe":
                driver.do_swipe(list(raw.get("start") or [0.5, 0.8]), list(raw.get("end") or [0.5, 0.2]))
            elif action == "screenshot":
                driver.do_screenshot()
            else:
                # 未知动作：记一条 skipped 证据，不阻断（向前兼容新动作）
                driver._seq += 1  # noqa: SLF001
                ev = StepEvidence(seq=driver._seq, action=action or "unknown",
                                  target=dict(raw), status="skipped",
                                  note="未识别动作（框架版桩）")
                driver.evidences.append(ev)
        overall = "passed"
    except DriverError as e:
        overall = "failed"
        # 失败原因已记入最后一条 evidence

    dump = driver.evidence_dump()
    dump.update({
        "status": overall,
        "total_steps": len(steps),
        "duration_ms": int((time.perf_counter() - t0) * 1000),
    })
    return dump
