"""数据工厂路由：函数列表 / 试算 / 收藏 / 历史 / 自定义函数。

设计：
- 纯函数全部在 web/data_factory.py；本层只做 DB 读写与 HTTP 编排；
- 启动后首次访问幂等 seed 内置函数到 data_factory_funcs；
- 历史上限 500 条/用户，超出删最旧；
- 自定义函数走 AST 白名单（data_factory.run_custom），禁止危险 import/属性。
"""
from __future__ import annotations

import json as _json

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func as sa_func
from sqlalchemy.orm import Session

from .. import data_factory as df
from ..db import get_session
from ..models import DataFactoryFunc, DataFactoryHistory
from .auth import get_current_user

router = APIRouter()

_HISTORY_LIMIT = 500
_SEEDED = False


def _seed_builtins(db: Session) -> None:
    """幂等把 REGISTRY 内置函数写入 data_factory_funcs（按 name 去重）。"""
    existing = {r[0] for r in db.query(DataFactoryFunc.name).all()}
    rows = [
        DataFactoryFunc(
            name=name, category=meta["category"], builtin=True,
            description=meta["description"], signature=meta["signature"],
            example=meta["example"], tags="", favorite=False, expr="",
        )
        for name, meta in df.REGISTRY.items() if name not in existing
    ]
    if rows:
        db.add_all(rows)
        db.commit()


def _ensure_seeded(db: Session) -> None:
    global _SEEDED
    if _SEEDED:
        return
    try:
        _seed_builtins(db)
    except Exception:  # noqa: BLE001  新库建表失败等不阻断（list 会自然报错）
        db.rollback()
        raise
    _SEEDED = True


def _func_to_dict(row: DataFactoryFunc) -> dict:
    return {
        "id": row.id, "name": row.name, "category": row.category,
        "builtin": row.builtin, "description": row.description,
        "signature": row.signature, "example": row.example,
        "tags": row.tags, "favorite": bool(row.favorite),
        "created_at": row.created_at.isoformat() if row.created_at else "",
    }


@router.get("/data-factory/funcs")
def list_funcs(category: str = "", q: str = "", favorite: bool = False,
               db: Session = Depends(get_session), user: dict = Depends(get_current_user)):
    """列出函数：按分类 / 关键字（名称+描述+签名）/ 收藏过滤。"""
    _ensure_seeded(db)
    query = db.query(DataFactoryFunc)
    if category:
        query = query.filter(DataFactoryFunc.category == category)
    if favorite:
        query = query.filter(DataFactoryFunc.favorite.is_(True))
    if q:
        like = f"%{q}%"
        query = query.filter(
            (DataFactoryFunc.name.like(like))
            | (DataFactoryFunc.description.like(like))
            | (DataFactoryFunc.signature.like(like))
        )
    rows = query.order_by(DataFactoryFunc.category, DataFactoryFunc.name).all()
    return [_func_to_dict(r) for r in rows]


@router.get("/data-factory/categories")
def list_categories(db: Session = Depends(get_session), user: dict = Depends(get_current_user)):
    """返回分类列表（含内置与自定义）。"""
    _ensure_seeded(db)
    cats = [r[0] for r in db.query(DataFactoryFunc.category).distinct().all() if r[0]]
    # 内置分类顺序优先
    ordered = [c for c in df.CATEGORIES if c in cats]
    ordered += [c for c in cats if c not in ordered]
    return ordered


@router.post("/data-factory/run")
def run_func(body: dict, db: Session = Depends(get_session), user: dict = Depends(get_current_user)):
    """试算函数：{func_name, args: [...]}。写历史并截断到 500/用户。"""
    _ensure_seeded(db)
    func_name = str(body.get("func_name", "")).strip()
    args = body.get("args") or []
    if not isinstance(args, (list, tuple)):
        raise HTTPException(422, "args 必须是数组")

    # 自定义函数（builtin=False）：按 expr + params 执行
    row = db.query(DataFactoryFunc).filter(DataFactoryFunc.name == func_name).first()
    if row is None:
        raise HTTPException(404, f"函数不存在: {func_name}")

    err: str | None = None
    result_str = ""
    if not row.builtin:
        try:
            params = _json.loads(row.tags) if row.tags else []
        except Exception:  # noqa: BLE001
            params = []
        ctx = {str(p): v for p, v in zip(params, args)}
        try:
            out = df.run_custom(row.expr, ctx)
            result_str = out if isinstance(out, str) else _json.dumps(out, ensure_ascii=False)
        except df.DataFactoryError as e:
            err = str(e)
        except Exception as e:  # noqa: BLE001  运行期类型/参数错误 -> 422
            err = f"自定义函数运行错误: {e}"
    else:
        try:
            out = df.call_func(func_name, list(args))
            result_str = out if isinstance(out, str) else _json.dumps(out, ensure_ascii=False)
        except df.DataFactoryError as e:
            err = str(e)

    if err:
        raise HTTPException(422, err)

    # 写历史 + 截断
    hist = DataFactoryHistory(
        user_id=user.get("username", ""), func_name=func_name,
        args=list(args), result=result_str[:4000],
    )
    db.add(hist)
    db.commit()
    _trim_history(db, user.get("username", ""))
    return {"func_name": func_name, "args": list(args), "result": result_str}


