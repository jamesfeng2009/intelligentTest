"""API 自动化内核 —— 纯函数执行引擎（不直接碰 DB，由 router 传参）。

能力：
- safe_eval：ast 白名单表达式求值（禁止 import/eval/exec/属性访问/危险内建）
- run_sandbox_script：受限 Python 子集前后置脚本（log / set_variable）
- 最小 JSONPath（标准库实现，无第三方依赖）
- {{var}} 变量注入（URL/query/header/body）
- 5 类提取器：body / header / cookie / status_code / response_time（默认值兜底不中断）
- 9 断言目标 × 12 比较器（失败专属错误模板）
- IF / LOOP / WAIT 流程控制
- run_case：执行 steps，返回结构化证据
- 多格式导入解析器：Postman Collection v2.1 / cURL / HAR / Fiddler SAZ（zip，防 zip-slip）
- 多格式导出构建器：OpenAPI 3.0 JSON/YAML / Swagger 2.0 / Postman v2.1
- WebSocket 协议执行器：ws(s):// 连接 → 消息序列收发 → 逐帧断言/超时
"""
from __future__ import annotations

import ast
import base64
import io
import json
import re
import time
import zipfile
from typing import Any, Callable

# ----------------------------- safe_eval 白名单 -----------------------------

# 允许的表达式 AST 节点
_ALLOWED_EXPR_NODES: set[type] = {
    ast.Expression, ast.Name, ast.Constant, ast.Load,
    ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow,
    ast.USub, ast.UAdd, ast.Not,
    ast.And, ast.Or,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Is, ast.IsNot, ast.In, ast.NotIn,
    ast.Call, ast.keyword, ast.Subscript, ast.Index, ast.Slice,
    ast.List, ast.Tuple, ast.Dict, ast.Set,
    ast.IfExp, ast.comprehension, ast.ListComp, ast.GeneratorExp,
}

# 白名单内建函数（纯函数、无副作用）
_WHITELIST_FUNCS: dict[str, Callable] = {
    "len": len, "str": str, "int": int, "float": float, "bool": bool,
    "abs": abs, "min": min, "max": max, "sum": sum, "sorted": sorted,
    "list": list, "dict": dict, "set": set, "tuple": tuple, "range": range,
    "type": type, "round": round, "enumerate": enumerate, "zip": zip,
}

# 禁止出现的名字（防止绕过）
_FORBIDDEN_NAMES = {
    "eval", "exec", "compile", "open", "input", "__import__",
    "globals", "locals", "vars", "dir", "getattr", "setattr", "delattr",
}


class SandboxError(Exception):
    """沙箱安全限制或运行错误。"""

    def __init__(self, message: str, touched_values: list | None = None):
        super().__init__(message)
        # 异常前生成/修改的值可能已用于 URL 或错误消息，必须交给证据脱敏。
        self.touched_values = list(touched_values or [])


def _check_allowed(node: ast.AST) -> None:
    """递归校验 AST，拒绝一切非白名单节点（尤其 Attribute / Import）。"""
    for child in ast.walk(node):
        if type(child) not in _ALLOWED_EXPR_NODES:
            raise SandboxError(f"不允许的语法节点: {type(child).__name__}")
        if isinstance(child, ast.Name):
            if child.id in _FORBIDDEN_NAMES:
                raise SandboxError(f"禁止使用标识符: {child.id}")
        if isinstance(child, ast.Attribute):
            raise SandboxError("禁止属性访问（防止访问危险对象）")
        if isinstance(child, ast.Call) and isinstance(child.func, ast.Name):
            if child.func.id not in _WHITELIST_FUNCS:
                raise SandboxError(f"禁止调用函数: {child.func.id}")


def safe_eval(expr: str, context: dict | None = None) -> Any:
    """安全求值表达式。仅允许白名单运算 / 比较 / 白名单函数。"""
    if expr is None or str(expr).strip() == "":
        return None
    try:
        tree = ast.parse(str(expr), mode="eval")
    except SyntaxError as e:
        raise SandboxError(f"表达式语法错误: {e}") from e
    _check_allowed(tree)
    env = dict(_WHITELIST_FUNCS)
    env.update(context or {})
    # 用受限 globals 执行（无 __builtins__）
    return eval(compile(tree, "<safe_eval>", "eval"), {"__builtins__": {}}, env)  # noqa: S307


# ----------------------------- 受限脚本沙箱 -----------------------------

_ALLOWED_STMT_NODES: set[type] = {
    ast.Module, ast.Expr, ast.Assign, ast.AnnAssign, ast.AugAssign,
    ast.If, ast.For, ast.While, ast.Pass, ast.Break, ast.Continue,
    ast.Import, ast.ImportFrom,  # 仅用于检测后拒绝
}


# 脚本语句级允许节点（表达式节点复用 _ALLOWED_EXPR_NODES）
_ALLOWED_STMT_NODES: set[type] = {
    ast.Module, ast.Expr, ast.Assign, ast.AnnAssign, ast.AugAssign,
    ast.If, ast.For, ast.While, ast.Pass, ast.Break, ast.Continue,
    ast.Store, ast.Load,
}
_SCRIPT_EXTRA_FUNCS = {"log", "set_variable", "print"}


def _check_statements(tree: ast.AST) -> None:
    """单次遍历：拒绝危险节点 / 危险调用 / 危险标识符，其余白名单放行。"""
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            raise SandboxError("禁止 import 语句")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            raise SandboxError("禁止定义函数/类")
        if isinstance(node, ast.Attribute):
            raise SandboxError("禁止属性访问（防止访问危险对象）")
        if isinstance(node, ast.Name) and node.id in _FORBIDDEN_NAMES:
            raise SandboxError(f"禁止使用标识符: {node.id}")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id not in _WHITELIST_FUNCS and node.func.id not in _SCRIPT_EXTRA_FUNCS:
                raise SandboxError(f"禁止调用函数: {node.func.id}")
        # 语句/表达式节点白名单（拒绝 ast.walk 中未预期的任意节点，如 Subscript 之外的下标等）
        if not isinstance(node, tuple(_ALLOWED_EXPR_NODES)) and not isinstance(node, tuple(_ALLOWED_STMT_NODES)):
            raise SandboxError(f"不允许的语法节点: {type(node).__name__}")


