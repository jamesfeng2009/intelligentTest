"""UI 编排引擎纯函数库（可离线单测，不依赖 FastAPI / DB）。

职责：
1. 结构化步骤模型的动作 / 断言 / 定位器类型常量；
2. 步骤 → Playwright 可执行 JS 片段翻译（runner 语义定位辅助）；
3. 定位器 → Selenium (WebDriverJS) 定位语法翻译层；
4. Playwright codegen 脚本 → 结构化 steps 归一化；
5. 三级超时决策（导航超时 / 动作超时 / 步骤超时）；
6. 步骤合法性校验与变量 {{var}} 替换。

步骤 JSON 约定（ui_cases.steps 数组的每一项）：
{
  "seq": 1,
  "action": "goto" | "click" | "input" | "clear" | "select" | "check" | "uncheck"
          | "hover" | "scroll" | "keypress" | "dragdrop" | "wait",
  "target": {"element_id": int|None, "locator_type": str, "locator_value": str},
  "params": {},            # action 参数：input/clear 的 value、goto 的 url、keypress 的 key、
                           # scroll 的 deltaY、dragdrop 的 target2{locator_type,locator_value}、
                           # role 定位的 name、select 的 value
  "assert": {"type": str, "expected": str} | None,
  "timeout_ms": 10000,
  "on_fail": "continue" | "abort",
  "extract": {"var": "token", "source": "text"|"value"} | None   # 步骤后从页面提取变量
}
"""
from __future__ import annotations

import json
import re
from typing import Any

# ---------------------------------------------------------------- 常量

# 12 个编排动作（覆盖：导航/点击/输入/清空/选择/勾选/取消勾选/悬停/滚动/按键/拖拽/等待）
ACTIONS: list[str] = [
    "goto", "click", "input", "clear", "select",
    "check", "uncheck", "hover", "scroll", "keypress",
    "dragdrop", "wait",
]

# 每个动作的中文展示名（前端 / 日志用）
ACTION_LABELS: dict[str, str] = {
    "goto": "打开页面", "click": "点击", "input": "输入", "clear": "清空",
    "select": "下拉选择", "check": "勾选", "uncheck": "取消勾选",
    "hover": "悬停", "scroll": "滚动", "keypress": "按键",
    "dragdrop": "拖拽", "wait": "等待",
}

# 6 种断言
ASSERT_TYPES: list[str] = [
    "text_visible", "text_contains", "element_exists",
    "element_visible", "value_equals", "url_contains",
]

ASSERT_LABELS: dict[str, str] = {
    "text_visible": "文本可见", "text_contains": "页面包含文本",
    "element_exists": "元素存在", "element_visible": "元素可见",
    "value_equals": "输入值等于", "url_contains": "URL 包含",
}

# 支持的定位器类型
LOCATOR_TYPES: list[str] = [
    "id", "css", "xpath", "text", "role", "label",
    "placeholder", "testid", "aria", "title", "regex",
]

FAIL_MODES: list[str] = ["continue", "abort"]

# 哪些动作需要目标元素（goto / wait / scroll / keypress 不依赖目标）
NEEDS_TARGET: set[str] = {"click", "input", "clear", "select", "check",
                          "uncheck", "hover", "dragdrop"}

# 默认三级超时（毫秒）
DEFAULT_NAV_TIMEOUT_MS = 30000
DEFAULT_ACTION_TIMEOUT_MS = 15000
DEFAULT_STEP_TIMEOUT_MS = 10000


def _j(v: Any) -> str:
    """把 Python 字符串/值转成 JS 字面量（JSON 即合法 JS 字面量）。"""
    return json.dumps(str(v) if not isinstance(v, str) else v, ensure_ascii=False)


# ---------------------------------------------------------------- 定位器翻译（Playwright）

