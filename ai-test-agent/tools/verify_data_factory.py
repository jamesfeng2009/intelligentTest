"""P0-2 数据工厂离线验收脚本。

覆盖：
1) 纯函数已知向量：身份证 GB11643 校验位正反例、银行卡 Luhn 正反例、
   md5/sha1 已知值、时间格式、base64/url/hex 编解码；
2) API：列表/分类/试算/收藏/历史/自定义函数 CRUD；
3) 历史上限 500/用户，超出删最旧；
4) ${} 解析在 API 链路（render_value）与 UI 链路（apply_vars）各一例；
5) 自定义函数 AST 白名单拦截危险脚本（import / 属性访问 / 内建）。

退出码 0 = 全绿。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# 在导入 web.db 之前把 DATABASE_URL 指向临时 SQLite（engine 在 import 期创建）
_TMP_DIR = tempfile.mkdtemp(prefix="data_factory_verify_")
_TMP_DB = Path(_TMP_DIR) / "verify.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB}"

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from web.db import SessionLocal, init_db  # noqa: E402
from web import data_factory as df  # noqa: E402
from web.routers import data_factory as df_router  # noqa: E402
from web.routers import auth as auth_mod  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    results.append((label, bool(cond), detail))


def main() -> int:
    init_db()

    # ---------- 1) 纯函数已知向量 ----------
    check("md5('abc') 已知向量", df.md5_hex("abc") == "900150983cd24fb0d6963f7d28e17f72", df.md5_hex("abc"))
    check("sha1('abc') 已知向量", df.sha1_hex("abc") == "a9993e364706816aba3e25717850c26c9cd0d89d")
    check("身份证正例(GB11643)", df.is_valid_id_card("110101199001011237"))
    check("身份证反例(校验位错)", not df.is_valid_id_card("110101199001011238"))
    check("银行卡 Luhn 正例", df.is_valid_bank_card("6222021234567894"))
    check("银行卡 Luhn 反例", not df.is_valid_bank_card("6222021234567895"))
    check("生成身份证全部合法", all(df.is_valid_id_card(df.random_id_card()) for _ in range(30)))
    check("生成银行卡全部合法", all(df.is_valid_bank_card(df.random_bank_card()) for _ in range(30)))
    phone = df.random_phone()
    check("手机号格式 1[3-9]xxxx", len(phone) == 11 and phone[0] == "1" and phone[1] in "3456789", phone)
    check("base64 往返", df.base64_decode(df.base64_encode("你好")) == "你好")
    check("url 编解码往返", df.url_decode(df.url_encode("a b&c")) == "a b&c")
    check("hex 往返", df.hex_decode(df.hex_encode("hi")) == "hi")
    check("时间格式 YYYY-MM-DD HH:MM:SS", len(df.now()) == 19 and df.now()[4] == "-")
    import re as _re
    check("cron 5字段解析", _re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", df.cron_next("*/5 * * * *")) is not None)
    check("JSONPath 提取", df.json_path_extract('{"a":{"b":7}}', "$.a.b") == "7")
    check("pad_left 补零", df.pad_left(7, 4, "0") == "0007")
    check("hmac_sha256 确定性", df.hmac_sha256("k", "m") == df.hmac_sha256("k", "m"))

    # ---------- 组装最小 app（覆盖 DB 会话与鉴权） ----------
    def override_session():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    def override_user():
        return {"username": "verify", "role": "admin"}

    app = FastAPI()
    app.dependency_overrides[df_router.get_session] = override_session
    app.dependency_overrides[auth_mod.get_current_user] = override_user
    app.include_router(df_router.router, prefix="/api")
    client = TestClient(app)

    # ---------- 2) API：列表 + seed ----------
    r = client.get("/api/data-factory/funcs")
    check("列表 200", r.status_code == 200, str(r.status_code))
    funcs = r.json()
    check("seed 内置函数 >=40", len(funcs) >= 40, f"got {len(funcs)}")
    check("seed 含 md5", any(f["name"] == "md5" for f in funcs))

    r = client.get("/api/data-factory/categories")
    check("分类列表", len(r.json()) >= 5, str(r.json()))

    r = client.get("/api/data-factory/funcs", params={"category": "加密摘要"})
    check("按分类过滤", all(f["category"] == "加密摘要" for f in r.json()) and len(r.json()) >= 4)

    r = client.get("/api/data-factory/funcs", params={"q": "手机号"})
    check("关键字过滤命中", any("phone" in f["name"] for f in r.json()), str(r.json()))

    # ---------- 试算 ----------
    r = client.post("/api/data-factory/run", json={"func_name": "md5", "args": ["abc"]})
    check("试算 md5 200", r.status_code == 200, str(r.status_code))
    check("试算 md5 已知值", r.json()["result"] == "900150983cd24fb0d6963f7d28e17f72", r.json().get("result"))

    r = client.post("/api/data-factory/run", json={"func_name": "random_int", "args": [1, 10]})
    check("试算 random_int 范围内", 1 <= int(r.json()["result"]) <= 10)

    r = client.post("/api/data-factory/run", json={"func_name": "no_such", "args": []})
    check("试算不存在函数 404", r.status_code == 404, str(r.status_code))

    # ---------- 收藏 ----------
    md5_id = next(f["id"] for f in funcs if f["name"] == "md5")
    r = client.post(f"/api/data-factory/favorite/{md5_id}")
    check("收藏切换", r.status_code == 200 and r.json()["favorite"] is True)
    r = client.get("/api/data-factory/funcs", params={"favorite": "true"})
    check("仅收藏过滤", any(f["id"] == md5_id for f in r.json()))
    client.post(f"/api/data-factory/favorite/{md5_id}")  # 还原

    # ---------- 3) 历史上限清理 ----------
    from web.models import DataFactoryHistory  # noqa: E402
    db = SessionLocal()
    try:
        db.query(DataFactoryHistory).filter(DataFactoryHistory.user_id == "verify").delete()
        db.commit()
        # 直接塞 500 条旧历史
        for i in range(500):
            db.add(DataFactoryHistory(user_id="verify", func_name="md5", args=["x"], result=str(i)))
        db.commit()
    finally:
        db.close()

    r = client.post("/api/data-factory/run", json={"func_name": "md5", "args": ["new"]})
    check("追加一条历史后 200", r.status_code == 200)
    run_result = r.json()["result"]
    db = SessionLocal()
    try:
        cnt = db.query(DataFactoryHistory).filter(DataFactoryHistory.user_id == "verify").count()
        check("历史截断到 500", cnt == 500, f"got {cnt}")
        # 最旧的一批被删：应看不到 0 号结果，能看到本次 run 的结果
        all_res = {h[0] for h in db.query(DataFactoryHistory.result).filter(
            DataFactoryHistory.user_id == "verify").all()}
        check("最旧记录被删", "0" not in all_res and run_result in all_res,
              f"0_gone={'0' not in all_res} run_in={run_result in all_res}")
    finally:
        db.close()

    r = client.get("/api/data-factory/history?limit=10")
    check("历史列表 200", r.status_code == 200 and len(r.json()) <= 10)

    # ---------- 4) ${} 解析两条链路 ----------
    from agents.api_flow import render_value  # noqa: E402
    from web.uiengine import apply_vars  # noqa: E402

    out_api = render_value("token=${md5('abc')}", {})
    check("API 链路 ${md5()} 解析", out_api == "token=900150983cd24fb0d6963f7d28e17f72", out_api)
    out_api2 = render_value("p=${x}", {"x": "hello"})
    check("API 链路 ${var} 变量优先", out_api2 == "p=hello")

    out_ui = apply_vars({"headers": {"X-Sign": "${hmac_sha256('k','m')}"}}, {})
    check("UI 链路 ${hmac()} 解析", out_ui["headers"]["X-Sign"] == df.hmac_sha256("k", "m"))

    # 解析失败结构化报错（不静默吞）
    try:
        render_value("${definitely_missing_func(1)}", {})
        check("API 链路未知函数抛错", False)
    except df.DataFactoryError as e:
        check("API 链路未知函数抛错", "definitely_missing_func" in str(e), str(e))

    # ---------- 5) 自定义函数 + AST 白名单 ----------
    r = client.post("/api/data-factory/custom", json={
        "name": "custom_greet", "params": ["name", "n"], "expr": "name + '_hi_' + str(n)",
        "description": "测试",
    })
    check("登记自定义函数 201", r.status_code == 201, str(r.status_code) + " " + r.text)
    r = client.post("/api/data-factory/run", json={"func_name": "custom_greet", "args": ["Tom", 3]})
    check("自定义函数试算", r.status_code == 200 and r.json()["result"] == "Tom_hi_3", r.text)

    # 危险表达式被拒（import / 属性访问 / 危险内建）
    for bad_expr in ["__import__('os').system('ls')", "open('/etc/passwd').read()", "x.__class__"]:
        r = client.post("/api/data-factory/custom", json={
            "name": "bad_" + str(abs(hash(bad_expr)))[:6], "params": ["x"], "expr": bad_expr,
        })
        check(f"自定义拦截危险表达式 [{bad_expr[:25]}…]", r.status_code == 422, f"{r.status_code}: {r.text[:80]}")

    # 与内置重名拒绝
    r = client.post("/api/data-factory/custom", json={"name": "md5", "params": [], "expr": "1"})
    check("自定义与内置重名 409", r.status_code == 409, str(r.status_code))

    # ---------- 汇总 ----------
    print("=" * 64)
    all_ok = True
    for label, ok, detail in results:
        mark = "✅" if ok else "❌"
        extra = f"  ({detail})" if detail and not ok else ""
        print(f"{mark} {label}{extra}")
        if not ok:
            all_ok = False
    print("=" * 64)
    print(f"临时库: {_TMP_DB}")
    print(f"通过 {sum(1 for _, ok, _ in results if ok)}/{len(results)}")
    print("结果: " + ("全绿 ✅" if all_ok else "存在失败 ❌"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
