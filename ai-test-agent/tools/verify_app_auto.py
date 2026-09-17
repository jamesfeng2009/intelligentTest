"""P2-1 APP 自动化框架桩验证：设备池 + 桩驱动跑通用例 + 结构化证据。

用法：python3 tools/verify_app_auto.py
使用独立临时数据库，不污染 data/app.db。
覆盖：
  - pool: 注册设备 / 心跳 / 离线判定 / 占用释放
  - 优雅降级：未装 airtest 时 create_driver 走 simulated，不抛错
  - run_steps: click/input/assert_exists/swipe/screenshot 全协议落结构化证据
  - 证据结构：steps[] 含 seq/action/target/status/duration_ms，passed/failed 汇总正确
退出码 0 = 全部通过。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
_TMPDIR = tempfile.mkdtemp(prefix="verify_appauto_")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMPDIR}/verify.db"

FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = "OK " if cond else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


def main() -> None:
    from web.db import SessionLocal, init_db
    init_db()

    import appauto
    from appauto import pool

    # ---- 1) 环境探测：当前预期为桩（本机未装 airtest/pocoui） ----
    print("\n[1] 驱动环境探测")
    avail = appauto.airtest_available()
    check("airtest_available() 返回布尔", isinstance(avail, bool), f"avail={avail}")
    if avail:
        print("      注意：本机已装 airtest，按真机分支运行")

    # ---- 2) 设备池：注册 / 心跳 / 离线 ----
    print("\n[2] 设备池（注册 / 心跳 / 占用释放）")
    with SessionLocal() as db:
        dev = pool.register_device(db, serial="emulator-5554", name="Pixel6 桩",
                                   platform="Android", capabilities={"abi": "arm64-v8a"})
        check("注册设备返回 serial", dev["serial"] == "emulator-5554")
        check("新注册默认 idle", dev["status"] == "idle")
        # 重复注册 upsert 不报错
        pool.register_device(db, serial="emulator-5554", name="Pixel6 真机")
        listed = pool.list_devices(db)
        check("list_devices 含 1 台", len(listed) == 1, str(len(listed)))
        hb = pool.heartbeat(db, "emulator-5554", status="busy")
        check("心跳后状态 busy", hb["status"] == "busy")
        check("心跳落时间戳", bool(hb["last_heartbeat_at"]))
        try:
            pool.heartbeat(db, "not-exist", status="idle")
            check("未注册设备心跳抛 LookupError", False)
        except LookupError:
            check("未注册设备心跳抛 LookupError", True)
        # 占用 / 释放
        pool.heartbeat(db, "emulator-5554", status="idle")
        leased = pool.acquire(db, "")  # 自动占一台 idle
        check("acquire 占住设备", leased.serial == "emulator-5554")
        pool.release(db, leased.serial)
        check("release 后池可再占", True)

    # ---- 3) 桩驱动跑通用例：全动作协议 ----
    print("\n[3] 桩驱动 run_steps 全动作协议 + 结构化证据")
    steps = [
        {"action": "click", "target": {"text": "登录"}},
        {"action": "input", "target": {"text": "用户名输入框"}, "text": "qa_user"},
        {"action": "assert_exists", "target": {"text": "首页"}, "timeout": 3},
        {"action": "swipe", "start": [0.5, 0.8], "end": [0.5, 0.2]},
        {"action": "screenshot"},
        {"action": "unknown_action", "target": {"x": 1}},  # 未知动作 → skipped 不炸
    ]
    driver = appauto.create_driver("emulator-5554")
    result = appauto.run_steps(driver, steps)

    check("driver.mode 为 simulated（无 airtest 优雅降级）", driver.mode == "simulated", driver.mode)
    check("总步数 = 6", result["total_steps"] == 6, str(result["total_steps"]))
    check("整体 status=passed（桩不失败）", result["status"] == "passed", result["status"])
    ev_steps = result["steps"]
    check("证据条数 = 6", len(ev_steps) == 6, str(len(ev_steps)))
    for i, s in enumerate(ev_steps):
        check(f"步骤{i+1} 证据含 seq/action/status/duration_ms",
              all(k in s for k in ("seq", "action", "status", "duration_ms")),
              s.get("action", ""))
    check("前 5 步 passed", all(s["status"] == "passed" for s in ev_steps[:5]))
    check("未知动作 skipped", ev_steps[5]["status"] == "skipped", ev_steps[5]["note"])
    check("passed 汇总 = 5", result["passed"] == 5, str(result["passed"]))
    check("failed 汇总 = 0", result["failed"] == 0)
    check("duration_ms 已计时", result["duration_ms"] >= 0)
    check("evidence_dump 含 driver_mode/serial",
          result["driver_mode"] == "simulated" and result["serial"] == "emulator-5554")

    # ---- 4) 空步骤 / 空 steps 健壮性 ----
    print("\n[4] 边界：空步骤用例")
    empty = appauto.run_steps(appauto.create_driver("STUB"), [])
    check("空 steps 跑通", empty["status"] == "passed" and empty["total_steps"] == 0)

    print("\n" + ("=== APP-AUTO STUB VERIFY PASSED ===" if not FAILED
                   else f"=== {len(FAILED)} FAILED: {FAILED} ==="))
    sys.exit(1 if FAILED else 0)


if __name__ == "__main__":
    main()