def locator_to_pw(target: dict[str, Any]) -> str:
    """把结构化 target 翻译成 Playwright JS 定位器表达式（基于 page）。

    规则：
      id         -> page.locator("#<value>")
      css        -> page.locator("<value>")
      xpath      -> page.locator("xpath=<value>")
      text       -> page.getByText(<value>, {exact:false})
      role       -> page.getByRole(<value>, {name:<params.name>}?)   # value=role 名
      label      -> page.getByLabel(<value>)
      placeholder-> page.getByPlaceholder(<value>)
      testid     -> page.getByTestId(<value>)
      aria       -> page.locator('[aria-label="<value>"]')
      title      -> page.locator('[title="<value>"]')
      regex      -> page.locator(new RegExp(<value>))
    """
    lt = (target or {}).get("locator_type") or "css"
    lv = (target or {}).get("locator_value") or ""
    params = (target or {}).get("params") or {}
    if not lv and lt not in ("role",):
        lv = "body"
    if lt == "id":
        return f'page.locator({_j("#" + lv)})'
    if lt == "css":
        return f'page.locator({_j(lv)})'
    if lt == "xpath":
        return f'page.locator({_j("xpath=" + lv)})'
    if lt == "text":
        return f'page.getByText({_j(lv)}, {{ exact: false }})'
    if lt == "role":
        name = params.get("name")
        if name:
            return f'page.getByRole({_j(lv)}, {{ name: {_j(name)} }})'
        return f'page.getByRole({_j(lv)})'
    if lt == "label":
        return f'page.getByLabel({_j(lv)})'
    if lt == "placeholder":
        return f'page.getByPlaceholder({_j(lv)})'
    if lt == "testid":
        return f'page.getByTestId({_j(lv)})'
    if lt == "aria":
        return f'page.locator({_j(f"[aria-label={json.dumps(lv)}]")})'
    if lt == "title":
        return f'page.locator({_j(f"[title={json.dumps(lv)}]")})'
    if lt == "regex":
        return f'page.locator(new RegExp({_j(lv)}))'
    # 兜底按 css 处理，保证不抛错
    return f'page.locator({_j(lv)})'


# ---------------------------------------------------------------- 定位器翻译（Selenium / Node）

def locator_to_selenium(target: dict[str, Any]) -> str:
    """把结构化 target 翻译成 Selenium WebDriverJS 的 By 定位表达式字符串。

    由 ui_service 的 Selenium runner 拼装：`const loc = await driver.findElement(By.xxx(...))`。
    （Selenium 无语义定位，text/role/regex 退化为 xpath/css 近似选择器。）
    """
    lt = (target or {}).get("locator_type") or "css"
    lv = (target or {}).get("locator_value") or ""
    params = (target or {}).get("params") or {}
    if lt == "id":
        return f"By.id({_j(lv)})"
    if lt == "css":
        return f"By.css({_j(lv)})"
    if lt == "xpath":
        return f"By.xpath({_j(lv)})"
    if lt == "text":
        return f"By.xpath({_j(f'//*[contains(normalize-space(.), {_xpath_text(lv)})]')})"
    if lt == "role":
        tag = lv or "button"
        name = params.get("name")
        if name:
            return f"By.xpath({_j(f'//{tag}[contains(normalize-space(.), {_xpath_text(name)})]')})"
        return f"By.tagName({_j(tag)})"
    if lt == "label":
        return f"By.xpath({_j(f'//label[contains(normalize-space(.), {_xpath_text(lv)})]/following::input[1]')})"
    if lt == "placeholder":
        return f"By.css({_j(f'[placeholder={json.dumps(lv)}]')})"
    if lt == "testid":
        return f"By.css({_j(f'[data-testid={json.dumps(lv)}]')})"
    if lt == "aria":
        return f"By.css({_j(f'[aria-label={json.dumps(lv)}]')})"
    if lt == "title":
        return f"By.css({_j(f'[title={json.dumps(lv)}]')})"
    if lt == "regex":
        # Selenium 不支持正则定位，退化为全文档包含匹配（近似）
        return f"By.tagName({_j('body')})"
    return f"By.css({_j(lv)})"


def _xpath_text(s: str) -> str:
    """生成 xpath 字符串字面量片段（处理单引号转义，用 concat 拼接）。"""
    s = str(s)
    if "'" not in s:
        return f"'{s}'"
    parts = s.split("'")
    return "concat(" + ", \"'\", ".join(_xpath_text_p(p) for p in parts if p) + ")"


