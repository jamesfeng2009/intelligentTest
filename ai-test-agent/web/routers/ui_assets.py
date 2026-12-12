"""UI 资产化路由：页面树 + 元素库（对标 TestHub 元素库能力）。

页面树（/api/ui-pages）：
    GET    /ui-pages?project_id=            列表（按 project_id 返回 parent_id 构成的树）
    POST   /ui-pages                         新建页面节点
    PUT    /ui-pages/{id}                    改（name/url/parent_id/sort_order）
    DELETE /ui-pages/{id}                    删（子节点 parent_id 归 0，不级联删除）

元素库（/api/ui-elements）：
    GET    /ui-elements?project_id=&page_id=&q=   列表（按项目/所属页/关键字过滤）
    POST   /ui-elements                          新建
    PUT    /ui-elements/{id}                      改
    DELETE /ui-elements/{id}                     删
    POST   /ui-elements/batch                     批量导入
    POST   /ui-elements/{id}/validate            在线探针验证（ui_service 不可达时优雅降级）

ref_count 口径：列表返回时实时扫描当前项目下 ui_cases.steps，统计 step.element_id /
step.element 指向该元素的用例步数（非冗余字段，随 ui_cases 写入自动反映，无需手动维护）。
"""
from __future__ import annotations

import json
import os
import urllib.request
import urllib.error
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..db import get_session
from .. import models as m
from .. import api_assets
from ..api_assets import get_owned, require_project
from .auth import require_role

router = APIRouter()

# 12 种定位策略（前端下拉同此清单）
LOCATOR_TYPES = [
    "id", "css", "xpath", "text", "role", "label",
    "placeholder", "testid", "aria", "title", "url", "regex",
]
# 元素类型枚举
ELEMENT_TYPES = [
    "button", "input", "text", "link", "select", "checkbox",
    "radio", "table", "image", "iframe", "custom",
]
# 可选强制操作
FORCE_ACTIONS = ["force_click", "no_wait", "scroll_into_view", "ignore_https_errors", "slow_mo"]

HEALTH_STATUSES = ("healthy", "stale", "broken")


# ---------------- 序列化 ----------------
def _page_dict(p: m.UiPage) -> dict:
    return {
        "id": p.id, "project_id": p.project_id, "parent_id": p.parent_id or 0,
        "name": p.name, "url": p.url or "", "sort_order": p.sort_order or 0,
        "created_at": _iso(p.created_at), "updated_at": _iso(p.updated_at),
    }


def _element_dict(e: m.UiElement, ref_count: int = 0) -> dict:
    return {
        "id": e.id, "project_id": e.project_id, "page_id": e.page_id or 0,
        "name": e.name, "element_type": e.element_type or "custom",
        "locator_type": e.locator_type or "css", "locator_value": e.locator_value or "",
        "timeout_ms": e.timeout_ms or 5000,
        "force_actions": list(e.force_actions or []),
        "health": dict(e.health or {}),
        "ref_count": ref_count,
        "note": e.note or "",
        "created_at": _iso(e.created_at), "updated_at": _iso(e.updated_at),
    }


def _iso(dt) -> str:
    return dt.isoformat() if isinstance(dt, datetime) else str(dt or "")


def _normalize_str(v, field: str, maxlen: int = 512) -> str:
    s = str(v or "").strip()
    if not s:
        raise HTTPException(400, f"{field} 必填")
    return s[:maxlen]


# ---------------- ref_count 实时计算 ----------------
def _compute_ref_counts(db: Session, project_id: int) -> dict[int, int]:
    """扫描当前项目 ui_cases.steps，统计每个元素被引用的步数。

    step 约定为 dict：{"element_id": <id>, "action": "..."} 或 {"element": <id>}。
    SQLite / PostgreSQL 通用（在 Python 侧扫描 JSON，不依赖方言函数）。
    """
    counts: dict[int, int] = {}
    cases = db.query(m.UiCase).filter_by(project_id=project_id).all()
    for c in cases:
        for step in (c.steps or []):
            if not isinstance(step, dict):
                continue
            eid = step.get("element_id")
            if eid is None:
                eid = step.get("element")
            if isinstance(eid, int):
                counts[eid] = counts.get(eid, 0) + 1
    return counts


