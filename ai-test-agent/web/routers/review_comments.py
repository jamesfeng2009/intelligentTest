"""P2-3 多人评审框架：用例评论/回复（parent_id 层级）+ 预置评审模板。

- 不做实时 IM / @通知（最小可用框架）。
- 模板：发表评论时带 template_type 且不填 content，按模板自动生成检查项清单。
- 层级：GET 返回平铺列表 + 由 parent_id 组装的 children 树。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from sqlalchemy import and_, or_

from ..db import get_session
from .. import models as m
from .auth import require_role
from .. import api_assets

router = APIRouter()

# 预置评审模板：template_type -> {title, items:[检查项]}
REVIEW_TEMPLATES: dict[str, dict] = {
    "functional": {
        "title": "功能用例评审",
        "items": [
            "正向主流程是否覆盖完整",
            "异常/分支路径是否有对应用例",
            "边界值与等价类是否划分充分",
            "权限与鉴权场景是否覆盖",
            "输入数据校验与非法输入是否验证",
            "失败重试与幂等性是否验证",
        ],
    },
    "ui": {
        "title": "UI 用例评审",
        "items": [
            "元素定位是否稳定（避免脆弱定位）",
            "多分辨率 / 浏览器适配是否验证",
            "交互反馈（加载/空态/报错）是否覆盖",
            "视觉一致性与主题样式是否检查",
            "关键操作路径是否有截图断言",
            "动效/异步等待是否使用显式等待",
        ],
    },
    "api": {
        "title": "API 用例评审",
        "items": [
            "入参必填/类型/边界校验是否覆盖",
            "状态码与业务错误码是否断言",
            "鉴权/越权访问是否验证",
            "接口幂等性与重复提交是否测试",
            "超时/性能上限是否设置",
            "依赖数据前置与清理是否自洽",
        ],
    },
}


def _owned_case(db: Session, case_id: int, case_type: str, user: dict, *, write: bool = False):
    """返回 (资产, 规范 asset_type)，先按可访问项目过滤候选，避免同 ID 跨表串流。"""
    from ..api_assets import can_access_project, require_project
    case_id = int(case_id or 0)
    candidates: list[tuple[object, str]] = []
    if case_type in ("api", "api_case"):
        if case_type == "api_case":
            row = db.get(m.ApiCase, case_id)
            if row: candidates.append((row, "api_case"))
        else:
            # 旧别名固定指向 TestCase；新 ApiCase 必须显式 api_case，避免同 ID 串流。
            row = db.get(m.TestCase, case_id)
            if row and row.case_type == "api":
                candidates.append((row, "test_case"))
            elif (api := db.get(m.ApiCase, case_id)) is not None:
                candidates.append((api, "api_case"))
    elif case_type in ("ui", "ui_case"):
        if case_type == "ui_case":
            row = db.get(m.UiCase, case_id)
            if row: candidates.append((row, "ui_case"))
        else:
            # 旧别名固定指向 TestCase；只有不存在旧 UI 时才兼容早期 UiCase 调用。
            row = db.get(m.TestCase, case_id)
            if row and row.case_type == "ui":
                candidates.append((row, "test_case"))
            elif (ui := db.get(m.UiCase, case_id)) is not None:
                candidates.append((ui, "ui_case"))
    elif case_type in ("functional", "test_case", "unit"):
        row = db.get(m.TestCase, case_id)
        allowed = {"functional"} if case_type == "test_case" else {case_type}
        if row and row.case_type in allowed: candidates.append((row, "test_case"))
    else:
        raise HTTPException(422, f"不支持的 case_type: {case_type}")

    visible = []
    for case, asset_type in candidates:
        project = db.get(m.Project, case.project_id)
        if project is not None and can_access_project(db, project, user=user, write=False):
            visible.append((case, asset_type))
    if not visible:
        # 不向非成员区分“不存在”和“存在但无权”，也不暴露另一项目的同 ID 候选。
        raise HTTPException(404, "用例不存在或无权访问")
    if len(visible) > 1:
        raise HTTPException(409, "case_type 存在跨资产歧义，请明确使用 api_case/ui_case/test_case")
    case, asset_type = visible[0]
    if write:
        require_project(db, case.project_id, write=True, user=user)
    return case, asset_type


@router.get("/review-comments/templates")
def list_templates(user: dict = Depends(require_role("knowledge", "r"))):
    return {"items": [{"type": k, **v} for k, v in REVIEW_TEMPLATES.items()]}


@router.get("/review-comments")
def list_comments(case_id: int, case_type: str = "functional",
                  db: Session = Depends(get_session),
                  user: dict = Depends(require_role("knowledge", "r"))):
    """按用例拉取评论，返回平铺列表 + parent_id 层级树。"""
    case, asset_type = _owned_case(db, case_id, case_type, user)
    rows = (db.query(m.ReviewComment)
            .filter(m.ReviewComment.case_id == case_id,
                    m.ReviewComment.project_id == case.project_id,
                    or_(m.ReviewComment.asset_type == asset_type,
                        and_(m.ReviewComment.asset_type == "",
                             m.ReviewComment.case_type == case_type)))
            .order_by(m.ReviewComment.id).all())
    flat = [{
        "id": r.id, "case_id": r.case_id, "case_type": r.case_type,
        "parent_id": r.parent_id, "author": r.author, "content": r.content,
        "template_type": r.template_type, "replies": [],
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]
    by_id = {c["id"]: c for c in flat}
    roots = []
    for c in flat:
        parent = by_id.get(c["parent_id"])
        if parent and parent["id"] != c["id"]:
            parent["replies"].append(c)
        else:
            roots.append(c)
    return {"items": flat, "tree": roots, "count": len(flat)}


@router.post("/review-comments", status_code=201)
def create_comment(body: dict, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("knowledge", "w"))):
    case_id = api_assets.parse_int(body.get("case_id", 0) or 0, "case_id")
    if case_id <= 0:
        raise HTTPException(422, "case_id 必填")
    case_type = str(body.get("case_type", "functional") or "functional")
    case, asset_type = _owned_case(db, case_id, case_type, user, write=True)
    if body.get("project_id") not in (None, ""):
        claimed_pid = api_assets.parse_int(body["project_id"], "project_id")
        if claimed_pid != int(case.project_id):
            raise HTTPException(422, "project_id 与用例所属项目不一致")
    parent_id = api_assets.parse_int(body.get("parent_id", 0) or 0, "parent_id")
    template_type = str(body.get("template_type", "") or "")
    content = str(body.get("content", "") or "").strip()

    # 回复校验：parent 必须存在且属于同一用例
    if parent_id:
        parent = db.get(m.ReviewComment, parent_id)
        if (parent is None or parent.case_id != case_id or
                parent.project_id != case.project_id or
                not (parent.asset_type == asset_type or
                     (not parent.asset_type and parent.case_type == case_type))):
            raise HTTPException(422, "回复的父评论不存在或不属于该用例")

    # 带模板且无正文 → 自动生成检查项
    if not content and template_type:
        tpl = REVIEW_TEMPLATES.get(template_type)
        if not tpl:
            raise HTTPException(422, f"未知模板: {template_type}")
        content = f"【{tpl['title']}】评审检查项：\n" + \
            "\n".join(f"- {it}" for it in tpl["items"])

    if not content:
        raise HTTPException(422, "content 与 template_type 至少填一个")

    row = m.ReviewComment(
        project_id=case.project_id,
        case_id=case_id, case_type=case_type, asset_type=asset_type, parent_id=parent_id,
        author=user["username"], content=content, template_type=template_type,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"id": row.id, "author": row.author, "content": row.content,
            "parent_id": row.parent_id, "template_type": row.template_type,
            "created_at": row.created_at.isoformat() if row.created_at else None}
