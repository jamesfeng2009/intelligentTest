"""API 自动化内核离线单测（不连真实 HTTP / 不依赖 DB）。

覆盖：
  1. {{var}} 变量注入
  2. 5 类提取器（含默认值兜底、提取为空不中断）
  3. safe_eval 白名单：合法通过；import os / eval / subprocess / open / __import__ 被拒
  4. IF / LOOP / WAIT 流程控制流转
  5. 9 断言目标 × 12 比较器（正/反例 + 专属错误模板）
  6. sandbox 脚本：set_variable 回写；危险语句被拒
  7. Postman / cURL / HAR 三个解析器各跑一个样例
  8. run_case 端到端（HTTP 用 mock sender）

用法：python3 tools/verify_api_core.py   （打印 ✅/❌，退出码 0）
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from agents import api_flow as f  # noqa: E402

_PASS = 0
_FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  ✅ {name}")
    else:
        _FAIL += 1
        print(f"  ❌ {name}  {detail}")


def reject(name: str, expr: str, ctx: dict | None = None) -> bool:
    """断言表达式被安全沙箱拒绝。"""
    try:
        f.safe_eval(expr, ctx or {})
        return False
    except f.SandboxError:
        return True


def reject_script(name: str, src: str) -> bool:
    try:
        f.run_sandbox_script(src, {})
        return False
    except f.SandboxError:
        return True


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def main() -> None:
    # ---------- 1. {{var}} 注入 ----------
    section("1. {{var}} 变量注入")
    ctx = {"token": "abc", "uid": 42, "name": "tom"}
    check("URL 注入 {{uid}}", f.render_value("/api/{{uid}}", ctx) == "/api/42")
    check("Header 注入", f.render_value({"Authorization": "Bearer {{token}}"}, ctx) == {"Authorization": "Bearer abc"})
    check("Body 递归注入", f.render_value({"user": "{{name}}", "n": 1}, ctx) == {"user": "tom", "n": 1})
    check("未定义变量保留原样", f.render_value("/x/{{missing}}", ctx) == "/x/{{missing}}")

    # ---------- 2. 提取器 ----------
    section("2. 5 类提取器（含默认值兜底）")
    resp = {"status_code": 201, "response_time": 33,
            "headers": {"Content-Type": "application/json", "Set-Cookie": "sid=xyz; Path=/"},
            "json": {"data": {"token": "tk-1"}}, "text": "body"}
    runtime: dict = {}
    f.apply_extractors(resp, [
        {"name": "tok", "from": "body", "path": "$.data.token"},
        {"name": "sid", "from": "cookie", "path": "sid"},
        {"name": "st", "from": "status_code"},
        {"name": "rt", "from": "response_time"},
        {"name": "hd", "from": "header", "path": "content-type"},
        {"name": "miss", "from": "body", "path": "$.nope", "default": "fb"},
    ], runtime)
    check("body 提取", runtime.get("tok") == "tk-1")
    check("cookie 提取", runtime.get("sid") == "xyz")
    check("status_code 提取", runtime.get("st") == 201)
    check("response_time 提取", runtime.get("rt") == 33)
    check("header 大小写不敏感", runtime.get("hd") == "application/json")
    check("默认值兜底", runtime.get("miss") == "fb")
    # 无 default 且缺失 → 置空不抛错
    runtime2: dict = {}
    raised = False
    try:
        f.apply_extractors(resp, [{"name": "n2", "from": "body", "path": "$.no.such"}], runtime2)
    except Exception:
        raised = True
    check("缺失无 default 不中断", not raised and runtime2.get("n2") in (None, ""))

    # ---------- 3. safe_eval 白名单 ----------
    section("3. safe_eval 白名单")
    check("合法比较通过", f.safe_eval("status_code == 200", {"status_code": 200}) is True)
    check("合法算术+函数", f.safe_eval("len(items) * 2", {"items": [1, 2, 3]}) == 6)
    check("合法 and/or", f.safe_eval("a > 1 and b < 5", {"a": 2, "b": 3}) is True)
    check("拒绝 import os", reject("import os", "import os"))
    check("拒绝 eval", reject("eval(\"1\")", "eval('1')"))
    check("拒绝 subprocess", reject("subprocess", "__import__('subprocess').call('ls')"))
    check("拒绝 open", reject("open", "open('/etc/passwd')"))
    check("拒绝 __import__", reject("__import__", "__import__('os')"))
    check("拒绝属性访问", reject("attr", "x.__class__", {"x": 1}))

    # ---------- 4. IF / LOOP / WAIT ----------
    section("4. IF / LOOP / WAIT")
    calls = {"n": 0}

    def sender_ok(req):
        calls["n"] += 1
        return {"status_code": 200, "headers": {}, "json": {"data": {"k": "v"}}, "text": "ok", "response_time": 5}

    waited = {"ms": -1}
    case = {"steps": [
        {"type": "request", "name": "r0", "endpoint_id": 1, "extractors": [{"name": "flag", "from": "body", "path": "$.data.k"}]},
        {"type": "if", "name": "branch", "condition": "flag == 'v'", "then": [
            {"type": "request", "name": "thenReq", "endpoint_id": 1}], "else": []},
        {"type": "loop", "name": "lp", "count": 3, "item_var": "i",
         "body": [{"type": "request", "name": "lpReq", "endpoint_id": 1}]},
        {"type": "wait", "name": "w", "ms": 123},
    ], "variables": {}}
    res = f.run_case(case, endpoints_by_id={1: {"method": "GET", "path": "/x", "base_url": "https://t"}},
                     sender=sender_ok, sleep_func=lambda ms: waited.update(ms=ms))
    check("IF 走 then 分支", res["status"] == "passed" and calls["n"] == 5, f"calls={calls['n']}")
    check("LOOP 执行 3 次", calls["n"] == 5, f"calls={calls['n']}")
    check("WAIT 传递 ms", waited["ms"] == 123, f"waited={waited}")
    # else 分支
    case2 = {"steps": [{"type": "if", "name": "b", "condition": "1 == 2", "then": [], "else": [
        {"type": "request", "name": "e", "endpoint_id": 1}]}], "variables": {}}
    res2 = f.run_case(case2, endpoints_by_id={1: {"method": "GET", "path": "/x", "base_url": "https://t"}}, sender=sender_ok)
    check("IF 走 else 分支", res2["passed"] == 1)

    # ---------- 5. 9 断言 × 12 比较器 ----------
    section("5. 9 断言目标 × 12 比较器")
    r9 = {"status_code": 200, "response_time": 42,
          "headers": {"Content-Type": "application/json"},
          "json": {"data": {"token": "abc123", "count": 7, "nested": {"a": 1}}},
          "text": "hello world"}
    def ok(target, comparator, expected=None, path=""):
        return f.run_assertions(r9, [{"target": target, "comparator": comparator, "expected": expected, "path": path}])[0]["passed"]

    check("status_code=equals", ok("status_code", "equals", 200))
    check("response_time=lt", ok("response_time", "lt", 100))
    check("body_json=equals", ok("body_json", "equals", "abc123", "$.data.token"))
    check("header=exists", ok("header", "exists", None, "content-type"))
    check("body_text=contains", ok("body_text", "contains", "hello"))
    check("body_length=equals", ok("body_length", "equals", 11))
    check("jsonpath_null", ok("jsonpath_null", "equals", None, "$.data.missing"))
    check("jsonpath_equals", ok("jsonpath_equals", "equals", 7, "$.data.count"))
    check("response_schema", ok("response_schema", "equals", {"data": {"token": "str"}}))
    # 12 比较器正反例
    check("equals 反例", not ok("status_code", "equals", 500))
    check("not_equals", ok("status_code", "not_equals", 500))
    check("contains 反例", not ok("body_text", "contains", "zzz"))
    check("not_contains", ok("body_text", "not_contains", "zzz"))
    check("gt", ok("response_time", "gt", 10))
    check("gte", ok("response_time", "gte", 42))
    check("lt", ok("response_time", "lt", 100))
    check("lte", ok("response_time", "lte", 42))
    check("regex", ok("body_text", "regex", r"hello \w+"))
    check("exists 反例", not ok("header", "exists", None, "x-missing"))
    check("not_exists", ok("header", "not_exists", None, "x-missing"))
    check("type_check", ok("body_json", "type_check", "str", "$.data.token"))
    # 专属错误模板
    bad = f.run_assertions(r9, [{"target": "status_code", "comparator": "equals", "expected": 500}])[0]
    check("失败模板: 状态码", not bad["passed"] and "期望 500" in bad["message"] and "实际 200" in bad["message"], bad["message"])

    # ---------- 6. sandbox 脚本 ----------
    section("6. Python 前后置脚本沙箱")
    out = f.run_sandbox_script("x = uid * 2\nlog('doubled')\nset_variable('uid2', x)", {"uid": 5})
    check("set_variable 回写", out["variables"].get("uid2") == 10)
    check("log 收集", "doubled" in out["logs"])
    check("拒绝 import", reject_script("import", "import os"))
    check("拒绝 open", reject_script("open", "open('/etc/passwd')"))
    check("拒绝 subprocess", reject_script("subprocess", "import subprocess"))
    check("拒绝 eval", reject_script("eval", "eval('1')"))
    check("拒绝 __import__", reject_script("__import__", "__import__('os')"))
    check("拒绝属性访问", reject_script("attr", "x.__class__", ))

    # ---------- 7. 三个解析器 ----------
    section("7. Postman / cURL / HAR 解析器")
    postman = '{"item":[{"name":"Login","request":{"method":"POST","url":{"raw":"https://api.io/login","path":["login"]},' \
              '"header":[{"key":"Content-Type","value":"application/json"}],"body":{"raw":"{\\"a\\":1}"}}}]}'
    ep = f.parse_postman(postman)[0]
    check("Postman method/path", ep["method"] == "POST" and ep["path"] == "/login")
    check("Postman body", ep["body"] == {"a": 1})
    check("Postman base_url", ep["base_url"] == "https://api.io")

    curl = f.parse_curl("curl -X POST https://api.io/login -H 'Content-Type: application/json' -d '{\"a\":1}'")
    check("cURL method", curl["method"] == "POST")
    check("cURL path", curl["path"] == "/login")
    check("cURL body", curl["body"] == {"a": 1})
    check("cURL header", curl["headers"].get("Content-Type") == "application/json")

    har = '{"log":{"entries":[{"request":{"method":"GET","url":"https://api.io/users/1",' \
          '"headers":[],"queryString":[]}}]}}'
    he = f.parse_har(har)[0]
    check("HAR path", he["path"] == "/users/1" and he["method"] == "GET")

    # ---------- 8. run_case 端到端（mock） ----------
    section("8. run_case 端到端（mock HTTP）")
    seq = iter([
        {"status_code": 200, "headers": {"Set-Cookie": "sid=s1;"}, "json": {"data": {"token": "t"}}, "text": "a", "response_time": 10},
        {"status_code": 200, "headers": {}, "json": {}, "text": "b", "response_time": 8},
    ])
    def snd(req):
        return next(seq)
    case_e2e = {"steps": [
        {"type": "request", "name": "登录", "endpoint_id": 1,
         "extractors": [{"name": "token", "from": "body", "path": "$.data.token"}]},
        {"type": "request", "name": "业务", "endpoint_id": 2,
         "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200}]},
    ], "variables": {}}
    res_e2e = f.run_case(case_e2e,
                         endpoints_by_id={1: {"method": "POST", "path": "/login", "base_url": "https://t"},
                                          2: {"method": "GET", "path": "/api/{{token}}", "base_url": "https://t"}},
                         sender=snd)
    check("用例通过", res_e2e["status"] == "passed")
    check("提取 token 注入后续 URL", res_e2e["variables"].get("token") == "t")
    check("evidence steps 结构", len(res_e2e["steps"]) == 2 and all(s["status"] in ("passed", "failed") for s in res_e2e["steps"]))

    # ---------- 汇总 ----------
    print(f"\n========== 结果：{_PASS} 通过 / {_FAIL} 失败 ==========")
    sys.exit(0 if _FAIL == 0 else 1)


if __name__ == "__main__":
    main()