# ==================== 页面树 ====================
@router.get("/ui-pages")
def list_pages(project_id: int, db: Session = Depends(get_session),
               user: dict = Depends(require_role("task", "r"))):
    """返回 parent_id 构成的树（children 递归嵌套）。parent_id=0 或父节点缺失视为根。"""
    require_project(db, project_id, user=user)
    pages = db.query(m.UiPage).filter_by(project_id=project_id).order_by(
        m.UiPage.sort_order, m.UiPage.id).all()
    ids = {p.id for p in pages}
    by_parent: dict[int, list[m.UiPage]] = {}
    for p in pages:
        by_parent.setdefault(p.parent_id or 0, []).append(p)

    def _node(p: m.UiPage) -> dict:
        d = _page_dict(p)
        d["children"] = [_node(c) for c in by_parent.get(p.id, [])]
        return d

    # 根 = parent_id==0 或父节点已不存在的孤儿节点
    roots = [p for p in pages if (p.parent_id or 0) == 0 or (p.parent_id or 0) not in ids]
    roots.sort(key=lambda x: (x.sort_order or 0, x.id))
    return [_node(r) for r in roots]


@router.post("/ui-pages", status_code=201)
def create_page(body: dict, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "w"))):
    raw_project_id = body.get("project_id")
    project_id = api_assets.parse_int(0 if raw_project_id in (None, "") else raw_project_id,
                                      "project_id")
    require_project(db, project_id, write=True, user=user)
    name = _normalize_str(body.get("name"), "页面名称", 128)
    raw_parent_id = body.get("parent_id")
    parent_id = api_assets.parse_int(0 if raw_parent_id in (None, "") else raw_parent_id,
                                     "parent_id")
    if parent_id:
        parent = db.get(m.UiPage, parent_id)
        if parent is None or parent.project_id != project_id:
            raise HTTPException(400, "父页面不存在或不属于该项目")
    p = m.UiPage(
        project_id=project_id, parent_id=parent_id, name=name,
        url=str(body.get("url") or "").strip()[:512],
        sort_order=api_assets.parse_int(body["sort_order"], "sort_order")
        if body.get("sort_order") not in (None, "") else 0,
    )
    db.add(p)
    db.commit()
    db.refresh(p)
    return _page_dict(p)


@router.put("/ui-pages/{page_id}")
def update_page(page_id: int, body: dict, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "w"))):
    p = get_owned(db, m.UiPage, page_id, label="页面", write=True, user=user)
    if "name" in body:
        p.name = _normalize_str(body.get("name"), "页面名称", 128)
    if "url" in body:
        p.url = str(body.get("url") or "").strip()[:512]
    if "sort_order" in body:
        p.sort_order = api_assets.parse_int(
            0 if body.get("sort_order") in (None, "") else body["sort_order"], "sort_order")
    if "parent_id" in body:
        new_parent = api_assets.parse_int(
            0 if body.get("parent_id") in (None, "") else body["parent_id"], "parent_id")
        if new_parent == p.id:
            raise HTTPException(400, "不能把页面挂到自己下面")
        if new_parent:
            parent = db.get(m.UiPage, new_parent)
            if parent is None or parent.project_id != p.project_id:
                raise HTTPException(400, "父页面不存在或不属于该项目")
        p.parent_id = new_parent
    p.updated_at = datetime.now()
    db.commit()
    db.refresh(p)
    return _page_dict(p)


@router.delete("/ui-pages/{page_id}", status_code=204)
def delete_page(page_id: int, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "w"))):
    p = get_owned(db, m.UiPage, page_id, label="页面", write=True, user=user)
    # 级联：子节点 parent_id 归 0（成为根），不删除子节点本身
    children = db.query(m.UiPage).filter_by(parent_id=page_id).all()
    for c in children:
        c.parent_id = 0
    # 归属到该页面的元素变为未归属（page_id=0），不删除元素
    elems = db.query(m.UiElement).filter_by(page_id=page_id).all()
    for e in elems:
        e.page_id = 0
    db.delete(p)
    db.commit()


