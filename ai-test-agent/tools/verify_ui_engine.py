"""UI 编排与双引擎离线验证脚本。

覆盖：
1) 步骤→脚本翻译：11 种 locator_type、12 个 action、6 种 assert
2) Selenium 定位语法翻译层
3) Playwright codegen → 结构化 steps 归一化
4) 三级超时决策函数
5) ui_service 不可达时 run 链路的降级分支（指向死端口，不依赖真实服务）
6) web.app 可导入、路由自动挂载

退出码 0 = 全绿。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# ui_service 指向死端口，确保降级分支确定性触发
os.environ["AI_TEST_UI_SERVICE_URL"] = "http://127.0.0.1:1"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"  # 离线引擎测试不应启动后台调度器或触碰开发库

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from web import uiengine as u  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}" + (f"  — {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  ❌ {name}" + (f"  — {detail}" if detail else ""))


def step(action: str, lt: str = "css", lv: str = "#x", ass=None, **kw) -> dict:
    s = {
        "seq": 1, "action": action,
        "target": {"element_id": None, "locator_type": lt, "locator_value": lv},
        "params": {}, "assert": ass, "timeout_ms": 10000, "on_fail": "abort", "extract": None,
    }
    s.update(kw)
    return s


def main() -> int:
    print("== 1. 常量完整性 ==")
    check("动作 12 个", len(u.ACTIONS) == 12, ",".join(u.ACTIONS))
    check("断言 6 种", len(u.ASSERT_TYPES) == 6)
    check("定位器类型 11 种", len(u.LOCATOR_TYPES) == 11, ",".join(u.LOCATOR_TYPES))

    print("== 2. 步骤→Playwright 翻译：每种 locator_type ==")
    cases = [
        ("id", 'page.locator("#login")'),
        ("css", 'page.locator(".btn")'),
        ("xpath", "page.locator(\"xpath=//div[@id='a']\")"),
        ("text", 'page.getByText("登录", { exact: false })'),
        ("label", 'page.getByLabel("用户名")'),
        ("placeholder", 'page.getByPlaceholder("搜索")'),
        ("testid", 'page.getByTestId("submit")'),
    ]
    lv_map = {"id": "login", "css": ".btn", "xpath": "//div[@id='a']", "text": "登录",
              "label": "用户名", "placeholder": "搜索", "testid": "submit",
              "aria": "close", "title": "关闭"}
    for lt, expect in cases:
        expr = u.locator_to_pw({"locator_type": lt, "locator_value": lv_map[lt]})
        check(f"locator {lt}", expect in expr, expr)
    # role 带 name
    role_expr = u.locator_to_pw({"locator_type": "role", "locator_value": "button", "params": {"name": "登录"}})
    check("role 带 name", "getByRole" in role_expr and '"登录"' in role_expr, role_expr)
    # regex
    rx_expr = u.locator_to_pw({"locator_type": "regex", "locator_value": r"^ok$"})
    check("regex", "RegExp" in rx_expr, rx_expr)
    # aria/title 定位器语法（json 转义后仍可识别属性名）
    check("aria 属性定位", "aria-label" in u.locator_to_pw({"locator_type": "aria", "locator_value": "close"}))
    check("title 属性定位", "title=" in u.locator_to_pw({"locator_type": "title", "locator_value": "x"}))

    print("== 3. 步骤→Playwright 翻译：12 个动作 ==")
    action_expect = {
        "goto": "page.goto",
        "click": "__click__",
        "input": ".fill(",
        "clear": ".fill('')",
        "select": ".selectOption(",
        "check": ".check(",
        "uncheck": ".uncheck(",
        "hover": ".hover(",
        "scroll": "mouse.wheel",
        "keypress": "keyboard.press",
        "dragdrop": ".dragTo(",
        "wait": "waitForTimeout",
    }
    for act, frag in action_expect.items():
        st = step(act)
        if act == "goto":
            st["params"]["url"] = "https://x"
        js = u.translate_step_to_js(st)
        check(f"action {act}", frag in js, js.splitlines()[0] if js else "")

    print("== 4. 6 种断言翻译 ==")
    for atype in u.ASSERT_TYPES:
        st = step("wait", ass={"type": atype, "expected": "v"})
        js = u.translate_assert_to_js(st)
        check(f"assert {atype}", len(js) > 0, js.splitlines()[0][:70] if js else "empty")

    print("== 5. Selenium 定位语法翻译层 ==")
    se_cases = {
        "id": "By.id(",
        "css": "By.css(",
        "xpath": "By.xpath(",
        "text": "By.xpath(",
        "label": "By.xpath(",
        "placeholder": "By.css(",
        "testid": "By.css(",
    }
    for lt, frag in se_cases.items():
        expr = u.locator_to_selenium({"locator_type": lt, "locator_value": "x"})
        check(f"selenium {lt}", frag in expr, expr)

    print("== 6. codegen 归一化 ==")
    codegen = """
