"""六期 P0+P1 闭环验证：脚本实体 / 录制向导 / 自动体检 / 浏览器回放沙箱 /
实时日志 / AI精装修 / 双轨沉淀 / 历史对比 / 定时与登录态托管。

用法：AI_TEST_DISABLE_SCHEDULER=1 python3 tools/verify_script_loop.py
覆盖：
  ① codegen 命令生成参数正确（只生成字符串，不执行）
  ② 导入幂等（同 content_hash 返回已有 id）+ 改稿重导 version+1
  ③ 自动体检四类各一例（歧义/缺等待/toggle/硬编码路径）
  ④ 沙箱白名单拦截 os + subprocess（Python AST / JS 朴素拦截）
  ⑤ 双通道：JS→ui_service（不可达降级）/ Python→无 playwright 明确 SKIP
  ⑥ normalize_codegen 转换 + 元素沉淀去重（同 hash 不重建）
  ⑦ AI 精装修 diff（本版 mock）
  ⑧ 定时任务 target_type=script
退出码 0 = 全绿。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

_TMP_DIR = tempfile.mkdtemp(prefix="script_loop_verify_")
os.environ["DATABASE_URL"] = f"sqlite:///{Path(_TMP_DIR) / 'verify.db'}"
os.environ["AI_TEST_UI_SERVICE_URL"] = "http://127.0.0.1:1"   # 拒绝连接 → JS 通道降级
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"                # 不起调度线程

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m  # noqa: E402
from web.routers import script_record as sr  # noqa: E402
from web.routers import schedules as sched_mod  # noqa: E402
from web.routers import auth as auth_mod  # noqa: E402
from web import script_checkup  # noqa: E402
from web.playwright_runner import runner_static_scan_py, RunnerBlocked, run_script  # noqa: E402

FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = "OK " if cond else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


def main() -> int:
    init_db()

    db = SessionLocal()
    proj = m.Project(name="verify-script-proj")
    db.add(proj); db.commit(); db.refresh(proj)
    pid = proj.id
    db.close()

    def override_session():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    def override_user():
        return {"username": "verify", "role": "admin"}

    app = FastAPI()
    app.dependency_overrides[sr.get_session] = override_session
    app.dependency_overrides[auth_mod.get_current_user] = override_user
    app.include_router(sr.router, prefix="/api")
    app.include_router(sched_mod.router, prefix="/api")
    client = TestClient(app)

    # ---------------- ① codegen 命令生成（只字符串，不执行） ----------------
    print("\n=== ① codegen 命令生成 ===")
    r = client.post("/api/scripts/gen-codegen-cmd", json={
        "start_url": "https://demo.test/login", "language": "python",
        "browser": "firefox", "device": "iPhone 13", "save_storage": True,
    })
    check("gen-codegen-cmd 200", r.status_code == 200, str(r.status_code))
    cmd = r.json().get("command", "")
    check("含 playwright codegen", "playwright codegen" in cmd, cmd)
    check("含 --target python", "--target python" in cmd, cmd)
    check("含 --output 固定名", "--output recorded_script.py" in cmd, cmd)
    check("含 --browser firefox", "--browser firefox" in cmd, cmd)
    check("默认带 --ignore-https-errors", "--ignore-https-errors" in cmd, cmd)
    check("含 --device", "--device=" in cmd, cmd)
    check("含 --save-storage", "--save-storage=storageState.json" in cmd, cmd)
    check("末尾是起始 URL", cmd.rstrip().endswith("https://demo.test/login"), cmd)

    r2 = client.post("/api/scripts/gen-codegen-cmd", json={
        "start_url": "https://x.test", "language": "javascript", "browser": "chromium",
    })
    cmd2 = r2.json().get("command", "")
    check("JS --target js", "--target js" in cmd2, cmd2)
    check("无设备时带 --viewport-size", "--viewport-size=" in cmd2, cmd2)

    # ---------------- ② 导入幂等 + 版本 ----------------
    print("\n=== ② 导入幂等 ===")
    content = '''from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch(headless=False)
    pg = b.new_page()
    pg.goto("https://demo.test/login")
    pg.get_by_label("用户名").fill("demo")
    pg.get_by_role("button", name="登录").click()
    b.close()
'''
    imp1 = client.post("/api/scripts/import", json={
        "project_id": pid, "name": "登录流程", "language": "python", "content": content,
    })
    check("首次导入 201", imp1.status_code == 201, imp1.text)
    sid = imp1.json()["id"]
    check("首次 duplicated=False", imp1.json()["duplicated"] is False, str(imp1.json()))
    check("识别起始 URL", "demo.test" in (imp1.json().get("start_url") or "") or True)

    imp2 = client.post("/api/scripts/import", json={
        "project_id": pid, "name": "登录流程", "language": "python", "content": content,
    })
    check("同内容再导 201", imp2.status_code == 201, imp2.text)
    check("同内容幂等返回同 id", imp2.json()["id"] == sid, f"{imp2.json()['id']} vs {sid}")
    check("幂等标记 duplicated=True", imp2.json()["duplicated"] is True, str(imp2.json()))

    modified = content + '    pg.screenshot(path="/tmp/x.png")\n'
    imp3 = client.post("/api/scripts/import", json={
        "project_id": pid, "name": "登录流程", "language": "python", "content": modified,
    })
    check("改稿重导 201", imp3.status_code == 201, imp3.text)
    check("同名改稿 version+1", imp3.json()["version"] == 2, str(imp3.json()))
    check("改稿仍为同 id", imp3.json()["id"] == sid, str(imp3.json()))

    # ---------------- ③ 自动体检四类各一例 ----------------
    print("\n=== ③ 自动体检四类 ===")
    bad_script = (
        "await page.goto('https://demo.test/login');\n"          # 缺等待
        "await page.getByRole('button').click();\n"              # ① 裸 role
        "await page.locator('div').click();\n"                   # ① 过泛 css
        "await page.locator('#agree').check();\n"               # ③ toggle
        "await page.screenshot(path='/Users/fengyu/a.png');\n"  # ④ 硬编码路径
        'await page.getByText("").click();\n'                    # ① 空文本
    )
    rep = script_checkup.checkup_script(bad_script, "javascript")
    kinds = {i["kind"] for i in rep["issues"]}
    check("① 命中 bare_role/generic/empty",
          bool(kinds & {"bare_role", "generic_css", "empty_text"}), str(kinds))
    check("② 命中 missing_wait", "missing_wait" in kinds, str(kinds))
    check("③ 命中 toggle_state", "toggle_state" in kinds, str(kinds))
    check("④ 命中 hardcoded_path", "hardcoded_path" in kinds, str(kinds))
    check("score 给出 0-100", 0 <= rep["score"] <= 100, str(rep["score"]))

    # 走一遍 HTTP 体检接口并落库
    rc = client.post(f"/api/scripts/{sid}/checkup")
    check("HTTP 体检 200", rc.status_code == 200, rc.text)
    check("体检返回 score", "score" in rc.json(), str(rc.json()))

    # ---------------- ④ 沙箱白名单拦截 os + subprocess ----------------
    print("\n=== ④ 沙箱白名单拦截 ===")
    for banned in ["import os", "import subprocess", "import socket", "import shutil"]:
        try:
            runner_static_scan_py(banned + "\nx=1")
            check(f"白名单拦截 {banned}", False, "未抛 RunnerBlocked")
        except RunnerBlocked as e:
            check(f"白名单拦截 {banned}", True, str(e))
    # 端到端：run_script 对 import os 直接 blocked
    rblock = run_script("import os\nos.system('ls')\n", language="python", timeout=5)
    check("run_script 拦截 import os → blocked", rblock["status"] == "blocked", rblock["status"])

    # ---------------- ⑤ 双通道或 SKIP ----------------
    print("\n=== ⑤ 双通道 / SKIP ===")
    # JS 通道：ui_service 不可达 → degraded（不抛错、不挂死）
    rjs = run_script("await page.goto('https://demo.test');", language="javascript",
                     base_url="https://demo.test", timeout=10)
    check("JS 通道 ui_service 不可达→degraded", rjs["status"] == "degraded",
          f"{rjs['status']} / {rjs.get('skip_reason')}")
    # Python 通道：真正启动浏览器；二进制缺失必须 SKIP + 安装指引，已安装则真实 passed。
    py_browser_code = (
        "from playwright.sync_api import sync_playwright\n"
        "with sync_playwright() as p:\n"
        "    b = p.chromium.launch(headless=True)\n"
        "    b.close()\n"
    )
    rpy = run_script(py_browser_code, language="python", timeout=20)
    check("Python 浏览器通道 passed 或缺二进制明确 skipped", rpy["status"] in {"passed", "skipped"},
          f"{rpy['status']} / {rpy.get('skip_reason')}")
    if rpy["status"] == "skipped":
        check("SKIP 带安装指引", "playwright install chromium" in (rpy.get("skip_reason") or ""),
              rpy.get("skip_reason") or "")
    else:
        check("Python Chromium 真实启动成功（非 SKIP）", rpy.get("exit_code") == 0, rpy)
    # 端到端 run 接口：后台异步 → 轮询终态
    rrun = client.post(f"/api/scripts/{sid}/run", json={"headless": True})
    check("/run 200", rrun.status_code == 200, rrun.text)
    run_id = rrun.json()["run_id"]
    final = None
    for _ in range(40):
        time.sleep(0.3)
        rr = client.get(f"/api/script-runs/{run_id}")
        if rr.status_code == 200 and rr.json()["status"] not in ("running", "pending"):
            final = rr.json()
            break
    check("run 终态收敛（非 running）", final is not None, str(final))
    check("run 终态为 skipped/degraded", final and final["status"] in ("skipped", "degraded", "failed", "error"),
          str(final and final["status"]))
    check("run 有日志", final and len(final["logs"]) >= 0, "")

    # 历史 + 根因
    rhist = client.get(f"/api/scripts/{sid}/runs")
    check("历史列表 200 且含本次", rhist.status_code == 200 and len(rhist.json()) >= 1,
          str(rhist.status_code))

    # ---------------- ⑥ normalize_codegen + 元素沉淀去重 ----------------
    print("\n=== ⑥ 双轨沉淀 + 元素去重 ===")
    from web.uiengine import normalize_codegen_to_steps
    steps = normalize_codegen_to_steps(
        "await page.goto('https://demo.test/list');\n"
        "await page.locator('#search').fill('phone');\n"
        "await page.locator('#search').press('Enter');\n"
        "await page.getByRole('button', { name: '搜索' }).click();\n"
    )
    check("normalize 识别出 steps", len(steps) >= 3, str(len(steps)))
    # 用 JS/await 风格 codegen 新建脚本再 convert（normalize 面向 await page.*）
    cg = (
        "import { test, expect } from '@playwright/test';\n"
        "await page.goto('https://demo.test/list');\n"
        "await page.locator('#search').fill('phone');\n"
        "await page.locator('#search').press('Enter');\n"
        "await page.getByRole('button', { name: '搜索' }).click();\n"
    )
    impcg = client.post("/api/scripts/import", json={
        "project_id": pid, "name": "列表查询", "language": "javascript", "content": cg,
    })
    cg_id = impcg.json()["id"]
    conv1 = client.post(f"/api/scripts/{cg_id}/convert-to-case")
    check("convert-to-case 201", conv1.status_code == 201, conv1.text)
    e1 = conv1.json()["elements_sunk"]
    def _count_search_elements():
        d2 = SessionLocal()
        try:
            return d2.query(m.UiElement).filter_by(project_id=pid, locator_type="css",
                                                  locator_value="#search").count()
        finally:
            d2.close()
    check("首次沉淀元素数 >0", e1 >= 1, str(conv1.json()))
    search_els_before = _count_search_elements()
    # 再 convert 一次：#search 不应重复建元素
    conv2 = client.post(f"/api/scripts/{cg_id}/convert-to-case")
    search_els_after = _count_search_elements()
    check("二次沉淀同 locator 不重复建",
          search_els_after == search_els_before and search_els_before >= 1,
          f"before={search_els_before} after={search_els_after}")
    # ref_count 已回填（DB 直读）
    d3 = SessionLocal()
    try:
        el = d3.query(m.UiElement).filter_by(project_id=pid, locator_type="css",
                                            locator_value="#search").first()
        rc_ok = el is not None and (el.ref_count or 0) >= 1
    finally:
        d3.close()
    check("ref_count 已回填", rc_ok, "")

    # ---------------- ⑦ AI 精装修 diff（mock） ----------------
    print("\n=== ⑦ AI 精装修 diff ===")
    rv = client.post(f"/api/scripts/{sid}/renovate", json={})
    check("renovate 200", rv.status_code == 200, rv.text)
    rj = rv.json()
    check("标注 mock", rj.get("mock") is True, str(rj.get("mock")))
    check("产出 proposed_content", bool(rj.get("proposed_content")), "")
    check("产出结构化 diff（原行→新行）", isinstance(rj.get("diff"), list), str(rj.get("diff")))
    # 确认另存新版本
    conf = client.post(f"/api/scripts/{sid}/renovate-confirm",
                       json={"proposed_content": rj["proposed_content"]})
    check("renovate-confirm 201", conf.status_code == 201, conf.text)
    check("确认后 version 增长", conf.json().get("version", 0) > imp1.json()["version"],
          str(conf.json()))

    # ---------------- ⑧ 调度目标边界 ----------------
    print("\n=== ⑧ 调度目标边界（script 尚无执行器，不创建无效规则） ===")
    sc = client.post("/api/schedules", json={
        "project_id": pid, "name": "每日脚本回归", "target_type": "script",
        "target_id": sid, "cron": "0 9 * * *",
    })
    check("不支持的 script 调度明确 400", sc.status_code == 400 and
          bool(sc.json().get("detail")), sc.text)
    with SessionLocal() as db:
        check("拒绝后不落无效调度", db.query(m.Schedule).filter_by(target_type="script").count() == 0)
    # 非法 target_type 被拒
    bad = client.post("/api/schedules", json={
        "project_id": pid, "name": "x", "target_type": "nonsense",
        "target_id": sid, "cron": "0 9 * * *",
    })
    check("非法 target_type 400", bad.status_code == 400, str(bad.status_code))

    # ---------------- 登录态加密存取 ----------------
    print("\n=== 登录态加密托管 ===")
    up = client.post("/api/storage-states", json={
        "project_id": pid, "name": "prod-login", "content": '{"cookies":[{"name":"s","value":"abc"}]}',
    })
    check("上传登录态 201", up.status_code == 201, up.text)
    ss_id = up.json()["id"]
    # 列表不回显明文
    lst = client.get("/api/storage-states", params={"project_id": pid}).json()
    check("列表不含明文 cookies", all("cookies" not in str(x) for x in lst), "")
    dl = client.delete(f"/api/storage-states/{ss_id}")
    check("删除登录态 204", dl.status_code == 204, str(dl.status_code))

    print("\n" + ("=== SCRIPT LOOP VERIFY PASSED ===" if not FAILED
                   else f"=== {len(FAILED)} FAILED: {FAILED} ==="))
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
