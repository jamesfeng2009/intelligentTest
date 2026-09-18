"""脚本自动体检（P0-3）：纯静态分析，不执行脚本。

输入：脚本源码 + 语言（python/javascript/typescript）。
输出：{issues:[{line,kind,severity,message,suggestion,auto_fixable}], score, summary}

四类检查：
  ① 空文本 / 裸 role / 多匹配歧义：getByRole 无 name、getByText('')、过泛 css
  ② 缺等待：goto / click 后数行内无任何 wait（跳转/点击后未等稳定）
  ③ toggle 翻转提示：对复选框/开关用 check()/uncheck() 或直接 click()，需先确认状态
  ④ 硬编码本机路径 / storage_state / 截图落盘路径

severity: info | warn | error。score（可回放度）= 100 - 扣分，error 15 / warn 5 / info 1。
JS/TS 若本机有 node，则额外用 `node --check` 做语法校验（语法错 = error）。
"""
from __future__ import annotations

import re
import shutil
import subprocess
from typing import Any

SEVERITY_SCORE = {"error": 15, "warn": 5, "info": 1}

# 本机绝对路径特征
_ABS_PATH_RE = re.compile(r"""['"`](?:/(?:Users|home|tmp|var|private|root)/[^\s'"`]+|[A-Za-z]:\\\\[^\s'"`]+)""")
# storage_state / 截图落盘
_STORAGE_RE = re.compile(r"storage_state|save_storage_state|storageState|state\.json", re.IGNORECASE)
_SCREENSHOT_RE = re.compile(r"\.screenshot\s*\(|save_screenshot|save_video", re.IGNORECASE)
# 裸 role：getByRole('button') 后没有 {name:...}
_BARE_ROLE_RE = re.compile(r"getByRole\(\s*['\"][^'\"]+['\"]\s*\)")
_BARE_ROLE_WITH_NAME_RE = re.compile(r"getByRole\(\s*['\"][^'\"]+['\"]\s*,\s*\{[^}]*name\s*:", re.DOTALL)
# 空文本
_EMPTY_TEXT_RE = re.compile(r"getBy(?:Text|Label|Placeholder|Title)\(\s*['\"]\s*['\"]\s*\)")
# 过泛 css：单独一个标签选择器（div/span/body/button/html）
_GENERIC_CSS_RE = re.compile(r"""page\.locator\(\s*['"](?:div|span|body|html|button|a)\s*['"]\s*\)""")
# 导航 / 点击
_GOTO_RE = re.compile(r"\bpage\.goto\s*\(|goto\s*\(")
_CLICK_RE = re.compile(r"\.click\s*\(\s*\)")
# 等待类调用
_WAIT_RE = re.compile(
    r"waitFor|waitForLoadState|waitForURL|waitForSelector|wait_for|"
    r"networkidle|waitForTimeout|expect\(|locator\([^)]*\)\.first\(\)\.waitFor"
)
# toggle / 复选框
_TOGGLE_RE = re.compile(r"\.check\s*\(|\.uncheck\s*\(|role\s*[:=]\s*['\"]checkbox['\"]|role=checkbox|\[role=checkbox\]|switch|toggle", re.IGNORECASE)
# 定位器计数（用于 locator_count）
_LOCATOR_COUNT_RE = re.compile(
    r"page\.(?:locator|getByText|getByLabel|getByRole|getByPlaceholder|getByTestId|getByTitle)\s*\("
)


def _issue(issues: list[dict], line: int, kind: str, severity: str,
           message: str, suggestion: str, auto_fixable: bool = False) -> None:
    issues.append({
        "line": line, "kind": kind, "severity": severity,
        "message": message, "suggestion": suggestion, "auto_fixable": auto_fixable,
    })