def run_sandbox_script(src: str, ctx: dict | None = None, timeout: float = 2.0) -> dict:
    """执行受限 Python 脚本子集。

    ctx 为变量字典（会被原地修改）。提供 log(msg) / set_variable(k, v)。
    返回 {"logs": [...], "variables": {...}}。超时抛出 SandboxTimeout；
    使用当前线程 trace 截止时间，确保 while True 也能退出且不留下后台线程。
    """
    result = {"logs": [], "variables": {}, "touched_values": []}
    if not src or not str(src).strip():
        return result
    ctx = ctx if ctx is not None else {}

    def log(msg: Any) -> None:
        result["logs"].append(str(msg))

    explicit_touched: list[Any] = []

    def set_variable(key: str, value: Any) -> None:
        ctx[str(key)] = value
        result["variables"][str(key)] = value
        explicit_touched.append(value)

    try:
        tree = ast.parse(str(src), mode="exec")
    except SyntaxError as e:
        raise SandboxError(f"脚本语法错误: {e}") from e
    _check_statements(tree)

    env = dict(_WHITELIST_FUNCS)
    env.update({
        "log": log, "set_variable": set_variable,
        "print": log,
        "True": True, "False": False, "None": None,
    })
    # ctx 变量作为局部/全局可见
    glb = {"__builtins__": {}}
    glb.update(env)
    glb.update(ctx)
    import sys

    class SandboxTimeout(TimeoutError):
        pass

    deadline = time.monotonic() + max(0.05, float(timeout))
    compiled = compile(tree, "<sandbox>", "exec")
    baseline_values: set[str] = set()
    touched_values: set[Any] = set()

    def _baseline(value: Any) -> None:
        if isinstance(value, dict):
            for item in value.values():
                _baseline(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                _baseline(item)
        elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
            baseline_values.add(str(value))

    def _record_touched(value: Any) -> None:
        if isinstance(value, dict):
            for item in value.values():
                _record_touched(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                _record_touched(item)
        elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
            if value not in (None, "") and str(value) not in baseline_values:
                touched_values.add(value)

    _baseline(ctx)

    def _error_values(exc: BaseException) -> list[Any]:
        """提取实际出现在异常文本中的变量值/直接字面量。"""
        message = str(exc)
        found: list[Any] = []
        seen: set[str] = set()

        def add(value: Any) -> None:
            if isinstance(value, dict):
                for item in value.values():
                    add(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    add(item)
            elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
                text = str(value)
                if text and text in message and text not in seen:
                    seen.add(text)
                    found.append(value)

        add(ctx)
        try:
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant):
                    add(node.value)
        except Exception:
            pass
        return found

    def _trace(frame, event, arg):
        if time.monotonic() > deadline:
            raise SandboxTimeout("脚本执行超时")
        # 在每行执行前记录相对初始上下文新出现的值；即使下一行清空变量，
        # 已用于 URL/日志的运行期值仍可在执行结束后纳入脱敏集合。
        if event == "line" and frame.f_code is compiled:
            try:
                for value in ctx.values():
                    _record_touched(value)
            except Exception:
                pass
        return _trace

    previous = sys.gettrace()
    try:
        sys.settrace(_trace)
        exec(compiled, glb, ctx)  # noqa: S102
    except SandboxTimeout as e:
        err = TimeoutError(f"脚本执行超过 {timeout:g}s")
        err.touched_values = list(touched_values) + explicit_touched
        raise err from e
    except SandboxError as e:
        e.touched_values = (list(touched_values) + explicit_touched +
                            _error_values(e))
        raise
    except Exception as e:  # 运行期错误（如除零、KeyError）向上抛
        raise SandboxError(f"脚本运行错误: {e}",
                           list(touched_values) + explicit_touched +
                           _error_values(e)) from e
    finally:
        sys.settrace(previous)
    result["touched_values"] = list(touched_values) + explicit_touched
    return result


# ----------------------------- 最小 JSONPath -----------------------------

def _resolve_index(token: str) -> Any:
    try:
        return int(token)
    except ValueError:
        return token


def json_path_get(data: Any, path: str) -> list[Any]:
    """最小 JSONPath：支持 $.a.b、$.a[0].b、$['a']、$.a.*。返回匹配值列表。"""
    if path is None:
        return [data]
    p = str(path).strip()
    # 去掉前缀 $ 或 $.
    p = re.sub(r"^\$\.?", "", p)
    # 切分：同时处理 .key 和 [token]
    tokens = re.findall(r"([^.\[\]]+)|\[([^[\]]+)\]", p)
    steps: list[str] = []
    for a, b in tokens:
        tok = a or b
        tok = tok.strip().strip("'\"")
        steps.append(tok)

    cur = [data]
    for step in steps:
        nxt: list[Any] = []
        if step == "*":
            for item in cur:
                if isinstance(item, list):
                    nxt.extend(item)
                elif isinstance(item, dict):
                    nxt.extend(item.values())
            cur = nxt
            continue
        idx = _resolve_index(step)
        for item in cur:
            try:
                if isinstance(item, list) and isinstance(idx, int):
                    nxt.append(item[idx])
                elif isinstance(item, dict) and idx in item:
                    nxt.append(item[idx])
                elif isinstance(item, dict) and step in item:
                    nxt.append(item[step])
            except (IndexError, KeyError, TypeError):
                continue
        cur = nxt
    return cur


def json_path_first(data: Any, path: str, default: Any = None) -> Any:
    vals = json_path_get(data, path)
    return vals[0] if vals else default


# ----------------------------- 变量注入 -----------------------------

_VAR_RE = re.compile(r"\{\{\s*([\w.]+)\s*\}\}")


def render_value(obj: Any, context: dict) -> Any:
    """递归渲染字符串中的 {{var}} 与 ${func()} 数据工厂引用。

    - {{var}}：变量池替换；
    - ${var}：变量池优先，未命中保留原样；
    - ${func(args)}：调用 web.data_factory 注册函数；解析失败抛 DataFactoryError（不静默吞）。
    dict / list 递归，str 替换，其余原样。
    """
    if isinstance(obj, str):
        def _sub(m: re.Match) -> str:
            name = m.group(1)
            if name in context:
                v = context[name]
                return json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
            return m.group(0)  # 找不到则保留原样
        rendered = _VAR_RE.sub(_sub, obj)
        # ${func()} 数据工厂引用：延迟 import 避免 web.data_factory <-> agents.api_flow 循环依赖
        try:
            from web.data_factory import resolve_refs
        except Exception:  # noqa: BLE001  独立运行 agents 包时无 web 层则跳过
            return rendered
        return resolve_refs(rendered, context)
    if isinstance(obj, dict):
        return {k: render_value(v, context) for k, v in obj.items()}
    if isinstance(obj, list):
        return [render_value(v, context) for v in obj]
    return obj


def merge_variables(*layers: dict | None) -> dict:
    """按优先级合并变量层（后者覆盖前者）。"""
    out: dict = {}
    for layer in layers:
        if layer:
            out.update(layer)
    return out


# ----------------------------- 提取器 -----------------------------

def _parse_set_cookies(headers: dict) -> dict:
    """从响应头解析 cookie 字典（兼容多个 Set-Cookie）。"""
    cookies: dict[str, str] = {}
    for k, v in (headers or {}).items():
        if k.lower() == "set-cookie":
            # 可能多条拼接，简单按逗号切分再按 ; 切分
            for block in re.split(r",\s*", str(v)):
                if "=" in block:
                    pair = block.split(";", 1)[0]
                    if "=" in pair:
                        ck, cv = pair.split("=", 1)
                        cookies[ck.strip()] = cv.strip()
    return cookies


def apply_extractors(response_ctx: dict, extractors: list[dict], runtime: dict) -> list[dict]:
    """从响应上下文提取变量写入 runtime。返回提取记录列表。

    response_ctx: {status_code, response_time, headers(dict), json(any), text(str)}
    extractor: {name, from: body|header|cookie|status_code|response_time, path, default}
    提取不到时：有 default 写 default；否则置空字符串且不报错中断。
    """
    records: list[dict] = []
    for ext in extractors or []:
        name = ext.get("name") or ext.get("key") or ""
        src = ext.get("from") or ext.get("source") or "body"
        path = ext.get("path", "")
        default = ext.get("default", "")
        value: Any = None
        found = True
        try:
            if src == "body":
                value = json_path_first(response_ctx.get("json"), path, None)
                found = value is not None or (path and json_path_get(response_ctx.get("json"), path))
            elif src == "header":
                # 大小写不敏感查找
                headers = response_ctx.get("headers") or {}
                lk = {k.lower(): v for k, v in headers.items()}
                value = lk.get(str(path).lower())
                found = value is not None
            elif src == "cookie":
                cookies = _parse_set_cookies(response_ctx.get("headers") or {})
                value = cookies.get(str(path))
                found = value is not None
            elif src == "status_code":
                value = response_ctx.get("status_code")
                found = value is not None
            elif src == "response_time":
                value = response_ctx.get("response_time")
                found = value is not None
        except Exception:
            found = False
            value = None

        if not found:
            value = default
            records.append({"name": name, "from": src, "value": value, "used_default": True})
        else:
            records.append({"name": name, "from": src, "value": value, "used_default": False})
        if name:
            runtime[name] = value
    return records


# ----------------------------- 断言（9 目标 × 12 比较器） -----------------------------

_TYPE_MAP = {
    "str": str, "string": str, "int": int, "integer": int,
    "float": (int, float), "number": (int, float), "bool": bool,
    "boolean": bool, "list": list, "array": list, "dict": dict, "object": dict,
    "null": type(None),
}


def _actual_for_target(target: str, path: str, resp: dict) -> Any:
    target = (target or "").lower()
    if target == "status_code":
        return resp.get("status_code")
    if target == "response_time":
        return resp.get("response_time")
    if target in ("body_json", "jsonpath_equals", "body_json_equals"):
        return json_path_first(resp.get("json"), path, None)
    if target == "jsonpath_null":
        return json_path_first(resp.get("json"), path, None)
    if target in ("header", "header_exists"):
        headers = resp.get("headers") or {}
        lk = {k.lower(): v for k, v in headers.items()}
        return lk.get(str(path).lower())
    if target in ("body_text", "body_contains"):
        return resp.get("text") or ""
    if target == "body_length":
        return len(resp.get("text") or "")
    if target == "response_schema":
        return resp.get("json")
    return None


def _coerce_number(v: Any) -> float | None:
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.strip())
        except ValueError:
            return None
    return None


def check_comparator(actual: Any, comparator: str, expected: Any) -> bool:
    """12 比较器。返回是否通过。"""
    comparator = (comparator or "equals").lower()
    try:
        if comparator == "equals":
            return actual == expected
        if comparator == "not_equals":
            return actual != expected
        if comparator == "exists":
            return actual is not None
        if comparator == "not_exists":
            return actual is None
        if comparator == "contains":
            return expected in (actual if isinstance(actual, (str, list, dict)) else str(actual))
        if comparator == "not_contains":
            return expected not in (actual if isinstance(actual, (str, list, dict)) else str(actual))
        if comparator == "regex":
            return re.search(str(expected), str(actual or "")) is not None
        if comparator in ("gt", "gte", "lt", "lte"):
            a, b = _coerce_number(actual), _coerce_number(expected)
            if a is None or b is None:
                return False
            return {"gt": a > b, "gte": a >= b, "lt": a < b, "lte": a <= b}[comparator]
        if comparator == "type_check":
            want = _TYPE_MAP.get(str(expected).lower())
            if want is None:
                return False
            if str(expected).lower() == "null":
                return actual is None
            return isinstance(actual, want) and not (str(expected).lower() in ("bool",) and isinstance(actual, int))
    except Exception:
        return False
    return False


def _check_schema(actual: Any, expected: Any) -> bool:
    """宽松 response_schema 校验：expected 为 {key: type_name}，支持一层嵌套。"""
    if not isinstance(expected, dict):
        return True
    if not isinstance(actual, dict):
        return False
    for k, vtype in expected.items():
        if k not in actual:
            return False
        if isinstance(vtype, dict):
            if not _check_schema(actual[k], vtype):
                return False
        else:
            want = _TYPE_MAP.get(str(vtype).lower())
            if want and not isinstance(actual[k], want):
                return False
    return True


def run_assertions(resp: dict, assertions: list[dict]) -> list[dict]:
    """执行断言，返回每条 {target, comparator, expected, actual, passed, message}。"""
    results: list[dict] = []
    for ass in assertions or []:
        target = ass.get("target") or ass.get("name") or "status_code"
        comparator = ass.get("comparator") or "equals"
        expected = ass.get("expected")
        path = ass.get("path", "")

        if target == "response_schema":
            ok = _check_schema(resp.get("json"), expected)
            actual = "<schema>"
        elif target == "jsonpath_null":
            actual = _actual_for_target(target, path, resp)
            ok = actual is None
        else:
            actual = _actual_for_target(target, path, resp)
            ok = check_comparator(actual, comparator, expected)

        if ok:
            msg = f"[{target}] 断言通过"
        else:
            msg = _fail_message(target, comparator, expected, actual, path)
        results.append({
            "target": target, "comparator": comparator, "expected": expected,
            "actual": actual, "passed": ok, "message": msg, "path": path,
        })
    return results


def _fail_message(target: str, comparator: str, expected: Any, actual: Any, path: str) -> str:
    """断言失败专属错误模板。"""
    ta = (target or "").lower()
    exp = json.dumps(expected, ensure_ascii=False) if isinstance(expected, (dict, list)) else expected
    act = json.dumps(actual, ensure_ascii=False) if isinstance(actual, (dict, list)) else actual
    if ta == "status_code":
        return f"状态码断言失败：期望 {expected}，实际 {actual}"
    if ta == "response_time":
        return f"响应耗时断言失败：期望{_cmp_word(comparator)} {expected}ms，实际 {actual}ms"
    if ta in ("body_json", "jsonpath_equals", "body_json_equals"):
        return f"Body 断言失败（JSONPath {path}）：期望 {exp}，实际 {act}"
    if ta == "jsonpath_null":
        return f"JSONPath {path} 应为 null，实际 {act}"
    if ta in ("header", "header_exists"):
        return f"Header 断言失败（{path}）：期望{_cmp_word(comparator)} {exp}，实际 {act}"
    if ta in ("body_text", "body_contains"):
        return f"Body 文本断言失败：期望{_cmp_word(comparator)} {exp}，实际 {act}"
    if ta == "body_length":
        return f"Body 长度断言失败：期望{_cmp_word(comparator)} {exp}，实际 {act}"
    if ta == "response_schema":
        return f"响应结构断言失败：期望符合 {exp}，实际 {act}"
    return f"断言失败：target={target} {comparator} expected={exp} actual={act}"


def _cmp_word(comparator: str) -> str:
    return {
        "equals": "等于", "not_equals": "不等于", "contains": "包含", "not_contains": "不包含",
        "gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "regex": "匹配正则",
        "exists": "存在", "not_exists": "不存在", "type_check": "类型为",
    }.get(comparator, comparator)


# ----------------------------- HTTP 请求构建 / 发送 -----------------------------

def build_request(endpoint: dict, context: dict, env: dict | None = None) -> dict:
    """根据端点定义 + 环境 + 变量，构建渲染后的请求。"""
    env = env or {}
    base_url = render_value(endpoint.get("_node_base_url") or env.get("base_url") or endpoint.get("base_url") or "", context)
    path = render_value(endpoint.get("path") or "", context)
    url = f"{base_url.rstrip('/')}/{path.lstrip('/')}" if base_url and path else (path or base_url)

    headers = dict(env.get("headers") or {})
    headers.update(endpoint.get("headers") or {})
    headers = render_value(headers, context)

    # params：可能是 list[{name,value}] 或 dict
    params_raw = endpoint.get("params") or {}
    params: dict = {}
    if isinstance(params_raw, list):
        for p in params_raw:
            if isinstance(p, dict) and p.get("name") is not None:
                params[str(p["name"])] = render_value(p.get("value", ""), context)
    elif isinstance(params_raw, dict):
        params = render_value(params_raw, context)

    body = endpoint.get("body")
    body = render_value(body, context) if body else None
    method = (endpoint.get("method") or "GET").upper()
    return {
        "method": method, "url": url, "headers": headers,
        "params": params, "body": body,
    }


class RequestPolicyBlocked(Exception):
    """请求在发送前被环境/清理策略拒绝；不得作为普通断言失败或环境故障。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.reason_code = code


def default_sender(req: dict, timeout: int = 15) -> dict:
    """真实 HTTP 发送（requests）。可被测试 monkeypatch 替换。"""
    import requests  # 延迟导入

    timeout = float(req.get("_timeout", timeout) or timeout)
    kwargs: dict[str, Any] = {"headers": req.get("headers"), "params": req.get("params"), "timeout": timeout}
    if req.get("body") is not None and req["method"] not in ("GET", "HEAD"):
        if isinstance(req["body"], (dict, list)):
            kwargs["json"] = req["body"]
        else:
            kwargs["data"] = req["body"]
    resp = requests.request(req["method"], req["url"], **kwargs)
    text = resp.text
    try:
        js = resp.json()
    except Exception:
        js = None
    return {
        "status_code": resp.status_code,
        "headers": dict(resp.headers),
        "text": text,
        "json": js,
        "response_time": 0,  # 由调用方计时
    }


# ----------------------------- 流程控制执行 -----------------------------

def _exec_request_node(node: dict, state: dict, endpoints_by_id: dict,
                       sender: Callable, sleep_func: Callable,
                       ws_sender: Callable | None = None) -> dict:
    """执行一个 request 节点。HTTP/HTTPS 走 sender；protocol=ws 走 ws_sender。"""
    name = node.get("name") or "request"
    t0 = time.time()
    ctx = state["variables"]
    ep_id = node.get("endpoint_id")
    ep = None
    if ep_id and int(ep_id) in endpoints_by_id:
        ep = endpoints_by_id[int(ep_id)]
    # 节点内联请求定义优先
    inline = {k: v for k, v in node.items() if k in
              ("method", "path", "base_url", "headers", "params", "body", "messages",
               "pre_script", "post_script", "assertions", "extractors", "protocol")}
    ep_def = dict(ep or {})
    ep_def.update(inline)
    ep_def["_node_base_url"] = node.get("base_url") or ""
    if "query" in node and "params" not in node:
        ep_def["params"] = node.get("query")
    if "json" in node and "body" not in node:
        ep_def["body"] = node.get("json")

    # ---- WebSocket 分支 ----
    if (ep_def.get("protocol") or "http").lower() == "ws":
        return _exec_ws_node(node, state, ep_def, ws_sender or default_ws_sender)

    logs: list[str] = []
    script_timeout = float((state.get("env") or {}).get("script_timeout") or 2.0)
    deadline = state.get("deadline")
    if deadline is not None:
        script_timeout = min(script_timeout, max(0.05, deadline - time.monotonic()))
    # 前置脚本超时必须形成 timeout 步骤，不能逃逸导致锁/报告悬挂。
    pre = node.get("pre_script") or ep_def.get("pre_script") or ""
    if pre:
        try:
            sr = run_sandbox_script(pre, ctx, timeout=script_timeout)
            logs.extend(sr["logs"])
            ctx.update(sr["variables"])
            state.setdefault("runtime_touched", []).extend(sr.get("touched_values") or [])
        except TimeoutError as exc:
            state.setdefault("runtime_touched", []).extend(getattr(exc, "touched_values", []) or [])
            return {"name": name, "type": "request", "status": "timeout",
                    "category": "pre_script_timeout", "error": str(exc), "logs": logs,
                    "duration_ms": int((time.time() - t0) * 1000)}
        except SandboxError as exc:
            state.setdefault("runtime_touched", []).extend(exc.touched_values or [])
            # 计数与 aborted 由 _exec_nodes 统一处理，避免双重 failed/total。
            return {"name": name, "type": "request", "status": "failed",
                    "category": "pre_script_error", "error": str(exc), "logs": logs,
                    "duration_ms": int((time.time() - t0) * 1000)}

    req = build_request(ep_def, ctx, state.get("env") or {})
    req["_policy_step"] = {"name": name, "method": req["method"], "path": ep_def.get("path") or "",
                           "auth_setup": bool(node.get("auth_setup") or ep_def.get("auth_setup")),
                           "cleanup": node.get("cleanup") or ep_def.get("cleanup"),
                           "resource": node.get("resource") or ep_def.get("resource"),
                           "resource_plan": state.get("resource_plan") or {},
                           "resource_id": node.get("resource_id") or ep_def.get("resource_id"),
                           "allow_non_resource_delete": node.get("allow_non_resource_delete")}
    unresolved = sorted(set(re.findall(r"\{\{\s*([\w.]+)\s*\}\}", json.dumps(
        {"url": req["url"], "headers": req["headers"], "params": req["params"], "body": req["body"]},
        ensure_ascii=False, default=str))))
    if unresolved:
        step_rec = {"name": name, "type": "request", "status": "blocked",
                    "error": f"缺少运行变量: {', '.join(unresolved)}；请配置前置提取或套件变量",
                    "category": "missing_variable", "duration_ms": 0, "logs": logs}
        # blocked 计数/中止同样由 _exec_nodes 统一执行。
        return step_rec
    step_rec: dict = {"name": name, "type": "request", "status": "running",
                      "request": {"method": req["method"], "url": req["url"]}, "logs": logs}
    if node.get("timeout") or (state.get("env") or {}).get("request_timeout"):
        req["_timeout"] = node.get("timeout") or state["env"].get("request_timeout")
    deadline = state.get("deadline")
    if deadline is not None:
        remaining = max(0.05, deadline - time.monotonic())
        req["_timeout"] = min(float(req.get("_timeout") or remaining), remaining)
    auth_ref = node.get("auth_ref") or ep_def.get("auth_ref")
    if auth_ref and state.get("auth_headers_by_ref"):
        auth_headers = state["auth_headers_by_ref"].get(int(auth_ref)) or {}
        # 显式请求/endpoint Header 优先于服务端鉴权注入。
        req["headers"] = {**auth_headers, **(req.get("headers") or {})}
    try:
        send_t0 = time.time()
        resp = sender(req)
        duration_ms = int((time.time() - send_t0) * 1000)
        resp["response_time"] = resp.get("response_time") or duration_ms

        # 提取变量
        extractors = node.get("extractors") or ep_def.get("extractors") or []
        ext_records = apply_extractors(resp, extractors, ctx)
        step_rec["extracted"] = ext_records

        # 断言
        assertions = node.get("assertions") or ep_def.get("assertions") or []
        ass_results = run_assertions(resp, assertions)
        step_rec["assertions"] = ass_results
        failed = [a for a in ass_results if not a["passed"]]

        # 后置脚本
        post = node.get("post_script") or ep_def.get("post_script") or ""
        if post:
            try:
                pr = run_sandbox_script(post, ctx, timeout=script_timeout)
                logs.extend(pr["logs"])
                ctx.update(pr["variables"])
                state.setdefault("runtime_touched", []).extend(pr.get("touched_values") or [])
            except TimeoutError as exc:
                state.setdefault("runtime_touched", []).extend(getattr(exc, "touched_values", []) or [])
                failed = failed + [{"target": "post_script", "passed": False,
                                     "message": f"后置脚本超时: {exc}"}]
                step_rec["status"] = "timeout"
                step_rec["category"] = "post_script_timeout"
                step_rec["error"] = str(exc)
            except SandboxError as exc:
                state.setdefault("runtime_touched", []).extend(exc.touched_values or [])
                failed = failed + [{"target": "post_script", "passed": False,
                                     "message": f"后置脚本错误: {exc}"}]
                step_rec["status"] = "failed"
                step_rec["category"] = "post_script_error"
                step_rec["error"] = str(exc)

        step_rec["status_code"] = resp["status_code"]
        step_rec["response_time"] = resp["response_time"]
        if step_rec.get("status") in ("timeout", "failed") and step_rec.get("error"):
            # 保留 post_script 的 category/status/error；断言失败时汇总原因。
            if failed and step_rec.get("category") != "post_script_error":
                step_rec["error"] = "; ".join(a["message"] for a in failed)
        elif failed:
            step_rec["status"] = "failed"
            step_rec["error"] = "; ".join(a["message"] for a in failed)
        else:
            step_rec["status"] = "passed"
    except RequestPolicyBlocked as e:
        step_rec["status"] = "blocked"
        step_rec["category"] = "policy_blocked"
        step_rec["reason_code"] = e.code
        step_rec["error"] = str(e)
        step_rec["duration_ms"] = int((time.time() - t0) * 1000)
        return step_rec
    except Exception as e:  # 网络/发送错误属于 error/timeout，不是断言失败
        from web.execution import sanitize_error

        exception_names = {cls.__name__ for cls in type(e).__mro__}
        is_timeout = bool(exception_names & {"Timeout", "ConnectTimeout", "ReadTimeout"}) or "timed out" in str(e).lower()
        step_rec["status"] = "timeout" if is_timeout else "error"
        step_rec["category"] = "request_timeout" if is_timeout else "environment_or_request_error"
        step_rec["error"] = sanitize_error(f"请求{'超时' if is_timeout else '执行异常'}: {e}")
    step_rec["duration_ms"] = int((time.time() - t0) * 1000)
    return step_rec


def _skip_node(node: dict) -> dict:
    return {
        "name": node.get("name") or node.get("type") or "request",
        "type": node.get("type") or "request",
        "status": "skipped",
        "error": "前序步骤失败/中止，本步骤未执行",
        "duration_ms": 0,
    }


def _expression_error_values(expression: Any, exc: BaseException,
                             variables: dict) -> list[str]:
    """收集表达式异常消息中实际出现的字面量/变量值，供证据脱敏。"""
    message = str(exc)
    candidates: list[Any] = []

    def walk_values(value: Any) -> None:
        if isinstance(value, dict):
            for item in value.values():
                walk_values(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk_values(item)
        else:
            candidates.append(value)

    walk_values(variables or {})
    try:
        for node in ast.walk(ast.parse(str(expression), mode="eval")):
            if isinstance(node, ast.Constant):
                candidates.append(node.value)
    except Exception:
        pass
    found: list[str] = []
    for value in candidates:
        if isinstance(value, bool) or value is None:
            continue
        text = str(value)
        if text and text in message and text not in found:
            found.append(text)
    return found


def _exec_nodes(nodes: list, state: dict, endpoints_by_id: dict,
                sender: Callable, sleep_func: Callable,
                ws_sender: Callable | None = None) -> list[dict]:
    """递归执行节点数组，遇到失败默认中断（IF 的 then/else 同理）。"""
    records: list[dict] = []
    for node in nodes or []:
        ntype = node.get("type") or "request"
        deadline = state.get("deadline")
        if deadline is not None and time.monotonic() >= deadline and not state.get("aborted"):
            rec = {"name": node.get("name") or ntype, "type": ntype, "status": "timeout",
                   "category": "suite_deadline", "error": "达到套件/用例总时限，后续节点已终止",
                   "duration_ms": 0}
            records.append(rec)
            state["timeout"] = state.get("timeout", 0) + 1
            state["aborted"] = True
            continue
        if state.get("aborted"):
            records.append(_skip_node(node))
            state["skipped"] = state.get("skipped", 0) + 1
            continue
        if ntype == "request":
            rec = _exec_request_node(node, state, endpoints_by_id, sender, sleep_func, ws_sender)
            records.append(rec)
            if rec["status"] in ("failed", "error", "timeout", "blocked"):
                state[rec["status"]] = state.get(rec["status"], 0) + 1
                state["aborted"] = True
                continue
            state["passed"] += 1
        elif ntype == "if":
            cond = node.get("condition", "")
            try:
                ok = bool(safe_eval(cond, state["variables"]))
            except Exception as e:
                from web.execution import sanitize_error
                if isinstance(e, SandboxError):
                    state.setdefault("runtime_touched", []).extend(e.touched_values or [])
                state.setdefault("runtime_touched", []).extend(
                    _expression_error_values(cond, e, state["variables"]))
                records.append({"name": node.get("name", "if"), "type": "if",
                                "status": "error",
                                "category": "condition_evaluation_error",
                                "error": sanitize_error(f"条件表达式错误: {e}"),
                                "duration_ms": 0})
                state["error"] = state.get("error", 0) + 1
                state["aborted"] = True
                continue
            branch = node.get("then") if ok else node.get("else")
            rec = {"name": node.get("name") or "if", "type": "if", "status": "passed",
                   "condition": cond, "took_branch": "then" if ok else "else",
                   "duration_ms": 0, "children": _exec_nodes(branch or [], state, endpoints_by_id, sender, sleep_func, ws_sender)}
            records.append(rec)
        elif ntype == "loop":
            try:
                rec = _exec_loop(node, state, endpoints_by_id, sender, sleep_func, ws_sender)
            except Exception as exc:
                from web.execution import sanitize_error
                expression = node.get("items") if node.get("items") else (
                    node.get("count") or node.get("times") or 0)
                state.setdefault("runtime_touched", []).extend(
                    _expression_error_values(expression, exc, state["variables"]))
                rec = {"name": node.get("name") or "loop", "type": "loop",
                       "status": "error", "category": "invalid_loop_definition",
                       "error": sanitize_error(f"循环定义无效: {exc}"),
                       "children": [], "duration_ms": 0}
                state["error"] = state.get("error", 0) + 1
                state["aborted"] = True
            records.append(rec)
        elif ntype == "wait":
            ms = node.get("ms") or node.get("duration_ms") or 0
            try:
                ms = int(safe_eval(str(ms), state["variables"]))
            except Exception as exc:
                try:
                    ms = int(ms)
                except (TypeError, ValueError):
                    from web.execution import sanitize_error
                    state.setdefault("runtime_touched", []).extend(
                        _expression_error_values(ms, exc, state["variables"]))
                    records.append({"name": node.get("name") or "wait", "type": "wait",
                                    "status": "error", "category": "invalid_wait_duration",
                                    "error": sanitize_error(f"等待时长无效: {exc}"),
                                    "duration_ms": 0})
                    state["error"] = state.get("error", 0) + 1
                    state["aborted"] = True
                    continue
            sleep_func(min(max(ms, 0), 60000))
            records.append({"name": node.get("name") or "wait", "type": "wait",
                            "status": "passed", "ms": ms, "duration_ms": ms})
        else:
            records.append({"name": node.get("name") or ntype, "type": ntype,
                            "status": "error", "error": f"未知节点类型: {ntype}", "duration_ms": 0})
            state["error"] = state.get("error", 0) + 1
            state["aborted"] = True
    return records


def _exec_loop(node: dict, state: dict, endpoints_by_id: dict,
               sender: Callable, sleep_func: Callable,
               ws_sender: Callable | None = None) -> dict:
    """LOOP：支持 count 次数 或 items 数组迭代（item_var 为每项变量名）。"""
    name = node.get("name") or "loop"
    ctx = state["variables"]
    item_var = node.get("item_var") or "item"
    children: list[dict] = []
    iterations = 0

    if node.get("items"):
        items_expr = node.get("items")
        try:
            items = safe_eval(str(items_expr), ctx)
        except SandboxError:
            items = ctx.get(str(items_expr))
        if items is None:
            items = []
        for it in items:
            if state["aborted"]:
                break
            ctx[item_var] = it
            children.extend(_exec_nodes(node.get("body") or [], state, endpoints_by_id, sender, sleep_func, ws_sender))
            iterations += 1
    else:
        count_expr = node.get("count") or node.get("times") or 0
        try:
            count = int(safe_eval(str(count_expr), ctx))
        except SandboxError:
            count = int(count_expr) if str(count_expr).isdigit() else 0
        count = min(max(count, 0), 1000)  # 安全阀
        for i in range(count):
            if state["aborted"]:
                break
            ctx[item_var] = i
            children.extend(_exec_nodes(node.get("body") or [], state, endpoints_by_id, sender, sleep_func, ws_sender))
            iterations += 1
    loop_status = "passed"
    if state.get("timeout"):
        loop_status = "timeout"
    elif state.get("error"):
        loop_status = "error"
    elif state["aborted"]:
        loop_status = "failed"
    return {"name": name, "type": "loop", "status": loop_status,
            "iterations": iterations, "children": children, "duration_ms": 0}


def run_case(case: dict, endpoints_by_id: dict | None = None, env: dict | None = None,
             variable_pool: dict | None = None, sender: Callable | None = None,
             setup_sender: Callable | None = None, cleanup_sender: Callable | None = None,
             sleep_func: Callable | None = None,
             ws_sender: Callable | None = None, timeout_seconds: float | None = None,
             variables_resolved: bool = False,
             auth_headers_by_ref: dict[int, dict] | None = None) -> dict:
    """执行一个 API 用例，返回结构化证据。

    case: {steps, variables, pre_script, post_script, endpoint_id}
    endpoints_by_id: {id: endpoint_dict}
    env: {base_url, headers, variables}
    variable_pool: {key: value} 全局/环境变量
    sender: 可注入的 HTTP 发送器（测试用 mock）
    ws_sender: 可注入的 WebSocket 发送器（测试用 mock）
    """
    sender = sender or default_sender
    sleep_func = sleep_func or time.sleep
    ws_sender = ws_sender or default_ws_sender
    endpoints_by_id = endpoints_by_id or {}
    env = env or {}

    # 路由器已按“项目<环境<套件<用例<本次运行”完整合并；直接调用时保留原语义。
    ctx = (merge_variables(variable_pool, env.get("variables")) if variables_resolved
           else merge_variables(variable_pool, env.get("variables"), case.get("variables")))
    state = {"variables": ctx, "env": env, "passed": 0, "failed": 0, "error": 0,
             "timeout": 0, "skipped": 0, "blocked": 0, "aborted": False,
             "deadline": (time.monotonic() + float(timeout_seconds)) if timeout_seconds else None,
             "resource_plan": case.get("resource_plan") or {},
             "auth_headers_by_ref": auth_headers_by_ref or {}}

    logs_all: list[str] = []
    # 用例级前置脚本
    if case.get("pre_script"):
        script_timeout = float(env.get("script_timeout") or 2.0)
        if state["deadline"] is not None:
            script_timeout = min(script_timeout, max(0.05, state["deadline"] - time.monotonic()))
        try:
            sr = run_sandbox_script(case["pre_script"], ctx, timeout=script_timeout)
            logs_all.extend(sr["logs"])
            ctx.update(sr["variables"])
            state.setdefault("runtime_touched", []).extend(sr.get("touched_values") or [])
        except TimeoutError as exc:
            touched = getattr(exc, "touched_values", []) or []
            rec = {"name": "case_pre_script", "type": "script", "status": "timeout",
                   "category": "pre_script_timeout", "error": str(exc), "duration_ms": 0}
            return {"status": "timeout", "total": 1, "passed": 0, "failed": 0, "error": 0,
                    "timeout": 1, "skipped": 0, "blocked": 0, "passed_rate": 0,
                    "steps": [rec], "logs": logs_all, "variables": ctx,
                    "_runtime_touched": touched}
        except SandboxError as exc:
            rec = {"name": "case_pre_script", "type": "script", "status": "failed",
                   "category": "pre_script_error", "error": str(exc), "duration_ms": 0}
            return {"status": "failed", "total": 1, "passed": 0, "failed": 1, "error": 0,
                    "timeout": 0, "skipped": 0, "blocked": 0, "passed_rate": 0,
                    "steps": [rec], "logs": logs_all, "variables": ctx,
                    "_runtime_touched": exc.touched_values or []}

    steps = case.get("steps") or []
    # 没有 steps 但有 endpoint_id → 退化为单请求
    if not steps and case.get("endpoint_id"):
        steps = [{"type": "request", "name": case.get("name") or "request",
                  "endpoint_id": case["endpoint_id"]}]

    setup_records: list[dict] = []
    setup_counts = {k: 0 for k in ("passed", "failed", "error", "timeout", "skipped", "blocked")}
    if case.get("setup_steps"):
        setup_state = dict(state)
        setup_state["runtime_touched"] = list(state.get("runtime_touched") or [])
        setup_state.update({"passed": 0, "failed": 0, "error": 0, "timeout": 0,
                            "skipped": 0, "blocked": 0, "aborted": False})
        setup_records = _exec_nodes(case.get("setup_steps") or [], setup_state,
                                    endpoints_by_id, setup_sender or sender, sleep_func, ws_sender)
        for key in setup_counts:
            setup_counts[key] = setup_state[key]
        # setup 提取的变量写回主上下文；失败则不启动主业务步骤，避免带着缺失 token 创建资源。
        ctx.update(setup_state["variables"])
        state["variables"] = ctx
        if setup_state["failed"] or setup_state["error"] or setup_state["timeout"] or setup_state["blocked"]:
            state["aborted"] = True

    if state.get("aborted") and any(r.get("status") in ("failed", "error", "timeout", "blocked")
                                    for r in setup_records):
        main_records = [{"name": "main", "type": "case", "status": "skipped",
                         "error": "setup 未通过，主流程未执行"}]
        for step in steps:
            main_records.append(_skip_node(step))
        step_records = main_records
        state["skipped"] += len(steps)
    else:
        step_records = _exec_nodes(steps, state, endpoints_by_id, sender, sleep_func, ws_sender)
    logs_all = _flatten_logs(step_records) + _flatten_logs(setup_records)

    # 用例级后置脚本（setup 失败、主流程未启动时不执行）
    if case.get("post_script") and not (state.get("aborted") and setup_records):
        try:
            script_timeout = float(env.get("script_timeout") or 2.0)
            if state["deadline"] is not None:
                script_timeout = min(script_timeout, max(0.05, state["deadline"] - time.monotonic()))
            pr = run_sandbox_script(case["post_script"], ctx, timeout=script_timeout)
            logs_all = list(logs_all) + pr["logs"]
            ctx.update(pr["variables"])
            state.setdefault("runtime_touched", []).extend(pr.get("touched_values") or [])
        except TimeoutError as e:
            state["timeout"] += 1
            state.setdefault("runtime_touched", []).extend(getattr(e, "touched_values", []) or [])
            step_records.append({"name": "case_post_script", "type": "script",
                                 "status": "timeout", "category": "post_script_timeout",
                                 "error": str(e), "duration_ms": 0})
        except SandboxError as e:
            state["failed"] += 1
            state.setdefault("runtime_touched", []).extend(e.touched_values or [])
            step_records.append({"name": "case_post_script", "type": "script",
                                 "status": "failed", "category": "post_script_error",
                                 "error": str(e), "duration_ms": 0})

    main_counts = {k: state[k] for k in ("passed", "failed", "error", "timeout", "skipped", "blocked")}
    main_total = sum(main_counts[k] for k in ("passed", "failed", "error", "timeout"))
    main_status = ("timeout" if main_counts["timeout"] else "error" if main_counts["error"]
                   else "blocked" if main_total == 0 or main_counts["blocked"] or main_counts["skipped"]
                   else "failed" if main_counts["failed"] else "passed")
    cleanup_records: list[dict] = []
    cleanup_counts = {k: 0 for k in ("passed", "failed", "error", "timeout", "skipped", "blocked")}
    cleanup_status = "not_requested"
    cleanup_policy = case.get("cleanup_policy") or {}
    teardown = case.get("teardown_steps") or []
    should_cleanup = bool(teardown)
    resource_id_var = str((case.get("resource_plan") or {}).get("id_variable") or "")
    resource_not_created = bool(resource_id_var and resource_id_var not in ctx and
                                main_status == "blocked")
    if should_cleanup and setup_records and any(
            r.get("status") in ("failed", "error", "timeout", "blocked") for r in setup_records):
        cleanup_status = "skipped_setup_failed"
        cleanup_counts["skipped"] = len(teardown)
        cleanup_records = [{"name": s.get("name") or "cleanup", "type": "request",
                            "status": "skipped", "category": "setup_failed",
                            "error": "setup 未通过，未进入资源创建主流程；清理未执行"}
                           for s in teardown]
    elif should_cleanup and resource_not_created:
        cleanup_status = "skipped_resource_not_created"
        cleanup_counts["skipped"] = len(teardown)
        cleanup_records = [{"name": s.get("name") or "cleanup", "type": "request",
                            "status": "skipped", "category": "resource_not_created",
                            "error": "主流程在资源创建前阻断；没有可清理的资源 ID"}
                           for s in teardown]
    elif should_cleanup:
        on_failure = str(cleanup_policy.get("on_failure") or "always")
        if main_status != "passed" and on_failure == "preserve":
            cleanup_status = "preserved"
            cleanup_counts["skipped"] = len(teardown)
            cleanup_records = [{"name": s.get("name") or "cleanup", "type": "request",
                                "status": "skipped", "category": "resource_preserved",
                                "error": cleanup_policy.get("preserve_reason") or
                                "主流程未通过且 on_failure=preserve；保留现场，未执行清理"}
                               for s in teardown]
        else:
            cleanup_state = dict(state)
            cleanup_state["runtime_touched"] = list(state.get("runtime_touched") or [])
            cleanup_state.update({"passed": 0, "failed": 0, "error": 0, "timeout": 0,
                                  "skipped": 0, "blocked": 0, "aborted": False})
            cleanup_records = _exec_nodes(teardown, cleanup_state, endpoints_by_id,
                                          cleanup_sender or sender, sleep_func, ws_sender)
            for key in cleanup_counts:
                cleanup_counts[key] = cleanup_state[key]
            ctx.update(cleanup_state["variables"])
            cleanup_total = sum(cleanup_counts[k] for k in ("passed", "failed", "error", "timeout"))
            cleanup_status = ("timeout" if cleanup_counts["timeout"] else
                              "error" if cleanup_counts["error"] else
                              "failed" if cleanup_counts["failed"] else
                              "blocked" if cleanup_total == 0 or cleanup_counts["blocked"] else "passed")
            if cleanup_status in ("failed", "error", "timeout", "blocked"):
                for key in ("failed", "error", "timeout"):
                    state[key] += cleanup_counts[key]
                # blocked 不计入 total，但单独保留；最终 status=blocked 时
                # 由统一的 +1 形成一个阻断项，不能重复累加每个节点。
                state["blocked"] += cleanup_counts["blocked"]
                # 清理断言失败也必须作为独立 error 阻断，不能只留下 failed。
                if cleanup_status == "failed":
                    state["error"] += 1
                    cleanup_counts["error"] += 1

    total = state["passed"] + state["failed"] + state["error"] + state["timeout"]
    if state["timeout"]:
        status = "timeout"
    elif state["error"]:
        status = "error"
    elif total == 0:
        status = "blocked"
    elif state["blocked"]:
        status = "blocked"
    elif state["failed"]:
        status = "failed"
    elif state["skipped"]:
        status = "blocked"
    else:
        status = "passed"
    return {
        "status": status,
        "total": total, "passed": state["passed"], "failed": state["failed"],
        "error": state["error"], "timeout": state["timeout"], "skipped": state["skipped"],
        "blocked": state["blocked"] + (1 if status == "blocked" and not state["blocked"] else 0),
        "passed_rate": round(state["passed"] / total * 100, 2) if total else 0.0,
        "steps": step_records,
        "setup": {"status": "passed" if setup_records and not any(
            r.get("status") in ("failed", "error", "timeout", "blocked") for r in setup_records)
            else ("not_requested" if not setup_records else "failed"),
                  "counts": setup_counts, "steps": setup_records},
        "cleanup": {"status": cleanup_status, "counts": cleanup_counts,
                    "steps": cleanup_records, "policy": cleanup_policy},
        "main_status": main_status,
        "main_counts": main_counts,
        "resource_plan": case.get("resource_plan") or {},
        "logs": logs_all,
        "variables": ctx,
        "_runtime_touched": state.get("runtime_touched") or [],
    }


def _flatten_logs(records: list) -> list[str]:
    out: list[str] = []
    for r in records or []:
        if isinstance(r, dict):
            out.extend(r.get("logs") or [])
            out.extend(_flatten_logs(r.get("children")))
    return out


# ----------------------------- 多格式导入解析器 -----------------------------

def parse_postman(text: str) -> list[dict]:
    """解析 Postman Collection v2.1 JSON → 端点列表（归一化到 ApiEndpoint 字段）。"""
    data = json.loads(text)
    items = data.get("item") or []
    endpoints: list[dict] = []

    def walk(items: list, folder: str = "") -> None:
        for it in items:
            if "item" in it:  # 文件夹
                walk(it["item"], it.get("name") or folder)
                continue
            req = it.get("request") or {}
            if isinstance(req, str):
                continue
            method = (req.get("method") or "GET").upper()
            url_obj = req.get("url") or {}
            if isinstance(url_obj, str):
                raw_url = url_obj
                path = url_obj
            else:
                raw_url = url_obj.get("raw") or ""
                path = "/" + "/".join(url_obj.get("path") or [])
            base_url = ""
            # 从 raw 提取 origin
            m = re.match(r"^(https?://[^/]+)", raw_url)
            if m:
                base_url = m.group(1)

            headers = {}
            for h in req.get("header") or []:
                if isinstance(h, dict):
                    headers[h.get("key", "")] = h.get("value", "")
            body = None
            raw_body = (req.get("body") or {}).get("raw")
            if raw_body:
                try:
                    body = json.loads(raw_body)
                except Exception:
                    body = {"raw": raw_body}
            params = []
            if isinstance(url_obj, dict):
                for q in url_obj.get("query") or []:
                    if isinstance(q, dict):
                        params.append({"name": q.get("key"), "value": q.get("value", "")})
            endpoints.append({
                "folder": folder, "name": it.get("name") or f"{method} {path}",
                "method": method, "path": path, "base_url": base_url,
                "headers": headers, "params": params, "body": body,
                "description": it.get("request", {}).get("description", "") if isinstance(it.get("request"), dict) else "",
            })

    walk(items)
    if not endpoints:
        raise ValueError("Postman 集合中未解析到接口")
    return endpoints


_CURL_TOKEN_RE = re.compile(r"""
    (?<![\\"'])(?:([^\\\s"']+)|"((?:\\.|[^"\\])*)"|'((?:\\.|[^'\\])*)')
""", re.VERBOSE)


def parse_curl(text: str) -> dict:
    """解析单条 cURL 命令 → 端点字典。"""
    s = text.strip()
    # 去掉行尾续行
    s = s.replace("\\\n", " ").replace("\\\r", " ")
    if not s.lower().startswith("curl"):
        raise ValueError("cURL 命令需以 curl 开头")

    tokens: list[str] = []
    for m in _CURL_TOKEN_RE.finditer(s):
        tok = m.group(1) if m.group(1) is not None else (m.group(2) if m.group(2) is not None else m.group(3))
        tokens.append(tok)

    method = "GET"
    url = ""
    headers: dict = {}
    data: str | None = None
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t == "curl":
            i += 1
            continue
        if t in ("-X", "--request"):
            i += 1
            method = tokens[i].upper() if i < len(tokens) else method
        elif t in ("-H", "--header"):
            i += 1
            hv = tokens[i] if i < len(tokens) else ""
            if ":" in hv:
                k, v = hv.split(":", 1)
                headers[k.strip()] = v.strip()
        elif t in ("-d", "--data", "--data-raw", "--data-binary"):
            i += 1
            data = tokens[i] if i < len(tokens) else data
            if method == "GET":
                method = "POST"
        elif t in ("-u", "--user"):
            i += 1
            headers["Authorization"] = "Basic " + (tokens[i] if i < len(tokens) else "")
        elif t.startswith("-"):
            i += 1
            if i < len(tokens) and not tokens[i].startswith("-"):
                i += 1  # 吞掉选项值
            continue
        else:
            url = t
        i += 1

    base_url = ""
    path = url
    m = re.match(r"^(https?://[^/]+)(/.*)?$", url)
    if m:
        base_url = m.group(1)
        path = m.group(2) or "/"
    body = None
    if data:
        try:
            body = json.loads(data)
        except Exception:
            body = data
    return {
        "name": f"{method} {path}", "method": method, "path": path,
        "base_url": base_url, "headers": headers, "params": [], "body": body,
    }


def parse_har(text: str) -> list[dict]:
    """解析浏览器导出的 HAR 文件 → 端点列表。"""
    data = json.loads(text)
    entries = (data.get("log") or {}).get("entries") or []
    endpoints: list[dict] = []
    seen: set[str] = set()
    for ent in entries:
        req = ent.get("request") or {}
        method = (req.get("method") or "GET").upper()
        url = req.get("url") or ""
        m = re.match(r"^(https?://[^/]+)(/[^?]*)?", url)
        if not m:
            continue
        base_url = m.group(1)
        path = m.group(2) or "/"
        key = f"{method} {path}"
        if key in seen:
            continue
        seen.add(key)
        headers = {}
        for h in req.get("headers") or []:
            name = h.get("name", "")
            if name.lower() not in ("cookie", "content-length", "accept", "referer", "user-agent"):
                headers[name] = h.get("value", "")
        params = []
        for q in req.get("queryString") or []:
            params.append({"name": q.get("name"), "value": q.get("value", "")})
        body = None
        post = req.get("postData") or {}
        if post.get("text"):
            try:
                body = json.loads(post["text"])
            except Exception:
                body = post["text"]
        endpoints.append({
            "name": f"{method} {path}", "method": method, "path": path,
            "base_url": base_url, "headers": headers, "params": params, "body": body,
        })
    if not endpoints:
        raise ValueError("HAR 文件中未解析到接口")
    return endpoints


def parse_import(kind: str, text: str) -> list[dict]:
    """统一入口：kind ∈ postman / curl / har / saz。"""
    kind = (kind or "").lower()
    if kind == "postman":
        return parse_postman(text)
    if kind == "curl":
        return [parse_curl(text)]
    if kind == "har":
        return parse_har(text)
    if kind in ("saz", "fiddler"):
        return parse_saz(text)
    raise ValueError(f"未知导入类型: {kind}（支持 postman/curl/har/saz）")


# ----------------------------- WebSocket 执行器 -----------------------------

_WS_REQ_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "CONNECT", "TRACE"}


def default_ws_sender(endpoint: dict, ctx: dict, env: dict | None = None,
                      connect_timeout: int = 15) -> dict:
    """真实 WebSocket 收发（websockets 同步客户端）。

    endpoint: {base_url(ws(s)://host), path, headers, messages:[{send, expect_timeout,
              timeout_ms, assertions:[{target,comparator,expected,path}]}]}
    返回与 HTTP 响应兼容的结构 + messages 逐帧记录。
    """
    env = env or {}
    base = render_value(endpoint.get("base_url") or env.get("base_url") or "", ctx)
    path = render_value(endpoint.get("path") or "", ctx)
    if base and path:
        url = base.rstrip("/") + "/" + path.lstrip("/")
    else:
        url = (path or base or "").strip()
    # scheme 校验：仅允许 ws/wss（SSRF 基础防护，测试期放行地址）
    if not re.match(r"^wss?://", url, re.IGNORECASE):
        raise ValueError(f"WebSocket URL scheme 必须为 ws:// 或 wss://（当前: {url!r}）")

    from websockets.sync.client import connect  # 延迟导入

    headers = dict(env.get("headers") or {})
    headers.update(endpoint.get("headers") or {})
    headers = render_value(headers, ctx)
    messages = endpoint.get("messages") or []
    recs: list[dict] = []
    last_text = ""
    last_json: Any = None
    t0 = time.time()

    with connect(url, additional_headers=headers, open_timeout=connect_timeout) as ws:
        for cfg in messages:
            send = render_value(cfg.get("send") or "", ctx)
            expect_timeout = bool(cfg.get("expect_timeout"))
            to_ms = int(cfg.get("timeout_ms") or 5000)
            rec: dict = {"send": send, "expect_timeout": expect_timeout, "passed": False}
            if send:
                ws.send(send)
            try:
                frame = ws.recv(timeout=to_ms / 1000)
            except TimeoutError:
                # 超时：期望超时则通过，否则失败
                rec["passed"] = bool(expect_timeout)
                rec["received"] = None
                rec["error"] = None if expect_timeout else "等待响应超时"
                recs.append(rec)
                continue
            # 收到帧
            rec["received"] = frame
            text = frame if isinstance(frame, str) else ""
            last_text = text or last_text
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = None
            if parsed is not None:
                last_json = parsed
            ass = cfg.get("assertions") or cfg.get("expect") or []
            if isinstance(ass, dict):
                ass = [ass]
            resp_ctx = {"status_code": 101, "headers": {}, "text": text,
                        "json": parsed, "response_time": 0}
            results = run_assertions(resp_ctx, ass)
            rec["assertions"] = results
            # 期望超时时收到帧 = 失败；否则要求全部断言通过
            rec["passed"] = (not expect_timeout) and all(a["passed"] for a in results)
            if not rec["passed"] and not expect_timeout:
                rec["error"] = "; ".join(a["message"] for a in results if not a["passed"]) or "帧断言失败"
            recs.append(rec)

    rt_ms = int((time.time() - t0) * 1000)
    return {
        "ok": all(r.get("passed") for r in recs) if recs else True,
        "messages": recs, "text": last_text, "json": last_json,
        "response_time": rt_ms, "status_code": 101, "headers": {},
    }


def _exec_ws_node(node: dict, state: dict, ep_def: dict, ws_sender: Callable) -> dict:
    """执行一个 WebSocket request 节点。"""
    name = node.get("name") or "ws"
    t0 = time.time()
    ctx = state["variables"]
    logs: list[str] = []
    pre = node.get("pre_script") or ep_def.get("pre_script") or ""
    if pre:
        try:
            sr = run_sandbox_script(pre, ctx)
            logs.extend(sr["logs"])
            ctx.update(sr["variables"])
            state.setdefault("runtime_touched", []).extend(sr.get("touched_values") or [])
        except TimeoutError as exc:
            state.setdefault("runtime_touched", []).extend(getattr(exc, "touched_values", []) or [])
            return {"name": name, "type": "request", "protocol": "ws",
                    "status": "timeout", "category": "pre_script_timeout",
                    "error": str(exc), "logs": logs,
                    "duration_ms": int((time.time() - t0) * 1000)}
        except SandboxError as exc:
            state.setdefault("runtime_touched", []).extend(exc.touched_values or [])
            return {"name": name, "type": "request", "protocol": "ws",
                    "status": "failed", "category": "pre_script_error",
                    "error": str(exc), "logs": logs,
                    "duration_ms": int((time.time() - t0) * 1000)}

    url_preview = f"{ep_def.get('base_url','')}{ep_def.get('path','')}"
    step_rec: dict = {"name": name, "type": "request", "protocol": "ws",
                      "request": {"protocol": "ws", "url": url_preview},
                      "status": "running", "logs": logs}
    try:
        res = ws_sender(ep_def, ctx, state.get("env") or {})
        step_rec["messages"] = res.get("messages")
        resp = {"status_code": 101, "headers": {}, "text": res.get("text") or "",
                "json": res.get("json"), "response_time": res.get("response_time", 0)}
        extractors = node.get("extractors") or ep_def.get("extractors") or []
        step_rec["extracted"] = apply_extractors(resp, extractors, ctx)
        assertions = node.get("assertions") or ep_def.get("assertions") or []
        step_rec["assertions"] = run_assertions(resp, assertions)

        failed_ass = [a for a in step_rec["assertions"] if not a["passed"]]
        msg_failed = [m for m in res.get("messages") or [] if not m.get("passed")]
        step_rec["status_code"] = 101
        step_rec["response_time"] = resp["response_time"]
        if failed_ass or msg_failed:
            errs = [a["message"] for a in failed_ass]
            errs += [m.get("error") or "WS 消息断言失败" for m in msg_failed]
            step_rec["status"] = "failed"
            step_rec["error"] = "; ".join(e for e in errs if e)
        else:
            step_rec["status"] = "passed"
    except Exception as e:  # WS 连接/发送错误属于环境/request error，不可被失败预算豁免
        from web.execution import sanitize_error
        exception_names = {cls.__name__ for cls in type(e).__mro__}
        is_timeout = bool(exception_names & {"Timeout", "ConnectTimeout", "ReadTimeout"}) or "timed out" in str(e).lower()
        step_rec["status"] = "timeout" if is_timeout else "error"
        step_rec["category"] = "ws_timeout" if is_timeout else "ws_environment_or_request_error"
        step_rec["error"] = sanitize_error(f"WebSocket {'超时' if is_timeout else '执行异常'}: {e}")
    step_rec["duration_ms"] = int((time.time() - t0) * 1000)
    return step_rec


# ----------------------------- 多格式导出构建器 -----------------------------

def _openapi_path_param(path: str) -> str:
    """{{var}} → {var}（OpenAPI 路径参数风格）。"""
    return re.sub(r"\{\{\s*([\w.]+)\s*\}\}", r"{\1}", path or "/")


def _split_base(base_url: str) -> tuple[str, str, str]:
    """从 base_url 拆 (scheme, host, base_path)。"""
    if not base_url:
        return "", "", ""
    m = re.match(r"^([a-zA-Z][a-zA-Z0-9+.\-]*)://([^/]+)(/.*)?$", base_url)
    if not m:
        return "", base_url, ""
    return m.group(1), m.group(2), (m.group(3) or "").rstrip("/")


def _sample_schema(obj: Any) -> dict:
    """从样例值推断宽松 JSON Schema。"""
    if isinstance(obj, dict):
        return {"type": "object", "properties": {k: _sample_schema(v) for k, v in obj.items()}}
    if isinstance(obj, list):
        return {"type": "array", "items": _sample_schema(obj[0]) if obj else {}}
    if isinstance(obj, bool):
        return {"type": "boolean"}
    if isinstance(obj, int):
        return {"type": "integer"}
    if isinstance(obj, float):
        return {"type": "number"}
    if obj is None:
        return {"type": "string", "nullable": True}
    return {"type": "string"}


def _common_parameters(ep: dict) -> list[dict]:
    params: list[dict] = []
    for p in ep.get("params") or []:
        if isinstance(p, dict) and p.get("name") is not None:
            params.append({"name": str(p["name"]), "in": "query",
                           "schema": {"type": "string"}, "example": p.get("value", "")})
    for k, v in (ep.get("headers") or {}).items():
        params.append({"name": str(k), "in": "header",
                       "schema": {"type": "string"}, "example": v})
    return params


def _http_endpoints(endpoints: list[dict]) -> list[dict]:
    return [e for e in (endpoints or []) if (e.get("protocol") or "http").lower() != "ws"]


def build_openapi3(endpoints: list[dict], title: str = "导入接口", version: str = "1.0.0") -> dict:
    """导出 OpenAPI 3.0.3 文档（dict）。"""
    paths: dict = {}
    servers: list[dict] = []
    seen_base: set[str] = set()
    for ep in _http_endpoints(endpoints):
        method = (ep.get("method") or "GET").lower()
        oa_path = _openapi_path_param(ep.get("path") or "/")
        base = ep.get("base_url") or ""
        if base and base not in seen_base:
            seen_base.add(base)
            servers.append({"url": base})
        op: dict = {"summary": ep.get("name") or "", "description": ep.get("description") or "",
                    "parameters": _common_parameters(ep), "responses": {"200": {"description": "OK"}}}
        body = ep.get("body")
        if body and method not in ("get", "head"):
            op["requestBody"] = {"content": {"application/json": {
                "schema": _sample_schema(body), "example": body}}}
        paths.setdefault(oa_path, {})[method] = op
    return {"openapi": "3.0.3", "info": {"title": title, "version": version},
            "servers": servers or [{"url": "/"}], "paths": paths}


def build_swagger2(endpoints: list[dict], title: str = "导入接口", version: str = "1.0.0") -> dict:
    """导出 Swagger 2.0 文档（dict）。"""
    paths: dict = {}
    scheme, host, basepath = "", "", ""
    for ep in _http_endpoints(endpoints):
        method = (ep.get("method") or "GET").lower()
        sw_path = _openapi_path_param(ep.get("path") or "/")
        if not host and ep.get("base_url"):
            scheme, host, basepath = _split_base(ep["base_url"])
        params = _common_parameters(ep)
        body = ep.get("body")
        op: dict = {"summary": ep.get("name") or "", "parameters": params,
                    "responses": {"200": {"description": "OK"}}}
        if body and method not in ("get", "head"):
            op["consumes"] = ["application/json"]
            params.append({"name": "body", "in": "body", "schema": _sample_schema(body)})
        paths.setdefault(sw_path, {})[method] = op
    spec: dict = {"swagger": "2.0", "info": {"title": title, "version": version}, "paths": paths}
    if host:
        spec["host"] = host
    if basepath:
        spec["basePath"] = basepath
    if scheme in ("http", "https"):
        spec["schemes"] = [scheme]
    return spec


def _postman_item(ep: dict) -> dict:
    base = ep.get("base_url") or ""
    path = ep.get("path") or "/"
    qarr = []
    query = []
    for p in ep.get("params") or []:
        if isinstance(p, dict) and p.get("name") is not None:
            query.append({"key": str(p["name"]), "value": str(p.get("value", ""))})
            qarr.append(f"{p['name']}={p.get('value', '')}")
    raw_url = base.rstrip("/") + path
    if qarr:
        raw_url += ("?" if "?" not in raw_url else "&") + "&".join(qarr)
    url_obj: dict = {"raw": raw_url}
    m = re.match(r"^(https?)://([^/]+)(/.*)?$", base)
    if m:
        url_obj["protocol"] = m.group(1)
        url_obj["host"] = m.group(2).split(".")
        url_obj["path"] = [seg for seg in path.strip("/").split("/") if seg]
        if query:
            url_obj["query"] = query
    headers = [{"key": str(k), "value": str(v)} for k, v in (ep.get("headers") or {}).items()]
    req: dict = {"method": (ep.get("method") or "GET").upper(), "header": headers, "url": url_obj}
    body = ep.get("body")
    if body and (ep.get("method") or "GET").upper() not in ("GET", "HEAD"):
        req["body"] = {"mode": "raw",
                       "raw": body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)}
    return {"name": ep.get("name") or f"{ep.get('method','GET')} {path}", "request": req}


def build_postman_collection(endpoints: list[dict], name: str = "API Collection") -> dict:
    """导出 Postman Collection v2.1（dict，按 folder 分组层级）。"""
    folders: dict[str, list] = {}
    flat: list[dict] = []
    for ep in _http_endpoints(endpoints):
        item = _postman_item(ep)
        fld = ep.get("folder") or ""
        if fld:
            folders.setdefault(fld, []).append(item)
        else:
            flat.append(item)
    item_arr = [{"name": fname, "item": items} for fname, items in folders.items()]
    item_arr.extend(flat)
    return {"info": {"name": name,
                     "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
            "item": item_arr}


def export_endpoints(endpoints: list[dict], fmt: str, title: str = "导入接口") -> tuple[str, Any, str]:
    """统一导出入口。返回 (serializer, spec_obj, media_type)。

    serializer ∈ json / yaml。
    fmt ∈ openapi3_json / openapi3_yaml / swagger2 / postman21。
    """
    fmt = (fmt or "").lower()
    if fmt in ("openapi3_json", "openapi3", "openapi", "oas3"):
        return "json", build_openapi3(endpoints, title=title), "application/json"
    if fmt in ("openapi3_yaml", "openapi_yaml", "oas3_yaml"):
        return "yaml", build_openapi3(endpoints, title=title), "application/yaml"
    if fmt in ("swagger2", "swagger", "openapi2"):
        return "json", build_swagger2(endpoints, title=title), "application/json"
    if fmt in ("postman21", "postman", "postman2.1"):
        return "json", build_postman_collection(endpoints, name=title), "application/json"
    raise ValueError(f"未知导出格式: {fmt}（支持 openapi3_json/openapi3_yaml/swagger2/postman21）")


# ----------------------------- Fiddler SAZ 导入解析器 -----------------------------

def _decode_http_bytes(b: bytes) -> str:
    """依次尝试常见编码解码原始 HTTP 字节。"""
    for enc in ("utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "utf-8", "latin-1"):
        try:
            return b.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return b.decode("latin-1", errors="replace")


def _safe_zip_member(name: str) -> bool:
    """zip-slip 防护：拒绝绝对路径 / 盘符 / .. 穿越。仅做名称白名单，不落盘。"""
    norm = name.replace("\\", "/")
    if norm.startswith("/") or norm[1:2] == ":":
        return False
    if any(seg == ".." for seg in norm.split("/")):
        return False
    return True


def _parse_fiddler_raw_request(b: bytes) -> dict | None:
    """从 Fiddler 原始会话字节解析一个 HTTP 请求端点。"""
    text = _decode_http_bytes(b).replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    i = 0
    while i < len(lines) and lines[i].strip() == "":
        i += 1
    if i >= len(lines):
        return None
    parts = lines[i].strip().split()
    if len(parts) < 3:
        return None
    method = parts[0].upper()
    if method not in _WS_REQ_METHODS:
        return None  # 多半是响应块（HTTP/1.1 200），跳过
    target = parts[1]
    i += 1
    headers: dict[str, str] = {}
    while i < len(lines) and lines[i].strip() != "":
        kv = lines[i].split(":", 1)
        if len(kv) == 2:
            headers[kv[0].strip()] = kv[1].strip()
        i += 1
    i += 1  # 跳过空行
    body_lines: list[str] = []
    while i < len(lines):
        if re.match(r"^HTTP/\d", lines[i]):  # 响应块开始
            break
        body_lines.append(lines[i])
        i += 1
    body = "\n".join(body_lines).strip()

    if "?" in target:
        path, qs = target.split("?", 1)
    else:
        path, qs = target, ""
    params: list[dict] = []
    from urllib.parse import unquote
    for pair in qs.split("&"):
        if not pair:
            continue
        k, v = (pair.split("=", 1) + [""])[:2] if "=" in pair else (pair, "")
        params.append({"name": unquote(k), "value": unquote(v)})
    host = headers.get("Host") or headers.get("host") or ""
    base_url = f"http://{host}" if host else ""
    parsed_body: Any = None
    if body:
        try:
            parsed_body = json.loads(body)
        except Exception:
            parsed_body = body
    return {
        "name": f"{method} {path}", "method": method, "path": path or "/",
        "base_url": base_url, "headers": headers, "params": params,
        "body": parsed_body, "protocol": "http",
    }


def parse_saz(data: str | bytes) -> list[dict]:
    """解析 Fiddler SAZ（zip）→ 端点列表。

    data 为 base64 字符串或原始 bytes。仅读取内存流、路径白名单校验，防 zip-slip。
    """
    if isinstance(data, str):
        joined = "".join(data.split())
        try:
            raw = base64.b64decode(joined, validate=True)
        except Exception:
            raw = data.encode("utf-8", errors="ignore")
    else:
        raw = data
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except Exception as e:
        raise ValueError(f"SAZ 不是有效的 zip 包: {e}") from e

    endpoints: list[dict] = []
    seen: set[str] = set()
    with zf:
        for name in zf.namelist():
            if name.endswith("/") or not _safe_zip_member(name):
                continue
            norm = "/" + name.replace("\\", "/")
            if "/raw/" not in norm:
                continue
            try:
                raw_bytes = zf.read(name)
            except Exception:
                continue
            ep = _parse_fiddler_raw_request(raw_bytes)
            if not ep:
                continue
            key = f"{ep['method']} {ep['path']}"
            if key in seen:
                continue
            seen.add(key)
            ep["folder"] = "SAZ"
            endpoints.append(ep)
    if not endpoints:
        raise ValueError("SAZ 中未解析到接口")
    return endpoints