await page.goto('https://example.com/login');
await page.getByLabel('用户名').fill('admin');
await page.getByLabel('密码').fill('secret');
await page.getByRole('button', { name: '登录' }).click();
await page.getByText('欢迎回来').click();
await page.locator('#submit').hover();
"""
    steps = u.normalize_codegen_to_steps(codegen)
    check("识别出 6 步", len(steps) == 6, f"got {len(steps)}")
    check("首步为 goto", steps[0]["action"] == "goto" and steps[0]["params"]["url"].endswith("/login"))
    check("label 填值 → input", steps[1]["action"] == "input" and steps[1]["params"]["value"] == "admin")
    check("role 点击", steps[3]["action"] == "click" and steps[3]["target"]["locator_type"] == "role")
    check("text 点击", steps[4]["action"] == "click" and steps[4]["target"]["locator_type"] == "text")
    check("hover", steps[5]["action"] == "hover")
    check("空脚本返回空", u.normalize_codegen_to_steps("// nothing") == [])

    print("== 7. 三级超时决策 ==")
    t = u.decide_timeouts()
    check("默认 nav30/action15/step10", t == {"navigation_timeout_ms": 30000, "action_timeout_ms": 15000, "step_timeout_ms": 15000}, str(t))
    t2 = u.decide_timeouts(step_timeout_ms=3000)
    check("step 小于 action 时拉齐", t2["step_timeout_ms"] == 15000, str(t2))
    t3 = u.decide_timeouts(step_timeout_ms=60000, action_timeout_ms=20000, navigation_timeout_ms=45000)
    check("自定义取整", t3 == {"navigation_timeout_ms": 45000, "action_timeout_ms": 20000, "step_timeout_ms": 60000}, str(t3))

    print("== 8. 步骤校验 + 变量替换 ==")
    bad = [{"seq": 1, "action": "frobnicate", "target": {"locator_type": "css", "locator_value": "#x"}, "params": {}}]
    errs = u.validate_steps(bad)
    check("非法 action 被拦", len(errs) > 0, errs[0] if errs else "")
    good = [step("click", "css", "#x")]
    check("合法步骤通过", u.validate_steps(good) == [])
    out = u.apply_vars({"u": "{{user}}", "n": ["{{n}}"]}, {"user": "a", "n": "b"})
    check("{{var}} 替换", out == {"u": "a", "n": ["b"]}, str(out))

    print("== 9. ui_service 不可达降级分支 ==")
    import asyncio
    from web.routers.ui_orch import _post_ui, UI_SERVICE_URL
    check("指向死端口", UI_SERVICE_URL == "http://127.0.0.1:1", UI_SERVICE_URL)
    res = asyncio.run(_post_ui("/api/ui/run_steps", {"steps": []}, timeout=5.0))
    check("不可达返回 degraded 而非异常", res.get("degraded") is True and res.get("status") == "degraded", str(res.get("status")))

    print("== 10. 路由与应用可导入 ==")
    from web.routers import ui_orch  # noqa: E402
    paths = sorted({r.path for r in ui_orch.router.routes})
    check("ui-cases CRUD 路由", any("/ui-cases" in p for p in paths), ",".join(paths))
    check("ui-suites CRUD 路由", any("/ui-suites" in p for p in paths))
    check("运行路由", any("/run" in p for p in paths))
    check("录制导入路由", any("/ui-import-record" in p for p in paths))
    check("元素库只读路由", any("/ui-elements" in p for p in paths))
    from web.app import app  # noqa: E402
    check("web.app 导入成功", app is not None)

    print()
    print(f"结果：{PASS} 通过 / {FAIL} 失败")
    if FAIL:
        print("❌ 存在失败项")
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