# ==================== 元素库 ====================
def _validate_element_payload(body: dict, partial: bool = False) -> dict:
    """提取并校验元素字段，返回可用于构造/更新的 dict。"""
    out: dict = {}
    if "name" in body or not partial:
        out["name"] = _normalize_str(body.get("name"), "元素名称", 128)
    if "element_type" in body or not partial:
        et = str(body.get("element_type") or "custom").strip()
        if et not in ELEMENT_TYPES:
            raise HTTPException(400, f"element_type 必须是 {ELEMENT_TYPES} 之一")
        out["element_type"] = et
    if "locator_type" in body or not partial:
        lt = str(body.get("locator_type") or "css").strip()
        if lt not in LOCATOR_TYPES:
            raise HTTPException(400, f"locator_type 必须是 {LOCATOR_TYPES} 之一")
        out["locator_type"] = lt
    if "locator_value" in body or not partial:
        out["locator_value"] = _normalize_str(body.get("locator_value"), "定位值", 4096)
    if "timeout_ms" in body or not partial:
        out["timeout_ms"] = int(body.get("timeout_ms") or 5000)
    if "force_actions" in body:
        fa = body.get("force_actions") or []
        if not isinstance(fa, list):
            raise HTTPException(400, "force_actions 必须是数组")
        out["force_actions"] = [str(x) for x in fa if str(x) in FORCE_ACTIONS]
    if "note" in body:
        out["note"] = str(body.get("note") or "")[:2000]
    # 注意：page_id 不在此处返回，由调用方单独校验/赋值，避免与显式 page_id= 重复传参
    return out


@router.get("/ui-elements")
def list_elements(project_id: int, page_id: int | None = None, q: str | None = None,
                  db: Session = Depends(get_session),
                  user: dict = Depends(require_role("task", "r"))):
    require_project(db, project_id, user=user)
    query = db.query(m.UiElement).filter_by(project_id=project_id)
    if page_id is not None:
        query = query.filter(m.UiElement.page_id == page_id)  # 含 0（未归属）
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        query = query.filter(
            m.UiElement.name.like(like, escape="\\") |
            m.UiElement.locator_value.like(like, escape="\\")
        )
    elems = query.order_by(m.UiElement.id.desc()).limit(500).all()

    # 页面名映射
    page_ids = {e.page_id or 0 for e in elems} - {0}
    page_map = {}
    if page_ids:
        for p in db.query(m.UiPage).filter(m.UiPage.id.in_(page_ids)).all():
            page_map[p.id] = p.name

    ref_counts = _compute_ref_counts(db, project_id)
    out = []
    for e in elems:
        d = _element_dict(e, ref_count=ref_counts.get(e.id, 0))
        d["page_name"] = page_map.get(e.page_id or 0, "（未归属）" if (e.page_id or 0) == 0 else "")
        out.append(d)
    return out


@router.post("/ui-elements", status_code=201)
def create_element(body: dict, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "w"))):
    project_id = api_assets.body_int(body, "project_id")
    require_project(db, project_id, write=True, user=user)
    fields = _validate_element_payload(body)
    page_id = api_assets.body_int(body, "page_id")
    if page_id:
        page = db.get(m.UiPage, page_id)
        if page is None or page.project_id != project_id:
            raise HTTPException(400, "所属页面不存在或不属于该项目")
    e = m.UiElement(project_id=project_id, page_id=page_id, **fields)
    db.add(e)
    db.commit()
    db.refresh(e)
    return _element_dict(e, ref_count=0)