def _trim_history(db: Session, user_id: str) -> None:
    """保留最近 _HISTORY_LIMIT 条，超出删最旧。"""
    total = db.query(sa_func.count(DataFactoryHistory.id)).filter(
        DataFactoryHistory.user_id == user_id).scalar() or 0
    if total <= _HISTORY_LIMIT:
        return
    excess = total - _HISTORY_LIMIT
    oldest_ids = [
        r[0] for r in db.query(DataFactoryHistory.id)
        .filter(DataFactoryHistory.user_id == user_id)
        .order_by(DataFactoryHistory.id.asc()).limit(excess).all()
    ]
    if oldest_ids:
        db.query(DataFactoryHistory).filter(DataFactoryHistory.id.in_(oldest_ids)).delete(
            synchronize_session=False)
        db.commit()


@router.post("/data-factory/favorite/{func_id}")
def toggle_favorite(func_id: int, db: Session = Depends(get_session),
                     user: dict = Depends(get_current_user)):
    """切换收藏星标。"""
    row = db.query(DataFactoryFunc).filter(DataFactoryFunc.id == func_id).first()
    if row is None:
        raise HTTPException(404, "函数不存在")
    row.favorite = not bool(row.favorite)
    db.commit()
    return {"id": row.id, "favorite": bool(row.favorite)}


@router.get("/data-factory/history")
def list_history(limit: int = 50, db: Session = Depends(get_session),
                 user: dict = Depends(get_current_user)):
    """当前用户最近试算历史（新->旧）。"""
    rows = (db.query(DataFactoryHistory)
            .filter(DataFactoryHistory.user_id == user.get("username", ""))
            .order_by(DataFactoryHistory.id.desc()).limit(min(int(limit), 200)).all())
    return [{
        "id": r.id, "func_name": r.func_name, "args": r.args,
        "result": r.result, "created_at": r.created_at.isoformat() if r.created_at else "",
    } for r in rows]


@router.post("/data-factory/custom", status_code=201)
def create_custom(body: dict, db: Session = Depends(get_session),
                  user: dict = Depends(get_current_user)):
    """登记自定义函数：{name, expr, params:[...], description?}。

    expr 为 AST 白名单表达式（如 `a + b * 2`），params 为形参名列表。
    登记前先试编译校验，非法即拒（不写库）。
    """
    name = str(body.get("name", "")).strip()
    expr = str(body.get("expr", "")).strip()
    params = body.get("params") or []
    description = str(body.get("description", "")).strip()

    if not name or not re_identifier(name):
        raise HTTPException(422, "name 必须是合法标识符（字母/数字/下划线，不以数字开头）")
    if not expr:
        raise HTTPException(422, "expr 不能为空")
    if not isinstance(params, list) or not all(isinstance(p, str) and re_identifier(p) for p in params):
        raise HTTPException(422, "params 必须是标识符数组")

    # 与内置函数重名拒绝（避免覆盖内置）
    if name in df.REGISTRY:
        raise HTTPException(409, f"与内置函数重名: {name}")
    dup = db.query(DataFactoryFunc).filter(DataFactoryFunc.name == name).first()
    if dup is not None:
        raise HTTPException(409, f"函数已存在: {name}")

    # AST 白名单预校验（用占位参数试求值）：仅拒绝安全/语法违规；
    # 运行期类型错误（如 int+str）不阻断登记，运行时按实参类型再报。
    try:
        df.run_custom(expr, {p: 1 for p in params})
    except df.DataFactoryError as e:
        raise HTTPException(422, f"表达式非法: {e}")
    except Exception:  # noqa: BLE001  运行期类型错误放行
        pass

    row = DataFactoryFunc(
        name=name, category="自定义", builtin=False,
        description=description or f"自定义函数 {name}",
        signature=f"{name}({', '.join(params)})",
        example=f"${{{name}({', '.join(repr(p) for p in params)})}}",
        tags=_json.dumps(params), favorite=False, expr=expr,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _func_to_dict(row)


def re_identifier(s: str) -> bool:
    import re
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s))
