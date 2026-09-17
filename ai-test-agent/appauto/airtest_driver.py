"""Airtest 驱动实现（P2-1 框架桩）。

import airtest 失败时**优雅降级**为桩模式：
- 不抛错、不崩服务；
- 每个动作照常记录一条结构化证据（status=passed，note 标注 simulated）；
- driver.mode == "simulated"，上层运行器据此在返回里显式声明 status="simulated"。

真实接入 airtest 后（pip install airtest pocoui），本类的 real 分支会接管，
上层 / 前端 / 证据结构零改动。
"""
from __future__ import annotations

from typing import Any

from .base_driver import BaseDriver, DriverError, run_steps  # noqa: F401  便于外部 re-export

# 延迟探测 airtest：未安装时整个进程不崩，仅走桩
try:  # pragma: no cover - 取决于运行环境是否装了 airtest
    from airtest.core.api import (  # type: ignore
        assert_exists as _air_assert_exists,
        connect_device as _air_connect,
        sleep as _air_sleep,
        swipe as _air_swipe,
        touch as _air_touch,
        text as _air_text,
    )
    from airtest.core.cv import Template  # type: ignore

    _AIRTEST_AVAILABLE = True
except Exception:  # noqa: BLE001  ImportError 及其任何副作用都按「无真机」处理
    _AIRTEST_AVAILABLE = False


def airtest_available() -> bool:
    """供路由 / 前端探测：当前环境是否具备真机驱动能力。"""
    return _AIRTEST_AVAILABLE


def _normalize_target(target: dict[str, Any]):
    """把平台无关 target 翻译成 airtest Template / 坐标。

    - {"image": "login.png"} → Template("login.png")（需要截图素材目录）
    - {"pos": [x, y]}         → 绝对像素坐标（airtest touch 接受 (x, y)）
    - {"text": "登录"}         → 桩模式无法解析 OCR，直接透传（真机走 poco，见 TODO）
    """
    if not isinstance(target, dict):
        return target
    if "image" in target and _AIRTEST_AVAILABLE:
        try:
            return Template(str(target["image"]))
        except Exception:  # noqa: BLE001  Template 构造失败回退原样
            return target
    return target


class AirtestDriver(BaseDriver):
    """airtest 路线驱动；未装 airtest 时全量桩化。"""

    def __init__(self, screenshot_dir: str = "") -> None:
        super().__init__()
        self.screenshot_dir = screenshot_dir  # TODO(真机): 截图产物落盘目录
        self._device = None

    # ---------- 连接 ----------
    def connect(self, serial: str) -> None:
        self.serial = serial
        if not _AIRTEST_AVAILABLE:
            self.mode = "simulated"
            return
        try:  # pragma: no cover  无真机环境走不到
            # adb 序列号 → airtest 连接串：Android 为 Android://<serial>
            self._device = _air_connect(f"Android:///{serial}")
            self.mode = "real"
        except Exception as e:  # noqa: BLE001
            # 真机连接失败不抛 500：降级为桩，让用例骨架可跑通
            self.mode = "simulated"
            self._seq += 1
            from .base_driver import StepEvidence
            self.evidences.append(StepEvidence(
                seq=self._seq, action="connect", target={"serial": serial},
                status="failed", note=f"真机连接失败，降级桩模式：{e}",
            ))

    # ---------- 原子动作（real / simulated 双分支） ----------
    def click(self, target: dict[str, Any]) -> None:
        if not _AIRTEST_AVAILABLE:
            return  # 桩：动作记录由 _record 兜底
        _air_touch(_normalize_target(target))  # pragma: no cover

    def input_text(self, target: dict[str, Any], text: str) -> None:
        if not _AIRTEST_AVAILABLE:
            return
        _air_text(text)  # pragma: no cover

    def assert_exists(self, target: dict[str, Any], timeout: float = 5.0) -> None:
        if not _AIRTEST_AVAILABLE:
            return
        try:  # pragma: no cover
            _air_assert_exists(_normalize_target(target), timeout=timeout)
        except Exception as e:  # noqa: BLE001
            raise DriverError(f"断言元素不存在: {e}") from e

    def screenshot(self) -> str:
        if not _AIRTEST_AVAILABLE:
            return ""  # 桩：无产物
        # TODO(真机): snapshot() 落盘并返回 /storage/... key
        return ""  # pragma: no cover

    def swipe(self, start: list[float], end: list[float], duration: float = 0.3) -> None:
        if not _AIRTEST_AVAILABLE:
            return
        _air_swipe(tuple(start), tuple(end), duration=duration)  # pragma: no cover


def create_driver(serial: str = "") -> AirtestDriver:
    """工厂：按环境自动选择 real / simulated；路由与运行器统一入口。"""
    d = AirtestDriver()
    d.connect(serial or "STUB-SIMULATOR")
    return d
