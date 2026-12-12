"""认证与 RBAC 权限矩阵（T35：4 角色权限生效；P2-3：双 Token 刷新轮换）。

角色：admin / qa / developer / viewer
- 演示模式：内置账号（密码可用 DEMO_PASSWORD 环境变量覆盖，默认 123456），token 为内存签发
- 生产模式：务必设置 DEMO_PASSWORD 强密码，并预留对接 SSO/JWT 的位置

P2-3 双 Token：
- access token：沿用内存 opaque token，短有效期（默认 15 分钟，AUTH_ACCESS_TTL 可调）；
  不发 refresh 也能直接用 access 调接口，旧链路完全兼容。
- refresh token：登录时额外下发随机串，DB 只存 SHA-256 哈希（不存明文），默认 7 天
  （AUTH_REFRESH_TTL 可调）。POST /api/auth/refresh 轮换：旧 refresh 标记 revoked，
  重放旧 refresh 一律 401（重放保护）。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from datetime import datetime, timedelta
from typing import Callable

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from ..db import get_session

# 演示密码可用环境变量覆盖（部署到非本机环境时务必设置强密码）
_DEMO_PASSWORD = os.environ.get("DEMO_PASSWORD", "123456")
# access token 短有效期：默认 15 分钟；兼容旧 AUTH_TOKEN_TTL 覆盖
_TOKEN_TTL = int(os.environ.get("AUTH_ACCESS_TTL", os.environ.get("AUTH_TOKEN_TTL", "900")))
# refresh token 有效期：默认 7 天
_REFRESH_TTL = int(os.environ.get("AUTH_REFRESH_TTL", str(7 * 24 * 3600)))

# 内置账号（演示）：username → (password, role)
DEMO_USERS = {
    "admin": (_DEMO_PASSWORD, "admin"),
    "qa": (_DEMO_PASSWORD, "qa"),
    "developer": (_DEMO_PASSWORD, "developer"),
    "viewer": (_DEMO_PASSWORD, "viewer"),
}

# 角色 → 可访问的模块（模块: 读/写）
ROLE_MATRIX: dict[str, dict[str, str]] = {
    "admin": {"*": "rw"},
    "qa": {"project": "rw", "repo": "rw", "task": "rw", "report": "rw", "knowledge": "rw",
           "eval": "rw", "metric": "r", "ci": "r", "agent": "r", "system": "r"},
    "developer": {"project": "r", "repo": "r", "task": "rw", "report": "r", "knowledge": "r",
                  "eval": "r", "metric": "r", "ci": "r", "agent": "r", "system": "r"},
    "viewer": {"project": "r", "repo": "r", "task": "r", "report": "r", "knowledge": "r",
               "eval": "r", "metric": "r", "ci": "r", "agent": "r", "system": "r"},
}

_TOKENS: dict[str, dict] = {}  # token → {username, role, exp}


def issue_token(username: str) -> str:
    token = secrets.token_urlsafe(24)
    _TOKENS[token] = {"username": username, "role": DEMO_USERS[username][1], "exp": time.time() + _TOKEN_TTL}
    return token


def authenticate(username: str, password: str) -> dict | None:
    user = DEMO_USERS.get(username)
    if user and hmac.compare_digest(user[0], password):
        return {"username": username, "role": user[1], "token": issue_token(username)}
    return None


# ---------------- P2-3：refresh token 轮换（只存哈希） ----------------
def hash_refresh(raw: str) -> str:
    """refresh token 明文 → SHA-256 哈希（DB 只存哈希，永不存明文）。"""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def issue_refresh_token(db: Session, user_id: str) -> tuple[str, datetime]:
    """签发新 refresh token：明文只返回给调用方一次，DB 存哈希。"""
    from ..models import RefreshToken

    raw = secrets.token_urlsafe(32)
    expires = datetime.now() + timedelta(seconds=_REFRESH_TTL)
    db.add(RefreshToken(user_id=user_id, token_hash=hash_refresh(raw), expires_at=expires))
    db.commit()
    return raw, expires


def rotate_refresh_token(db: Session, raw_refresh: str) -> dict:
    """用旧 refresh 换新 access + 新 refresh（轮换 + 重放保护）。

    命中以下任一情况一律 401：哈希未命中 / 已过期 / 已被吊销（重放）。
    成功后旧记录标记 revoked，后续重放旧 refresh 必然被拒。
    """
    from ..models import RefreshToken

    h = hash_refresh(raw_refresh)
    row = db.query(RefreshToken).filter(RefreshToken.token_hash == h).first()
    if row is None or row.revoked or row.expires_at < datetime.now():
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="refresh 无效、已过期或已被使用，请重新登录")
    # 轮换：吊销旧的
    row.revoked = True
    db.commit()
    new_access = issue_token(row.user_id)
    new_refresh, expires = issue_refresh_token(db, row.user_id)
    role = DEMO_USERS.get(row.user_id, ("", "viewer"))[1]
    return {
        "username": row.user_id,
        "role": role,
        "token": new_access,
        "refresh_token": new_refresh,
        "refresh_expires_at": expires.isoformat(),
    }


def get_current_user(authorization: str | None = Header(default=None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录")
    token = authorization.removeprefix("Bearer ").strip()
    info = _TOKENS.get(token)
    if info is None or info["exp"] < time.time():
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="登录已过期")
    return {"username": info["username"], "role": info["role"]}


def require_role(module: str, access: str = "r"):
    def _dep(user: dict = Depends(get_current_user)) -> dict:
        role = user["role"]
        allowed = ROLE_MATRIX.get(role, {})
        perm = allowed.get(module) or allowed.get("*")
        if perm is None or access not in perm:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail=f"{role} 无 {module}:{access} 权限")
        # 全局模块写权限不等于项目内写权限；api_assets 据此再校验 ProjectMember。
        return {**user, "_access": access}
    return _dep


def role_matrix() -> dict:
    return {role: {m: p for m, p in perms.items() if m != "*"} for role, perms in ROLE_MATRIX.items()}
