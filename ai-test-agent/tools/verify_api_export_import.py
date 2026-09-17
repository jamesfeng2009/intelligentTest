"""P1-2 接口导出/SAZ 导入 + P1-3 WebSocket 执行器 离线+真实回声 验证。

覆盖：
  1. 内存构造最小 SAZ（一个 GET / 一个 POST 的 raw htm），parse_saz 解析 method/path/query/body
  2. SAZ zip-slip 防护：含 ../ 与绝对路径的条目被跳过，不抛错
  3. 四种导出结构合法性：OpenAPI3 JSON/YAML、Swagger2、Postman v2.1（json.load + 基本字段断言）
  4. 导出按 folder 分组、WS 端点被排除
  5. WebSocket 真实回声服务（后台线程）：变量注入回显、JSONPath 断言、超时断言、scheme 校验
  6. run_case 端到端走 WS 分派

用法：python3 tools/verify_api_export_import.py   （打印 ✅/❌，退出码 0）
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
import threading
import time
import zipfile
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


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def _build_saz(*entries: tuple[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in entries:
            z.writestr(name, data)
    return buf.getvalue()


def main() -> None:
    # ---------- 1. SAZ 解析 ----------
    section("1. parse_saz 解析最小 SAZ")
    get_raw = (b"GET /users?page=2&size=10 HTTP/1.1\r\n"
               b"Host: api.example.com\r\nAccept: application/json\r\n\r\n")
    post_raw = (b"POST /users HTTP/1.1\r\nHost: api.example.com\r\n"
                b"Content-Type: application/json\r\n\r\n{\"name\":\"tom\",\"age\":3}")
    saz_bytes = _build_saz(
        ("raw/raw001_saz.htm", get_raw),
        ("raw/raw002_saz.htm", post_raw),
        ("debug/notes.txt", b"ignore me"),
    )
    eps = f.parse_saz(saz_bytes)
    check("解析到 2 个接口", len(eps) == 2, f"got {len(eps)}")
    get_ep = next(e for e in eps if e["method"] == "GET")
    post_ep = next(e for e in eps if e["method"] == "POST")
    check("GET method/path", get_ep["method"] == "GET" and get_ep["path"] == "/users")
    check("GET query 解析", {p["name"]: p["value"] for p in get_ep["params"]} == {"page": "2", "size": "10"})
    check("POST body JSON", post_ep["body"] == {"name": "tom", "age": 3}, str(post_ep["body"]))
    check("base_url 由 Host 推导", get_ep["base_url"] == "http://api.example.com", get_ep["base_url"])
    # base64 形式
    eps_b64 = f.parse_saz(base64.b64encode(saz_bytes).decode())
    check("base64 输入同样解析", len(eps_b64) == 2)
    # parse_import 统一入口
    check("parse_import kind=saz", len(f.parse_import("saz", base64.b64encode(saz_bytes).decode())) == 2)

    # ---------- 2. zip-slip 防护 ----------
    section("2. SAZ zip-slip 防护")
    evil = _build_saz(
        ("raw/raw001_saz.htm", get_raw),
        ("raw/../evil_saz.htm", post_raw),      # .. 穿越 → 跳过
        ("/abs/raw/x.htm", get_raw),            # 绝对路径 → 跳过
    )
    raised = False
    try:
        evil_eps = f.parse_saz(evil)
    except Exception as e:  # noqa: BLE001
        raised = True
        evil_eps = []
    check("含恶意条目不抛错", not raised)
    check("恶意条目被跳过，仅 1 个合法接口", len(evil_eps) == 1, f"got {len(evil_eps)}")

    # ---------- 3. 导出结构合法性 ----------
    section("3. 四种导出结构合法性")
    src = [
        {"name": "List", "method": "GET", "path": "/users", "base_url": "https://api.io",
         "folder": "User", "headers": {"X-Token": "abc"}, "params": [{"name": "page", "value": "1"}], "body": {}},
        {"name": "Create", "method": "POST", "path": "/users", "base_url": "https://api.io",
         "folder": "User", "body": {"name": "x"}},
        {"name": "EchoWS", "method": "GET", "path": "/ws", "base_url": "wss://api.io", "protocol": "ws"},
    ]
    o3 = f.build_openapi3(src)
    check("OpenAPI3 openapi 版本", o3["openapi"].startswith("3."))
    check("OpenAPI3 paths 含 /users", "/users" in o3["paths"])
    check("OpenAPI3 POST 有 requestBody", "requestBody" in o3["paths"]["/users"]["post"])
    check("OpenAPI3 query 参数", o3["paths"]["/users"]["get"]["parameters"][0]["in"] == "query")
    check("WS 端点被排除出 paths", "ws" not in str(o3["paths"]).lower() or "/ws" not in o3["paths"])

    sw = f.build_swagger2(src)
    check("Swagger swagger=2.0", sw["swagger"] == "2.0")
    check("Swagger host", sw["host"] == "api.io")
    check("Swagger POST body 参数", sw["paths"]["/users"]["post"]["parameters"][0]["in"] == "body")

    pm = f.build_postman_collection(src)
    check("Postman schema", "v2.1.0/collection" in pm["info"]["schema"])
    check("Postman folder 分组", any(i.get("name") == "User" and i.get("item") for i in pm["item"]))
    postman_get = next(i for i in pm["item"] if i.get("name") == "User")["item"][0]["request"]
    check("Postman method", postman_get["method"] == "GET")
    check("Postman url.raw", postman_get["url"]["raw"].startswith("https://api.io/users"), postman_get["url"]["raw"])

    # dispatch + yaml 可序列化
    ser, spec, mt = f.export_endpoints(src, "openapi3_yaml")
    import yaml
    ytext = yaml.safe_dump(spec, allow_unicode=True)
    check("YAML 可 dump 且回读", yaml.safe_load(ytext)["openapi"].startswith("3."))
    ser, spec, mt = f.export_endpoints(src, "openapi3_json")
    check("openapi3_json 可 json.load", json.loads(json.dumps(spec))["openapi"].startswith("3."))
    for fmt in ("openapi3_json", "openapi3_yaml", "swagger2", "postman21"):
        try:
            f.export_endpoints(src, fmt)
            ok = True
        except Exception as e:  # noqa: BLE001
            ok = False
            print("   fmt err:", fmt, e)
        check(f"export_endpoints({fmt}) 可用", ok)
    try:
        f.export_endpoints(src, "nope")
        check("未知格式报错", False)
    except ValueError:
        check("未知格式报错", True)

    # ---------- 4. WebSocket 真实回声 ----------
    section("4. WebSocket 真实回声服务")
    from websockets.asyncio.server import serve as ws_serve

    state = {"port": None, "ready": threading.Event()}

    async def _echo(ws):
        async for msg in ws:
            await ws.send(msg)  # 原样回显

    def _serve():
        loop = asyncio.new_event_loop()

        async def start():
            srv = await ws_serve(_echo, "127.0.0.1", 0)
            state["port"] = srv.sockets[0].getsockname()[1]
            state["ready"].set()
            await srv.wait_closed()

        loop.run_until_complete(start())

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    assert state["ready"].wait(3), "echo server 启动超时"
    port = state["port"]

    ws_ep = {
        "protocol": "ws",
        "base_url": f"ws://127.0.0.1:{port}",
        "path": "",
        "messages": [
            # 变量注入 + 文本包含
            {"send": "hello {{name}}",
             "assertions": [{"target": "body_text", "comparator": "contains", "expected": "hello tom"}]},
            # JSON 回包 + JSONPath 断言
            {"send": '{"echo":"hi"}',
             "assertions": [{"target": "body_json", "comparator": "equals", "expected": "hi", "path": "$.echo"}]},
            # 期望超时：不发任何东西，等待即静默
            {"send": "", "expect_timeout": True, "timeout_ms": 700},
        ],
    }
    res = f.default_ws_sender(ws_ep, {"name": "tom"})
    check("WS 三消息全部通过", res["ok"], json.dumps(res["messages"], ensure_ascii=False))
    check("WS 文本回显", any(m.get("received") == "hello tom" for m in res["messages"]))
    check("WS JSONPath 命中", res["messages"][1]["assertions"][0]["passed"])
    check("WS 超时断言通过", res["messages"][2]["passed"] and res["messages"][2]["received"] is None)

    # run_case 端到端 WS 分派
    case = {"steps": [{"type": "request", "name": "echo", "endpoint_id": 9}], "variables": {}}
    run = f.run_case(case, endpoints_by_id={9: ws_ep},
                     variable_pool={"name": "tom"})
    check("run_case WS 用例通过", run["status"] == "passed", json.dumps(run["steps"], ensure_ascii=False)[:400])

    # 失败用例：期望包含不存在的内容
    bad_ep = {"protocol": "ws", "base_url": f"ws://127.0.0.1:{port}", "path": "",
              "messages": [{"send": "abc", "assertions": [{"target": "body_text", "comparator": "contains", "expected": "zzz"}]}]}
    bad_res = f.default_ws_sender(bad_ep, {})
    check("WS 断言失败被识别", not bad_res["ok"])

    # scheme 校验
    try:
        f.default_ws_sender({"protocol": "ws", "base_url": "http://127.0.0.1", "path": "/"}, {})
        check("拒绝 http scheme", False)
    except ValueError:
        check("拒绝 http scheme", True)

    # ---------- 汇总 ----------
    print(f"\n========== 结果：{_PASS} 通过 / {_FAIL} 失败 ==========")
    sys.exit(0 if _FAIL == 0 else 1)


if __name__ == "__main__":
    main()