@router.put("/ui-elements/{element_id}")
def update_element(element_id: int, body: dict, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "w"))):
    e = get_owned(db, m.UiElement, element_id, label="元素", write=True, user=user)
    fields = _validate_element_payload(body, partial=True)
    # page_id 单独校验/赋值（不在通用 fields 内）
    if "page_id" in body:
        new_pid = api_assets.body_int(body, "page_id")
        if new_pid:
            page = db.get(m.UiPage, new_pid)
            if page is None or page.project_id != e.project_id:
                raise HTTPException(400, "所属页面不存在或不属于该项目")
        e.page_id = new_pid
    for k, v in fields.items():
        setattr(e, k, v)
    e.updated_at = datetime.now()
    db.commit()
    db.refresh(e)
    return _element_dict(e, ref_count=_compute_ref_counts(db, e.project_id).get(e.id, 0))


@router.delete("/ui-elements/{element_id}", status_code=204)
def delete_element(element_id: int, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "w"))):
    e = get_owned(db, m.UiElement, element_id, label="元素", write=True, user=user)
    db.delete(e)
    db.commit()


@router.post("/ui-elements/batch", status_code=201)
def batch_import_elements(body: dict, db: Session = Depends(get_session),
                          user: dict = Depends(require_role("task", "w"))):
    """批量导入元素。body: {project_id, page_id?, items: [{name, element_type, locator_type, locator_value, ...}]}"""
    project_id = api_assets.body_int(body, "project_id")
    require_project(db, project_id, write=True, user=user)
    items = body.get("items") or []
    if not isinstance(items, list) or not items:
        raise HTTPException(400, "items 不能为空")
    default_page = api_assets.body_int(body, "page_id")
    created = 0
    skipped = 0
    for raw in items:
        if not isinstance(raw, dict):
            skipped += 1
            continue
        try:
            fields = _validate_element_payload(raw)
        except HTTPException:
            skipped += 1
            continue
        page_id = int(raw.get("page_id") or default_page)
        if page_id and db.query(m.UiPage.id).filter_by(
                id=page_id, project_id=project_id).first() is None:
            skipped += 1
            continue
        e = m.UiElement(project_id=project_id, page_id=page_id, **fields)
        db.add(e)
        created += 1
    db.commit()
    return {"created": created, "skipped": skipped}


# ==================== 在线元素验证 ====================
def _ui_service_url() -> str:
    return (os.environ.get("AI_TEST_UI_SERVICE_URL") or "http://127.0.0.1:8399").rstrip("/")


def _js_str(s: str) -> str:
    """转成 JS 单引号字符串字面量（用于注入 probe 代码）。"""
    return json.dumps(str(s), ensure_ascii=False)


def _locator_js_expr(locator_type: str, value: str) -> str:
    """把定位策略 + 定位值映射成一句 Playwright locator 表达式。"""
    v = _js_str(value)
    if locator_type == "id":
        return f"page.locator('[id=' + {v} + ']')"
    if locator_type == "css":
        return f"page.locator({v})"
    if locator_type == "xpath":
        return f"page.locator('xpath=' + {v})"
    if locator_type == "text":
        return f"page.getByText({v}, {{ exact: false }})"
    if locator_type == "role":
        return f"page.getByRole({v})"
    if locator_type == "label":
        return f"page.getByLabel({v})"
    if locator_type == "placeholder":
        return f"page.getByPlaceholder({v})"
    if locator_type == "testid":
        return f"page.getByTestId({v})"
    if locator_type == "aria":
        return f"page.locator('[aria-label=' + {v} + ']')"
    if locator_type == "title":
        return f"page.getByTitle({v})"
    if locator_type == "regex":
        return f"page.getByText(new RegExp({v}, 'i'))"
    # url 类型在 _build_probe_code 中单独处理
    return f"page.locator({v})"


