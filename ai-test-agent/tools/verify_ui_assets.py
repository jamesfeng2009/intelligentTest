"""UI 资产化（页面树 + 元素库）离线验收脚本。

在临时 SQLite 库上直接调 router 逻辑（FastAPI TestClient），覆盖：
  - 页面树：新建根/子页面、列表返回树、改、排序、删父节点（子节点 parent_id 归 0）
  - 元素库：新建/改/删/关键字过滤/批量导入、ref_count 实时口径
  - 在线验证：ui_service 关闭时优雅降级（degraded:true，不抛 500）
  - 非法 locator_type / 缺字段 校验

退出码 0 = 全绿。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# 在导入 web.db 之前把 DATABASE_URL 指向临时 SQLite（engine 在 import 期创建）
_TMP_DIR = tempfile.mkdtemp(prefix="ui_assets_verify_")
_TMP_DB = Path(_TMP_DIR) / "verify.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB}"
# 指向一个必然拒绝连接的端口，确保 validate 走降级分支（不依赖真实 ui_service）
os.environ["AI_TEST_UI_SERVICE_URL"] = "http://127.0.0.1:1"

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m  # noqa: E402
from web.routers import ui_assets  # noqa: E402
from web.routers import auth as auth_mod  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    results.append((label, bool(cond), detail))


def main() -> int:
    init_db()

    # 种子：一个项目 + 直接写库（绕过鉴权，因为我们用 TestClient + 依赖覆盖）
    db = SessionLocal()
    try:
        proj = m.Project(name="verify-ui-proj")
        db.add(proj)
        db.flush()
        pid = proj.id
        # 造一个引用元素的 ui_case，用于校验 ref_count 口径
        db.commit()
    finally:
        db.close()

    # 组装只含本 router 的最小 app，覆盖 DB 会话与鉴权
    def override_session():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    def override_user():
        return {"username": "verify", "role": "admin"}

    app = FastAPI()
    app.dependency_overrides[ui_assets.get_session] = override_session
    app.dependency_overrides[auth_mod.get_current_user] = override_user
    app.include_router(ui_assets.router, prefix="/api")
    client = TestClient(app)

    # ---------- 页面树 ----------
    # 新建根页面
    r = client.post("/api/ui-pages", json={"project_id": pid, "name": "登录页", "url": "https://demo.test/login"})
    check("新建根页面 201", r.status_code == 201, str(r.status_code))
    root_id = r.json()["id"]

    # 新建子页面
    r = client.post("/api/ui-pages", json={"project_id": pid, "parent_id": root_id, "name": "登录-表单", "url": ""})
    child_id = r.json()["id"]
    check("新建子页面 201", r.status_code == 201 and r.json()["parent_id"] == root_id, str(r.json()))

    # 列表返回树
    r = client.get("/api/ui-pages", params={"project_id": pid})
    tree = r.json()
    check("页面树返回 200", r.status_code == 200)
    check("树根数量=1", len(tree) == 1, str(len(tree)))
    check("根含 1 个子节点", len(tree[0].get("children", [])) == 1, str(tree[0].get("children")))
    check("子节点名正确", tree[0]["children"][0]["name"] == "登录-表单")

    # 改页面
    r = client.put(f"/api/ui-pages/{child_id}", json={"name": "登录-表单V2", "sort_order": 5})
    check("改页面 200", r.status_code == 200 and r.json()["name"] == "登录-表单V2", str(r.status_code))

    # 排序：把根页面 sort_order 设大
    r = client.put(f"/api/ui-pages/{root_id}", json={"sort_order": 9})
    check("改 sort_order 200", r.status_code == 200 and r.json()["sort_order"] == 9)

    # 删父页面 → 子节点 parent_id 归 0
    r = client.delete(f"/api/ui-pages/{root_id}")
    check("删父页面 204", r.status_code == 204, str(r.status_code))
    r = client.get("/api/ui-pages", params={"project_id": pid})
    tree = r.json()
    check("删父后子节点提升为根", len(tree) == 1 and tree[0]["id"] == child_id and tree[0]["parent_id"] == 0, str(tree))

    # 把根页面 URL 重新挂回（用于 validate base_url）
    r = client.put(f"/api/ui-pages/{child_id}", json={"url": "https://demo.test/login"})
    check("补页面 URL 200", r.status_code == 200 and r.json()["url"].startswith("https://"))

    # ---------- 元素库 ----------
    # 新建元素
    r = client.post("/api/ui-elements", json={
        "project_id": pid, "page_id": child_id, "name": "登录按钮",
        "element_type": "button", "locator_type": "css", "locator_value": "#login-btn",
        "timeout_ms": 3000, "force_actions": ["force_click", "no_such_action"],
    })
    check("新建元素 201", r.status_code == 201, str(r.status_code) + " " + r.text)
    elem = r.json()
    elem_id = elem["id"]
    check("force_actions 白名单过滤", elem["force_actions"] == ["force_click"], str(elem["force_actions"]))
    check("默认 timeout 兜底", elem["timeout_ms"] == 3000)

    # 非法 locator_type 拒绝
    r = client.post("/api/ui-elements", json={
        "project_id": pid, "name": "x", "locator_type": "not_a_type", "locator_value": "y",
    })
    check("非法 locator_type 400", r.status_code == 400, str(r.status_code))

    # 非法 element_type 拒绝
    r = client.post("/api/ui-elements", json={
        "project_id": pid, "name": "x", "element_type": "widget", "locator_type": "css", "locator_value": "y",
    })
    check("非法 element_type 400", r.status_code == 400, str(r.status_code))

    # 缺 name 拒绝
    r = client.post("/api/ui-elements", json={"project_id": pid, "locator_type": "css", "locator_value": "y"})
    check("缺 name 400", r.status_code == 400, str(r.status_code))

    # 改元素
    r = client.put(f"/api/ui-elements/{elem_id}", json={"name": "登录按钮V2", "timeout_ms": 7000})
    check("改元素 200", r.status_code == 200 and r.json()["name"] == "登录按钮V2", str(r.status_code))

    # ref_count 口径：写一个引用该元素的 ui_case
    db2 = SessionLocal()
    try:
        uc = m.UiCase(project_id=pid, name="登录用例", steps=[
            {"action": "goto", "url": "/login"},
            {"action": "click", "element_id": elem_id},
            {"action": "click", "element_id": 99999},  # 未引用，不计入
        ])
        db2.add(uc)
        db2.commit()
    finally:
        db2.close()

    # 列表 + ref_count + page_name
    r = client.get("/api/ui-elements", params={"project_id": pid})
    elems = r.json()
    mine = [e for e in elems if e["id"] == elem_id]
    check("列表含元素", len(mine) == 1)
    if mine:
        check("ref_count=1（实时扫描 ui_cases.steps）", mine[0]["ref_count"] == 1, str(mine[0]["ref_count"]))
        check("page_name 回显", mine[0]["page_name"] == "登录-表单V2", str(mine[0].get("page_name")))

    # 关键字过滤
    r = client.get("/api/ui-elements", params={"project_id": pid, "q": "不存在的关键词xyz"})
    check("关键字过滤无命中", len(r.json()) == 0)
    r = client.get("/api/ui-elements", params={"project_id": pid, "q": "登录按钮"})
    check("关键字过滤有命中", any(e["id"] == elem_id for e in r.json()))

    # page_id 过滤
    r = client.get("/api/ui-elements", params={"project_id": pid, "page_id": child_id})
    check("page_id 过滤命中", any(e["id"] == elem_id for e in r.json()))

    # 批量导入
    r = client.post("/api/ui-elements/batch", json={
        "project_id": pid, "page_id": child_id,
        "items": [
            {"name": "用户名输入", "element_type": "input", "locator_type": "label", "locator_value": "用户名"},
            {"name": "密码输入", "element_type": "input", "locator_type": "css", "locator_value": "input[type=password]"},
            {"bad_field": 1},  # 应被跳过
        ],
    })
    check("批量导入 201", r.status_code == 201, str(r.status_code))
    check("批量导入 created=2 skipped=1", r.json() == {"created": 2, "skipped": 1}, str(r.json()))

    # ---------- 在线验证（ui_service 关闭 → 降级） ----------
    r = client.post(f"/api/ui-elements/{elem_id}/validate")
    check("validate 不抛 500", r.status_code == 200, str(r.status_code))
    body = r.json()
    check("validate 降级 degraded=true", body.get("degraded") is True, str(body))
    check("validate 给出原因", "ui_service" in (body.get("reason") or ""), str(body.get("reason")))

    # 未归属页面的元素 → 非降级但不可验证
    r = client.post("/api/ui-elements", json={
        "project_id": pid, "name": "孤儿元素", "locator_type": "css", "locator_value": ".x",
    })
    orphan_id = r.json()["id"]
    r = client.post(f"/api/ui-elements/{orphan_id}/validate")
    body = r.json()
    check("未归属页面元素 validate degraded=false", body.get("degraded") is False, str(body))
    check("未归属页面元素 validate ok=false", body.get("ok") is False)
    check("未归属页面元素提示配置 URL", "URL" in (body.get("reason") or ""), str(body.get("reason")))

    # 删除元素
    r = client.delete(f"/api/ui-elements/{orphan_id}")
    check("删元素 204", r.status_code == 204, str(r.status_code))
    r = client.delete(f"/api/ui-elements/{elem_id}")
    check("删元素 204", r.status_code == 204, str(r.status_code))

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
    raise SystemExit(main())