def _js_syntax_issue(code: str) -> dict | None:
    """用 node --check 校验 JS/TS 语法；无 node 或校验通过返回 None。"""
    node = shutil.which("node")
    if not node:
        return None
    import tempfile, os
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False, encoding="utf-8") as f:
        f.write(code)
        path = f.name
    try:
        r = subprocess.run([node, "--check", path], capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            return None
        # node 错误形如: /tmp/x.mjs:3\nSyntaxError: ...
        m = re.search(r":(\d+)\n", r.stderr)
        line = int(m.group(1)) if m else 1
        msg = (r.stderr or "").strip().splitlines()
        return {
            "line": line, "kind": "syntax", "severity": "error",
            "message": "JS/TS 语法错误：" + (msg[-1] if msg else "unknown"),
            "suggestion": "按行号修正语法后再回放。", "auto_fixable": False,
        }
    except Exception:  # noqa: BLE001
        return None
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def checkup_script(code: str, language: str = "python") -> dict[str, Any]:
    """对脚本做纯静态体检，返回 issues + score + summary。"""
    issues: list[dict] = []
    code = code or ""
    lines = code.splitlines()

    # 0) JS/TS 语法校验
    if language in ("javascript", "typescript", "js", "ts"):
        syn = _js_syntax_issue(code)
        if syn:
            issues.append(syn)

    # 行级扫描
    for i, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line or line.startswith("//") or line.startswith("#"):
            continue

        # ④ 硬编码本机路径 / storage_state / 截图路径
        if _ABS_PATH_RE.search(line):
            _issue(issues, i, "hardcoded_path", "warn",
                   "脚本硬编码了本机绝对路径",
                   "改为相对路径或注入环境变量，保证跨机器/CI 可回放。", True)
        if _STORAGE_RE.search(line):
            _issue(issues, i, "storage_state", "info",
                   "脚本引用了 storage_state（登录态）",
                   "登录态应由平台注入/复用，勿在脚本里写死本机 state 文件。", True)
        if _SCREENSHOT_RE.search(line):
            _issue(issues, i, "screenshot_path", "info",
                   "脚本内截图/录屏落盘",
                   "产物路径建议参数化，避免写死本机目录。", False)

        # ① 裸 role / 空文本 / 过泛 css
        if _BARE_ROLE_RE.search(line) and not _BARE_ROLE_WITH_NAME_RE.search(line):
            _issue(issues, i, "bare_role", "warn",
                   "getByRole 未带 name，定位有歧义（可能命中多个元素）",
                   "补充 { name: '按钮文本' } 改为语义定位。", True)
        if _EMPTY_TEXT_RE.search(line):
            _issue(issues, i, "empty_text", "warn",
                   "定位器文本为空字符串，无法唯一命中",
                   "填入真实可见文本或改用 label/placeholder。", True)
        if _GENERIC_CSS_RE.search(line):
            _issue(issues, i, "generic_css", "warn",
                   "css 选择器过泛（div/span/body…），极易多匹配",
                   "改用 id / 语义定位（role/label/testid）。", True)

        # ③ toggle 翻转提示
        if _TOGGLE_RE.search(line) and (".check(" in line or ".uncheck(" in line):
            _issue(issues, i, "toggle_state", "info",
                   "对复选框/开关调用 check()/uncheck()，依赖当前状态",
                   "回放前确认控件初始状态；不确定时先 reload 或显式断言。", False)

    # ② 缺等待：goto/click 后 3 行内无 wait
    action_re = re.compile(r"\.click\s*\(\s*\)|page\.goto\s*\(|\.goto\s*\(")
    for i, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not action_re.search(line) or line.startswith("//"):
            continue
        is_nav = bool(re.search(r"\.goto\s*\(", line))
        window = lines[i: min(i + 3, len(lines))]  # 后续最多 3 行
        has_wait = any(_WAIT_RE.search(w) for w in window)
        if not has_wait:
            sev = "warn" if is_nav else "info"
            _issue(issues, i, "missing_wait", sev,
                   ("跳转后未等待页面稳定" if is_nav else "点击后未等待后续状态"),
                   "补一个 waitForLoadState('networkidle') 或对目标元素 waitFor(visible)。",
                   True)

    # 评分
    score = 100
    for it in issues:
        score -= SEVERITY_SCORE.get(it["severity"], 1)
    score = max(0, min(100, score))

    n_err = sum(1 for x in issues if x["severity"] == "error")
    n_warn = sum(1 for x in issues if x["severity"] == "warn")
    n_info = sum(1 for x in issues if x["severity"] == "info")
    summary = (f"共 {len(issues)} 项：错误 {n_err} / 警告 {n_warn} / 提示 {n_info}；"
               f"可回放度 {score}/100")

    return {"issues": issues, "score": score, "summary": summary,
            "locator_count": len(_LOCATOR_COUNT_RE.findall(code))}