def _build_probe_code(locator_type: str, value: str, base_url: str, timeout_ms: int) -> str:
    """生成最小探针代码：goto(base_url) 后用 locator 判断元素是否存在/可见。"""
    url_lit = _js_str(base_url)
    to = max(1000, int(timeout_ms or 5000))
    if locator_type == "url":
        return (
            f"await page.goto({url_lit}, {{ waitUntil: 'domcontentloaded', timeout: 30000 }});\n"
            f"if (!page.url().includes({_js_str(value)})) {{\n"
            f"  throw new Error('URL_NOT_MATCH: expected contains ' + {_js_str(value)} + ' , got ' + page.url());\n"
            f"}}\n"
            f"logs.push('[probe] url matched: ' + page.url());\n"
        )
    expr = _locator_js_expr(locator_type, value)
    return (
        f"await page.goto({url_lit}, {{ waitUntil: 'domcontentloaded', timeout: 30000 }});\n"
        f"const __loc = {expr};\n"
        f"const __n = await __loc.count();\n"
        f"if (__n === 0) {{ throw new Error('ELEMENT_NOT_FOUND: {locator_type}=' + {_js_str(value)}); }}\n"
        f"await __loc.first().waitFor({{ state: 'visible', timeout: {to} }});\n"
        f"logs.push('[probe] element hit x' + __n + ' ({locator_type})');\n"
    )


@router.post("/ui-elements/{element_id}/validate")
def validate_element(element_id: int, db: Session = Depends(get_session),
                     user: dict = Depends(require_role("task", "w"))):
    """用元素所属页面的 base_url + locator 调 ui_service 做一次"元素是否存在"探针，回写 health。

    ui_service 不可达时优雅降级：返回 {ok:false, degraded:true, reason:...}，不抛 500。
    """
    e = get_owned(db, m.UiElement, element_id, label="元素", write=True, user=user)

    # base_url 来自所属页面
    base_url = ""
    if e.page_id:
        page = db.get(m.UiPage, e.page_id)
        if page is not None:
            base_url = (page.url or "").strip()
    if not base_url:
        return {
            "ok": False, "degraded": False,
            "reason": "元素未归属到带 URL 的页面，请先在所属页面配置 URL",
            "health": dict(e.health or {}),
        }

    test_code = _build_probe_code(e.locator_type or "css", e.locator_value or "",
                                  base_url, e.timeout_ms or 5000)
    svc = _ui_service_url()
    payload = json.dumps({
        "task_id": f"validate-{e.id}",
        "test_code": test_code,
        "base_url": base_url,
        "timeout": int((e.timeout_ms or 5000) + 15000),  # 给浏览器启动留余量
    }).encode("utf-8")
    req = urllib.request.Request(
        svc + "/api/ui/run", data=payload,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=max(10, int((e.timeout_ms or 5000) / 1000) + 20)) as resp:
            raw = resp.read().decode("utf-8", "replace")
        result = json.loads(raw) if raw else {}
    except (urllib.error.URLError, TimeoutError, OSError) as ex:
        # 连接拒绝 / 超时 / 服务未启动 → 优雅降级
        return {
            "ok": False, "degraded": True,
            "reason": f"ui_service 不可达（{svc}）：{type(ex).__name__}",
            "health": dict(e.health or {}),
        }
    except Exception as ex:  # noqa: BLE001
        return {
            "ok": False, "degraded": True,
            "reason": f"ui_service 响应解析失败：{type(ex).__name__}: {ex}",
            "health": dict(e.health or {}),
        }

    status = (result.get("status") or "").lower()
    if status == "success":
        health_status = "healthy"
        err = ""
    elif status in ("failed", "error"):
        health_status = "broken"
        err = str(result.get("error") or "执行失败").strip()
    else:
        health_status = "stale"
        err = str(result.get("error") or f"未知状态: {status}").strip()

    e.health = {
        "status": health_status,
        "last_checked": datetime.now().isoformat(),
        "error": err[:500],
    }
    e.updated_at = datetime.now()
    db.commit()
    db.refresh(e)
    return {
        "ok": health_status == "healthy",
        "degraded": False,
        "status": health_status,
        "duration_ms": result.get("duration_ms"),
        "logs": result.get("logs", []),
        "reason": err,
        "health": e.health,
    }
