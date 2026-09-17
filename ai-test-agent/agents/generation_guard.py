"""生成即验证（C1）与结构化错误回灌（B2）的纯函数守卫层。

设计原则（对齐项目计划：Agent 纯函数、DB 收敛 web 层）：
- 本模块不触碰 DB、不发起写操作；只做「静态 Schema 校验」「只读 dry-run 探测」
  「面向 AI 的可行动结构化错误」三件事，供 api_tester / functional_tester 复用，
  也供 tools/verify_phase4_gen.py 离线直接调用。
- dry-run 严格只读：仅 GET / OPTIONS / 参数校验类探测；POST/PUT/DELETE/PATCH 一律跳过，
  严禁写操作 / 落库。无真实环境时走离线标注，如实说明，绝不伪造可达。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# 写方法：dry-run 严禁触碰（只允许只读探测）
WRITE_METHODS = {"POST", "PUT", "DELETE", "PATCH"}
READ_METHODS = {"GET", "OPTIONS", "HEAD"}

# 低置信阈值（B3）：与 web/review_service.py 保持一致
LOW_CONFIDENCE = 0.6


# ---------------- C1：静态 Schema 校验（离线可跑） ----------------
def static_validate_params(case: dict, endpoint: dict | None) -> list[str]:
    """对照 OpenAPI body schema 静态校验一条用例的 params。

    返回「可行动问题」列表（空 = 通过）。只做契约层面的硬校验：
    必填缺失 / 枚举越界 / 类型不符 / 数值越界。不做业务语义判断。
    """
    issues: list[str] = []
    if endpoint is None:
        return issues
    body = (endpoint.get("params") or {}).get("body") or {}
    if not body:
        return issues
    props: dict = body.get("properties", {})
    required: list[str] = list(body.get("required", []))
    params = case.get("params") or {}

    # 1) 必填字段（仅对 normal 类用例强校验；negative 本就测缺字段，不判错）
    category = str(case.get("category", "normal"))
    if category == "normal":
        missing = [f for f in required if f not in params or params.get(f) in (None, "")]
        if missing:
            issues.append(f"缺少必填参数: {', '.join(missing)}")

    # 2) 类型 / 枚举 / 数值边界
    for name, spec in props.items():
        if name not in params:
            continue
        val = params[name]
        ptype = str(spec.get("type", "string"))
        if ptype == "number" and not isinstance(val, (int, float)) or ptype == "integer" and not isinstance(val, int):
            # bool 是 int 子类，放行
            if not (ptype == "integer" and isinstance(val, bool)):
                issues.append(f"参数类型不符: {name} 期望 {ptype} 实际 {type(val).__name__}")
        if ptype == "string" and not isinstance(val, str):
            issues.append(f"参数类型不符: {name} 期望 string 实际 {type(val).__name__}")
        enum = spec.get("enum")
        if enum and val not in enum:
            issues.append(f"参数越界: {name} 不在枚举 {enum} 内")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            minimum = spec.get("minimum")
            if minimum is not None and val < minimum:
                issues.append(f"参数越界: {name}={val} 小于 minimum={minimum}")
            maxlen = spec.get("maxLength")
            if isinstance(val, str) and maxlen is not None and len(val) > maxlen:
                issues.append(f"参数越界: {name} 长度 {len(val)} 超过 maxLength={maxlen}")
    return issues


# ---------------- C1：动态 dry-run（只读探测，离线如实标注） ----------------
def dry_run_probe(method: str, path: str, base_url: str, params: dict | None = None,
                  timeout: float = 3.0) -> dict:
    """对真实或本地 Mock 环境发只读探测。

    - 写方法（POST/PUT/DELETE/PATCH）：直接返回 skipped_write，绝不发请求。
    - GET/OPTIONS：拼 query 发只读请求；连接失败/超时 → offline 如实标注，不判幻觉。
    返回 {mode: live/offline/skipped_write, reachable, status, note, suggestion}。
    """
    m = (method or "GET").upper()
    if m in WRITE_METHODS:
        return {"mode": "skipped_write", "reachable": False, "status": None,
                "note": f"{m} 为写操作，dry-run 跳过（严禁写操作/落库）", "suggestion": ""}
    if not base_url:
        return {"mode": "offline", "reachable": False, "status": None,
                "note": "未配置 base_url，dry-run 走离线标注", "suggestion": ""}

    url = base_url.rstrip("/") + path
    qs = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if k in _query_param_names(path)})
    if qs:
        url = f"{url}?{qs}"
    req = urllib.request.Request(url, method=m if m in READ_METHODS else "GET",
                                 headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = resp.getcode()
            note = f"只读探测命中 HTTP {code}"
            reachable = True
            status = code
    except urllib.error.HTTPError as e:
        # 服务在线但返回 4xx：契约/可达性信号（如 404=路径幻觉嫌疑）
        reachable = True
        status = e.code
        note = f"只读探测返回 HTTP {e.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        # 无真实环境 / 服务未起 → 离线如实标注，不判幻觉
        return {"mode": "offline", "reachable": False, "status": None,
                "note": f"被测环境不可达（{type(e).__name__}），dry-run 走离线标注",
                "suggestion": ""}
    return {"mode": "live", "reachable": reachable, "status": status, "note": note,
            "suggestion": _suggest_for_status(status, path)}


def _query_param_names(path: str) -> set[str]:
    import re

    return set(re.findall(r"\{(\w+)\}", path))


def _suggest_for_status(status: int | None, path: str) -> str:
    if status == 404:
        return f"路径 {path} 返回 404，疑似接口幻觉，建议核对 OpenAPI paths 或环境路由前缀"
    if status and status >= 500:
        return "服务端 5xx，环境异常，建议先确认被测服务健康"
    return ""


# ---------------- C1：汇总一条用例的「生成即验证」结论 ----------------
def verify_api_case(case: dict, endpoint_map: dict[tuple[str, str], dict],
                    base_url: str | None = None) -> dict:
    """对一条 API 用例做静态校验 + 只读 dry-run，返回验证结论并判定「幻觉嫌疑」。

    结论挂在用例上（前端可见）：
    {static:[...], dry_run:{...}, suspect:bool, reasons:[...], suggestion:str}
    """
    m = str(case.get("method", "")).upper()
    path = case.get("path", "")
    endpoint = endpoint_map.get((m, path))

    static_issues = static_validate_params(case, endpoint)
    dry = dry_run_probe(m, path, base_url or "", case.get("params"))

    reasons: list[str] = []
    suggestion = ""
    # 静态契约问题 → 直接幻觉嫌疑（离线即可判定）
    for s in static_issues:
        reasons.append(f"静态校验: {s}")
    # 在线 dry-run 命中 404 → 路径幻觉嫌疑（离线时不判）
    if dry.get("mode") == "live" and dry.get("status") == 404:
        reasons.append(f"dry-run: {dry.get('note')}")
        suggestion = dry.get("suggestion", "")
    if static_issues:
        suggestion = suggestion or "对照 OpenAPI Schema 修正参数（必填/类型/枚举/边界）"

    return {
        "static": static_issues,
        "dry_run": dry,
        "suspect": bool(reasons),
        "reasons": reasons,
        "suggestion": suggestion,
    }


# ---------------- B2：面向 AI 的可行动结构化错误 ----------------
def format_feedback(errors: list[str], round_no: int) -> str:
    """把程序校验错误组织成可行动的回灌文本（带错误码 + 信息）。"""
    if not errors:
        return ""
    lines = [f"【第 {round_no} 次程序校验未通过，请按以下错误修正后重新输出完整 JSON】"]
    for i, e in enumerate(errors, 1):
        lines.append(f"{i}. {e}")
    lines.append("要求：只修正上述问题，保持原有用例数量与结构，不要输出多余解释。")
    return "\n".join(lines)


# ---------------- C1：UI 定位器在线预检（复用三期 ui_service 探针；离线如实降级） ----------------
def ui_locator_precheck(locator_type: str, value: str, base_url: str,
                        ui_service_url: str = "", timeout: float = 25.0) -> dict:
    """用 ui_service 对一个定位器做「可达性」在线预检（只读，不操作业务数据）。

    - ui_service 不可达 → offline/degraded 如实标注，不判幻觉（无真实环境走离线）。
    - 在线且元素命中 → reachable。
    - 在线但 ELEMENT_NOT_FOUND → 标「幻觉嫌疑」并给替代定位建议。
    返回 {mode: live/offline, reachable, suspect, reason, suggestion}。
    """
    if not ui_service_url or not base_url:
        return {"mode": "offline", "reachable": False, "suspect": False,
                "reason": "未配置 ui_service / base_url，走离线标注", "suggestion": ""}
    svc = ui_service_url.rstrip("/")
    expr = _ui_locator_expr(locator_type or "css", value or "")
    code = (
        f"await page.goto({json.dumps(base_url)}, {{ waitUntil: 'domcontentloaded', timeout: 30000 }});\n"
        f"const __loc = {expr};\n"
        f"if ((await __loc.count()) === 0) {{ throw new Error('ELEMENT_NOT_FOUND'); }}\n"
    )
    payload = json.dumps({"task_id": "precheck", "test_code": code,
                         "base_url": base_url, "timeout": int(timeout * 1000)}).encode()
    req = urllib.request.Request(svc + "/api/ui/run", data=payload,
                                headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
        result = json.loads(raw) if raw else {}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"mode": "offline", "reachable": False, "suspect": False,
                "reason": f"ui_service 不可达（{type(e).__name__}），走离线标注", "suggestion": ""}
    except Exception as e:  # noqa: BLE001
        return {"mode": "offline", "reachable": False, "suspect": False,
                "reason": f"ui_service 响应异常: {type(e).__name__}", "suggestion": ""}

    status = (result.get("status") or "").lower()
    if status == "success":
        return {"mode": "live", "reachable": True, "suspect": False, "reason": "定位器命中", "suggestion": ""}
    # 在线但执行失败：区分元素找不到（幻觉嫌疑）与其它执行错误
    err = str(result.get("error") or "")
    suspect = "ELEMENT_NOT_FOUND" in err or "Timeout" in err or "not found" in err.lower()
    suggestion = ""
    if suspect:
        suggestion = ("定位器不可达，建议：优先 role/label/placeholder 语义定位，"
                      "或放宽 text 模糊匹配 / 增加等待时间")
    return {"mode": "live", "reachable": False, "suspect": suspect,
            "reason": err[:200], "suggestion": suggestion}


def _ui_locator_expr(locator_type: str, value: str) -> str:
    v = json.dumps(value, ensure_ascii=False)
    if locator_type == "id":
        return f"page.locator('[id=' + {v} + ']')"
    if locator_type == "text":
        return f"page.getByText({v}, {{ exact: false }})"
    if locator_type in ("role", "label", "placeholder", "testid"):
        return f"page.getBy{locator_type[:1].upper() + locator_type[1:] if locator_type!='role' else 'Role'}({v})"
    return f"page.locator({v})"


def clamp_confidence(value: Any, default: float = 1.0) -> float:
    """把模型输出的 confidence 收敛到 [0,1]；缺失/非法时给默认值（默认高置信，不打扰审核）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return float(default)
    if v < 0.0:
        return 0.0
    if v > 1.0:
        return 1.0
    return v


def needs_review(confidence: float, source_ref: str = "") -> bool:
    """B3：低置信（<0.6）或无出处 → 进人工审核队列。"""
    if confidence < LOW_CONFIDENCE:
        return True
    if not str(source_ref or "").strip():
        return True
    return False
