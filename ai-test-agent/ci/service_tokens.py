"""CI Service Token：独立于用户登录 token 的项目级最小权限凭证。"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime

from fastapi import Depends, Header, HTTPException
from sqlalchemy.orm import Session

from web.db import get_session
from web import models as m

TOKEN_PREFIX = "cit_"
VALID_SCOPES = {"ci:trigger", "ci:read", "ci:report"}


def hash_token(raw: str) -> str:
    return hashlib.sha256((raw or "").encode("utf-8")).hexdigest()


def issue_token() -> tuple[str, str, str]:
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return raw, raw[:12], hash_token(raw)


def create_token(db: Session, project_id: int, name: str, scopes: list[str] | None,
                 expires_at: datetime | None, created_by: str) -> tuple[m.ServiceToken, str]:
    raw, prefix, digest = issue_token()
    allowed = sorted(set(scopes or ["ci:trigger", "ci:read"]))
    if not allowed or any(scope not in VALID_SCOPES for scope in allowed):
        raise HTTPException(400, "scopes 仅支持 ci:trigger/ci:read/ci:report，且不能为空")
    row = m.ServiceToken(project_id=project_id, name=name[:128] or "CI token",
                         token_prefix=prefix, token_hash=digest, scopes=allowed,
                         expires_at=expires_at, created_by=created_by)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row, raw


def authenticate(db: Session, authorization: str | None, required_scope: str) -> m.ServiceToken:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, {"code": "ci_auth_required", "message": "CI 接口需要 Service Token"})
    raw = authorization.removeprefix("Bearer ").strip()
    if not raw.startswith(TOKEN_PREFIX):
        raise HTTPException(401, {"code": "ci_service_token_required",
                                  "message": "用户登录 token 不能用于 CI Service API"})
    row = db.query(m.ServiceToken).filter_by(token_hash=hash_token(raw)).first()
    now = datetime.now()
    if row is None:
        raise HTTPException(401, {"code": "ci_token_invalid", "message": "Service Token 无效"})
    if row.revoked_at is not None:
        raise HTTPException(401, {"code": "ci_token_revoked", "message": "Service Token 已吊销"})
    if row.expires_at is not None and row.expires_at <= now:
        raise HTTPException(401, {"code": "ci_token_expired", "message": "Service Token 已过期"})
    if required_scope and required_scope not in (row.scopes or []):
        raise HTTPException(403, {"code": "ci_scope_denied", "message": f"缺少 scope: {required_scope}"})
    row.last_used_at = now
    db.commit()
    return row


def require_ci_scope(scope: str):
    def dependency(authorization: str | None = Header(default=None),
                   db: Session = Depends(get_session)) -> m.ServiceToken:
        # 先验证 token 本身；具体路由完成项目归属检查后再调用 enforce_scope，
        # 避免“跨项目 + 缺 scope”提前返回 403 而泄漏目标项目存在性。
        return authenticate(db, authorization, None)
    return dependency


def enforce_scope(token: m.ServiceToken, scope: str) -> None:
    if scope and scope not in (token.scopes or []):
        raise HTTPException(403, {"code": "ci_scope_denied", "message": f"缺少 scope: {scope}"})


def can_access_project(token: m.ServiceToken, project_id: int) -> bool:
    return int(token.project_id) == int(project_id)


def enforce_project(token: m.ServiceToken, project_id: int) -> None:
    if not can_access_project(token, project_id):
        # 不向一个项目的 token 泄漏另一个项目是否存在。
        raise HTTPException(404, {"code": "ci_project_not_found", "message": "项目不存在或 Token 无权限"})


def token_dict(row: m.ServiceToken) -> dict:
    return {"id": row.id, "project_id": row.project_id, "name": row.name,
            "token_prefix": row.token_prefix, "scopes": row.scopes or [],
            "expires_at": row.expires_at.isoformat() if row.expires_at else None,
            "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None,
            "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
            "created_by": row.created_by, "created_at": row.created_at.isoformat()}
