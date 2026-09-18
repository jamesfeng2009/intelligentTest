"""登录态（storage state）加解密工具（P1-4）。

Playwright 的 storage_state（cookies + localStorage）可能包含登录凭证，
严禁明文落库。本模块：

- 优先用 Fernet（cryptography 库，AES 对称 + 完整性校验）；
- 密钥来源：环境变量 AI_TEST_SCRIPT_SECRET。未配置时生成一次性内存密钥
  （进程重启后旧密文不可解，仅用于演示/离线验证；生产务必配置稳定密钥）。
- cryptography 不可用时退化为简单对称（XOR + base64），**仅为兜底占位，
  不提供真正的机密性**，已用注释明确标注。

接口：encrypt_str(plain) -> str / decrypt_str(token) -> str，全部字符串进出。
"""
from __future__ import annotations

import base64
import hashlib
import os
import time

_PREFIX = "fernet::"
_FALLBACK_PREFIX = "fallback::"


def _load_or_create_key() -> bytes:
    """从 env 读密钥；没有则派生一个进程内随机密钥（重启失效，仅演示）。"""
    raw = os.environ.get("AI_TEST_SCRIPT_SECRET", "").strip()
    if raw:
        # 用户给的任意口令 → 归一为 Fernet 可用的 32 字节 url-safe base64 密钥
        import base64 as _b64
        digest = hashlib.sha256(raw.encode("utf-8")).digest()
        return _b64.urlsafe_b64encode(digest)
    # 演示用随机密钥：进程内有效
    if not getattr(_load_or_create_key, "_mem_key", None):
        import secrets
        _load_or_create_key._mem_key = base64.urlsafe_b64encode(secrets.token_bytes(32))
    return _load_or_create_key._mem_key  # type: ignore[attr-defined]


def _fernet_available() -> bool:
    try:
        from cryptography.fernet import Fernet  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def encrypt_str(plain: str) -> str:
    """明文 → 带前缀的密文。始终返回可入库的字符串。"""
    data = (plain or "").encode("utf-8")
    if _fernet_available():
        from cryptography.fernet import Fernet
        token = Fernet(_load_or_create_key()).encrypt(data).decode("ascii")
        return _PREFIX + token
    # 兜底：**非加密强度**，仅做混淆，避免明文落库；生产必须装 cryptography
    key = hashlib.sha256(_load_or_create_key()).digest()
    out = bytes(b ^ key[i % len(key)] for i, b in enumerate(data))
    return _FALLBACK_PREFIX + base64.b64encode(out).decode("ascii")


def decrypt_str(token: str) -> str:
    """密文 → 明文。无法识别/已损坏时抛 ValueError（不静默返回空）。"""
    token = token or ""
    if token.startswith(_PREFIX):
        if not _fernet_available():
            raise ValueError("密文由 Fernet 加密，但当前环境缺少 cryptography 库，无法解密")
        from cryptography.fernet import Fernet
        raw = Fernet(_load_or_create_key()).decrypt(token[len(_PREFIX):].encode("ascii"))
        return raw.decode("utf-8")
    if token.startswith(_FALLBACK_PREFIX):
        # 兜底对称（占位，非加密强度）
        data = base64.b64decode(token[len(_FALLBACK_PREFIX):].encode("ascii"))
        key = hashlib.sha256(_load_or_create_key()).digest()
        out = bytes(b ^ key[i % len(key)] for i, b in enumerate(data))
        return out.decode("utf-8", "replace")
    # 历史明文兼容：返回原文并由调用方决定是否提示重新加密
    return token


def is_encrypted(token: str) -> bool:
    return (token or "").startswith((_PREFIX, _FALLBACK_PREFIX))


def now_iso() -> str:
    from datetime import datetime
    return datetime.now().isoformat()