def _xpath_text_p(s: str) -> str:
    return f"'{s}'"


# ---------------------------------------------------------------- 三级超时决策

def decide_timeouts(step_timeout_ms: int | None = None,
                    action_timeout_ms: int | None = None,
                    navigation_timeout_ms: int | None = None) -> dict[str, int]:
    """三级超时决策：导航超时 / 动作（定位等待）超时 / 步骤总超时。

    规则：
      - 未配置时导航 30s、动作 15s、步骤 10s；
      - 步骤总超时必须 >= 动作超时（否则动作还没等到元素，步骤就被整体砍掉）；
      - 全部向下取整为 100ms 的倍数，且不小于 500ms。
    """
    nav = int(navigation_timeout_ms or DEFAULT_NAV_TIMEOUT_MS)
    action = int(action_timeout_ms or DEFAULT_ACTION_TIMEOUT_MS)
    step = int(step_timeout_ms or DEFAULT_STEP_TIMEOUT_MS)

    def _norm(v: int) -> int:
        v = max(v, 500)
        return (v // 100) * 100

    nav, action, step = _norm(nav), _norm(action), _norm(step)
    if step < action:
        step = action
    return {
        "navigation_timeout_ms": nav,
        "action_timeout_ms": action,
        "step_timeout_ms": step,
    }


# ---------------------------------------------------------------- 步骤 → Playwright JS

def translate_step_to_js(step: dict[str, Any]) -> str:
    """把单个步骤翻译成一段可执行 JS（在注入 page/loc 环境中运行）。"""
    action = step.get("action")
    target = step.get("target") or {}
    params = step.get("params") or {}
    loc_expr = locator_to_pw(target)

    if action == "goto":
        url = params.get("url") or target.get("locator_value") or ""
        return (f"await page.goto({_j(url)}, {{ waitUntil: 'domcontentloaded', "
                f"timeout: __T__.navigation }});"
                f"await page.waitForLoadState('networkidle', {{ timeout: __T__.navigation }}).catch(()=>{{}});")
    if action == "click":
        return f"await __click__(() => {loc_expr});"
    if action == "input":
        return f"await {loc_expr}.first().fill({_j(params.get('value', ''))});"
    if action == "clear":
        return f"await {loc_expr}.first().fill('');"
    if action == "select":
        return f"await {loc_expr}.first().selectOption({_j(params.get('value', ''))});"
    if action == "check":
        return f"await {loc_expr}.first().check();"
    if action == "uncheck":
        return f"await {loc_expr}.first().uncheck();"
    if action == "hover":
        return f"await {loc_expr}.first().hover();"
    if action == "scroll":
        delta = int(params.get("delta_y", params.get("deltaY", 600)))
        return f"await page.mouse.wheel(0, {delta});"
    if action == "keypress":
        return f"await page.keyboard.press({_j(params.get('key', 'Enter'))});"
    if action == "dragdrop":
        t2 = params.get("target2") or {}
        t2_expr = locator_to_pw(t2)
        return f"await {loc_expr}.first().dragTo({t2_expr}.first());"
    if action == "wait":
        ms = int(params.get("ms", params.get("timeout", 1000)))
        return f"await page.waitForTimeout({ms});"
    return f"/* unsupported action: {action} */"


def translate_assert_to_js(step: dict[str, Any]) -> str:
    """把步骤断言翻译成 JS（失败时抛错，由 runner 捕获为该步失败）。"""
    ass = step.get("assert")
    if not ass:
        return ""
    atype = ass.get("type")
    expected = ass.get("expected", "")
    loc_expr = locator_to_pw(step.get("target") or {})
    if atype == "text_visible":
        return f"await page.getByText({_j(expected)}, {{ exact: false }}).first().waitFor({{ state:'visible', timeout: __T__.action }});"
    if atype == "text_contains":
        return f"""{{ const __t__ = await page.locator('body').innerText();
                   if (!__t__.includes({_j(expected)})) throw new Error('页面不包含文本: ' + {_j(expected)}); }}"""
    if atype == "element_exists":
        return f"if ((await {loc_expr}.count()) === 0) throw new Error('元素不存在');".replace("__T__", "__T__")
    if atype == "element_visible":
        return f"if (!(await {loc_expr}.first().isVisible().catch(() => false))) throw new Error('元素不可见');"
    if atype == "value_equals":
        return f"""{{ const __v__ = await {loc_expr}.first().inputValue();
                   if (__v__ !== {_j(expected)}) throw new Error('值不匹配: 期望 ' + {_j(expected)} + ' 实际 ' + __v__); }}"""
    if atype == "url_contains":
        return f"""if (!page.url().includes({_j(expected)})) throw new Error('URL 不包含: ' + {_j(expected)});"""
    return ""


def translate_steps_to_js(steps: list[dict[str, Any]]) -> str:
    """把整组步骤翻译为 runner 模板可注入的 JS 字符串（离线可测）。"""
    out: list[str] = []
    for i, step in enumerate(steps or [], start=1):
        out.append(f"// step {i}: {step.get('action')}")
        out.append(translate_step_to_js(step))
        ass = translate_assert_to_js(step)
        if ass:
            out.append(ass)
    return "\n".join(out)


# ---------------------------------------------------------------- codegen 归一化

_CODEGEN_PATTERNS: list[tuple[re.Pattern, str]] = [
    # page.goto('url')
    (re.compile(r"await\s+page\.goto\(\s*['\"](?P<url>[^'\"]+)['\"]"), "goto"),
    # page.getByLabel('X').fill('Y')
    (re.compile(r"await\s+page\.getByLabel\(\s*['\"](?P<v>[^'\"]+)['\"]\s*\)\.fill\(\s*['\"](?P<val>[^'\"]*)['\"]"), "label_fill"),
    # page.getByLabel('X').click()
    (re.compile(r"await\s+page\.getByLabel\(\s*['\"](?P<v>[^'\"]+)['\"]\s*\)\.click\(\)"), "label_click"),
    # page.getByRole('button', { name: 'X' }).click()
    (re.compile(r"await\s+page\.getByRole\(\s*['\"](?P<role>[^'\"]+)['\"]\s*,\s*\{\s*name:\s*['\"](?P<name>[^'\"]+)['\"]"), "role_click"),
    # page.getByText('X').click()
    (re.compile(r"await\s+page\.getByText\(\s*['\"](?P<v>[^'\"]+)['\"]\s*\)\.click\(\)"), "text_click"),
    # page.locator('css').fill('Y')
    (re.compile(r"await\s+page\.locator\(\s*['\"](?P<v>[^'\"]+)['\"]\s*\)\.fill\(\s*['\"](?P<val>[^'\"]*)['\"]"), "css_fill"),
    # page.locator('css').click()
    (re.compile(r"await\s+page\.locator\(\s*['\"](?P<v>[^'\"]+)['\"]\s*\)\.click\(\)"), "css_click"),
    # page.locator('css').hover()
    (re.compile(r"await\s+page\.locator\(\s*['\"](?P<v>[^'\"]+)['\"]\s*\)\.hover\(\)"), "css_hover"),
    # page.locator('css').selectOption('Y')
    (re.compile(r"await\s+page\.locator\(\s*['\"](?P<v>[^'\"]+)['\"]\s*\)\.selectOption\(\s*['\"](?P<val>[^'\"]+)['\"]"), "css_select"),
]


def normalize_codegen_to_steps(codegen: str) -> list[dict[str, Any]]:
    """把 Playwright codegen 产出的脚本行归一化为结构化 steps。

    无法识别的行被忽略（不是错误），尽量把可识别的导航/点击/输入串成可执行步骤。
    """
    steps: list[dict[str, Any]] = []
    seq = 0
    for raw_line in (codegen or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("//") or line.startswith("test("):
            continue
        matched = False
        for rx, kind in _CODEGEN_PATTERNS:
            m = rx.search(line)
            if not m:
                continue
            matched = True
            seq += 1
            gd = m.groupdict()
            if kind == "goto":
                steps.append({
                    "seq": seq, "action": "goto",
                    "target": {"element_id": None, "locator_type": "url", "locator_value": ""},
                    "params": {"url": gd["url"]}, "assert": None,
                    "timeout_ms": DEFAULT_STEP_TIMEOUT_MS, "on_fail": "abort", "extract": None,
                })
            elif kind == "label_fill":
                steps.append(_mk_step(seq, "input", "label", gd["v"], {"value": gd["val"]}))
            elif kind == "label_click":
                steps.append(_mk_step(seq, "click", "label", gd["v"], {}))
            elif kind == "role_click":
                steps.append(_mk_step(seq, "click", "role", gd["role"], {"name": gd["name"]}))
            elif kind == "text_click":
                steps.append(_mk_step(seq, "click", "text", gd["v"], {}))
            elif kind == "css_fill":
                steps.append(_mk_step(seq, "input", "css", gd["v"], {"value": gd["val"]}))
            elif kind == "css_click":
                steps.append(_mk_step(seq, "click", "css", gd["v"], {}))
            elif kind == "css_hover":
                steps.append(_mk_step(seq, "hover", "css", gd["v"], {}))
            elif kind == "css_select":
                steps.append(_mk_step(seq, "select", "css", gd["v"], {"value": gd["val"]}))
            break
        # 未匹配行：忽略
        _ = matched
    return steps


def _mk_step(seq: int, action: str, lt: str, lv: str, params: dict[str, Any]) -> dict[str, Any]:
    return {
        "seq": seq, "action": action,
        "target": {"element_id": None, "locator_type": lt, "locator_value": lv},
        "params": params, "assert": None,
        "timeout_ms": DEFAULT_STEP_TIMEOUT_MS, "on_fail": "abort", "extract": None,
    }


# ---------------------------------------------------------------- 校验 / 变量

def validate_steps(steps: Any) -> list[str]:
    """校验 steps 结构，返回错误信息列表（空 = 通过）。"""
    errs: list[str] = []
    if not isinstance(steps, list):
        return ["steps 必须是数组"]
    for i, s in enumerate(steps):
        if not isinstance(s, dict):
            errs.append(f"第 {i + 1} 步不是对象")
            continue
        action = s.get("action")
        if action not in ACTIONS:
            errs.append(f"第 {i + 1} 步 action 非法: {action!r}")
        if action in NEEDS_TARGET:
            t = s.get("target") or {}
            if (t.get("locator_type") or "css") not in LOCATOR_TYPES and t.get("locator_type") != "url":
                errs.append(f"第 {i + 1} 步 locator_type 非法: {t.get('locator_type')!r}")
            if not t.get("locator_value") and t.get("locator_type") != "role":
                errs.append(f"第 {i + 1} 步缺少定位值")
        ass = s.get("assert")
        if ass is not None:
            if not isinstance(ass, dict) or ass.get("type") not in ASSERT_TYPES:
                errs.append(f"第 {i + 1} 步断言类型非法: {ass}")
        if s.get("on_fail") not in (None, "continue", "abort"):
            errs.append(f"第 {i + 1} 步 on_fail 非法: {s.get('on_fail')!r}")
    return errs


_VAR_RE = re.compile(r"\{\{\s*([\w.]+)\s*\}\}")


def apply_vars(obj: Any, variables: dict[str, Any]) -> Any:
    """递归把 obj 里字符串中的 {{var}} 与 ${func()} 引用替换为实际值。

    - {{var}} / ${var}：变量池优先；
    - ${func(args)}：调用数据工厂函数；解析失败抛 DataFactoryError（不静默吞）。
    """
    if isinstance(obj, str):
        def _sub(m: re.Match) -> str:
            key = m.group(1)
            return str(variables.get(key, m.group(0)))
        rendered = _VAR_RE.sub(_sub, obj)
        # ${func()} 数据工厂引用（延迟 import，避免加载期循环）
        try:
            from .data_factory import resolve_refs
        except Exception:  # noqa: BLE001
            return rendered
        return resolve_refs(rendered, variables)
    if isinstance(obj, list):
        return [apply_vars(x, variables) for x in obj]
    if isinstance(obj, dict):
        return {k: apply_vars(v, variables) for k, v in obj.items()}
    return obj
