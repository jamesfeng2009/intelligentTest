"""P2-3 统一配置中心框架。

分层优先级（页面与 docs 同步说明）：**环境变量 > DB 表（SystemSetting）> 内置默认**。
即：同名配置若已在环境变量中设置，运行时以环境变量为准；DB 仅作可视化管理与兜底。

三块能力（最小可用框架）：
1) 通用 SystemSetting 键值 CRUD（key 唯一，category 分组，enabled 开关）。
2) 模型配置：一组 LLM provider profile（名称/base_url/model/api_key/参数/启用），
   以 JSON 数组存于 SystemSetting 键 `llm.profiles`；附带"连接测试"——真实发一次
   轻量 /chat/completions 探测，无 key / 不通 / 超时都明确返回，不抛 500。
3) 浏览器/环境探测 GET /api/system-config/env-probe：chromedriver / playwright /
   chromium 可用性结构化返回，单项探测失败不影响其它项、不崩服务。
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..db import get_session
from ..models import SystemSetting
from .auth import get_current_user, require_role

router = APIRouter()

_PROFILES_KEY = "llm.profiles"

# 环境变量 > DB 的运行时解析表（key -> 环境变量名）
_ENV_PRIORITY = {
    "llm.api_key": "AI_TEST_LLM_API_KEY",
    "llm.base_url": "AI_TEST_LLM_BASE_URL",
    "llm.model": "AI_TEST_LLM_MODEL",
}


# ---------------- 通用 SystemSetting CRUD ----------------
def _get(db: Session, key: str) -> SystemSetting | None:
    return db.query(SystemSetting).filter(SystemSetting.key == key).first()


@router.get("/system-config/settings")
def list_settings(category: str | None = None, db: Session = Depends(get_session),
                  user: dict = Depends(require_role("system", "r"))):
    q = db.query(SystemSetting)
    if category:
        q = q.filter(SystemSetting.category == category)
    rows = q.order_by(SystemSetting.category, SystemSetting.key).all()
    out = []
    for r in rows:
        src = "db"
        env_name = _ENV_PRIORITY.get(r.key)
        if env_name and os.environ.get(env_name):
            src = "env"  # 环境变量优先于 DB
        out.append({
            "id": r.id, "key": r.key, "value": r.value, "category": r.category,
            "enabled": bool(r.enabled), "source": src, "env_name": env_name or "",
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        })
    return {"items": out, "priority": "env > db > default"}


@router.put("/system-config/settings")
def upsert_setting(body: dict, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("system", "w"))):
    key = str(body.get("key", "") or "").strip()
    if not key:
        raise HTTPException(422, "key 不能为空")
    row = _get(db, key)
    if row is None:
        row = SystemSetting(key=key)
        db.add(row)
    row.value = str(body.get("value", "") or "")
    row.category = str(body.get("category", "") or "")
    row.enabled = bool(body.get("enabled", True))
    db.commit()
    return {"id": row.id, "key": row.key, "value": row.value, "category": row.category,
            "enabled": bool(row.enabled)}


@router.delete("/system-config/settings/{key}")
def delete_setting(key: str, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("system", "w"))):
    row = _get(db, key)
    if row is None:
        raise HTTPException(404, "配置不存在")
    db.delete(row)
    db.commit()
    return {"deleted": key}


# ---------------- 模型配置 profiles（JSON 存于单键） ----------------
def _load_profiles(db: Session) -> list[dict]:
    row = _get(db, _PROFILES_KEY)
    if not row or not row.value:
        return []
    try:
        data = json.loads(row.value)
        return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


def _save_profiles(db: Session, profiles: list[dict]) -> None:
    row = _get(db, _PROFILES_KEY)
    if row is None:
        row = SystemSetting(key=_PROFILES_KEY, category="model")
        db.add(row)
    row.value = json.dumps(profiles, ensure_ascii=False)
    row.category = "model"
    row.enabled = True
    db.commit()


@router.get("/system-config/models")
def list_models(db: Session = Depends(get_session),
                user: dict = Depends(require_role("system", "r"))):
    profiles = _load_profiles(db)
    # 脱敏：永不回明文 api_key，只回遮罩
    out = []
    for p in profiles:
        k = p.get("api_key", "") or ""
        item = {kk: vv for kk, vv in p.items() if kk != "api_key"}
        item["api_key_masked"] = (k[:4] + "***" + k[-4:]) if len(k) >= 8 else ("***" if k else "")
        out.append(item)
    return {"items": out, "priority": "env > db > default"}


@router.put("/system-config/models")
def upsert_model(body: dict, db: Session = Depends(get_session),
                 user: dict = Depends(require_role("system", "w"))):
    name = str(body.get("name", "") or "").strip()
    if not name:
        raise HTTPException(422, "模型配置名称不能为空")
    prof = {
        "name": name,
        "base_url": str(body.get("base_url", "") or "").strip().rstrip("/"),
        "model": str(body.get("model", "") or "").strip(),
        "api_key": str(body.get("api_key", "") or "").strip(),
        "params": body.get("params") or {},
        "enabled": bool(body.get("enabled", True)),
    }
    profiles = _load_profiles(db)
    for i, p in enumerate(profiles):
        if p.get("name") == name:
            # api_key 为空字符串表示不修改已有 key
            if not prof["api_key"]:
                prof["api_key"] = p.get("api_key", "")
            profiles[i] = prof
            break
    else:
        profiles.append(prof)
    _save_profiles(db, profiles)
    return {"saved": name, "count": len(profiles)}


@router.delete("/system-config/models/{name}")
def delete_model(name: str, db: Session = Depends(get_session),
                 user: dict = Depends(require_role("system", "w"))):
    profiles = _load_profiles(db)
    kept = [p for p in profiles if p.get("name") != name]
    if len(kept) == len(profiles):
        raise HTTPException(404, "模型配置不存在")
    _save_profiles(db, kept)
    return {"deleted": name, "count": len(kept)}


@router.post("/system-config/models/{name}/test")
def test_model(name: str, db: Session = Depends(get_session),
               user: dict = Depends(require_role("system", "r"))):
    """真实发一次轻量 /chat/completions 探测连接。失败不抛 500，返回结构化结果。"""
    prof = next((p for p in _load_profiles(db) if p.get("name") == name), None)
    if prof is None:
        raise HTTPException(404, "模型配置不存在")
    base = prof.get("base_url", "")
    key = prof.get("api_key", "")
    model = prof.get("model", "")
    if not base:
        return {"ok": False, "detail": "未配置 base_url", "latency_ms": 0}
    if not key:
        return {"ok": False, "detail": "未配置 api_key（请填写后再测）", "latency_ms": 0}
    if not model:
        return {"ok": False, "detail": "未配置 model 名", "latency_ms": 0}

    url = base.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    body = {"model": model, "max_tokens": 1,
            "messages": [{"role": "user", "content": "ping"}]}
    t0 = time.time()
    try:
        import requests  # 延迟导入
        resp = requests.post(url, headers=headers, json=body, timeout=8)
        dt = int((time.time() - t0) * 1000)
        ok = 200 <= resp.status_code < 300
        detail = f"HTTP {resp.status_code}" if ok else f"HTTP {resp.status_code}: {resp.text[:200]}"
        return {"ok": ok, "status": resp.status_code, "detail": detail, "latency_ms": dt}
    except Exception as e:  # noqa: BLE001  网络/超时/DNS 等都降级为结构化失败
        dt = int((time.time() - t0) * 1000)
        return {"ok": False, "status": 0, "detail": f"{type(e).__name__}: {e}", "latency_ms": dt}


# ---------------- 浏览器/环境探测 ----------------
def _probe_chromedriver() -> dict:
    path = shutil.which("chromedriver")
    if not path:
        return {"available": False, "path": "", "version": "未安装（PATH 中未找到 chromedriver）"}
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=3)
        ver = (out.stdout or out.stderr or "").strip().splitlines()[0]
        return {"available": True, "path": path, "version": ver or "chromedriver"}
    except Exception as e:  # noqa: BLE001
        return {"available": False, "path": path, "version": f"可执行但运行失败: {e}"}


def _probe_playwright() -> dict:
    spec = importlib.util.find_spec("playwright")
    if spec is None:
        return {"available": False, "chromium_installed": False, "detail": "未安装 playwright 包"}
    # 探测本地浏览器缓存目录（playwright install 下载位置）
    candidates = [
        Path.home() / "Library/Caches/ms-playwright",
        Path.home() / ".cache/ms-playwright",
    ]
    installed = any(c.exists() for c in candidates)
    return {"available": True, "chromium_installed": installed,
            "detail": "playwright 已安装；浏览器二进制" + ("已就绪" if installed else "未下载（运行 playwright install chromium）")}


def _probe_chromium() -> dict:
    names = ["chromium", "chromium-browser", "google-chrome", "google-chrome-stable"]
    for n in names:
        p = shutil.which(n)
        if p:
            return {"available": True, "path": p}
    mac_chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if Path(mac_chrome).exists():
        return {"available": True, "path": mac_chrome}
    return {"available": False, "path": "", "detail": "未找到 chromium / chrome 可执行文件"}


@router.get("/system-config/env-probe")
def env_probe(user: dict = Depends(require_role("system", "r"))):
    """浏览器/运行环境探测：单项失败不影响整体，永不 500。"""
    out: dict = {}
    for label, fn in (("chromedriver", _probe_chromedriver),
                      ("playwright", _probe_playwright),
                      ("chromium", _probe_chromium)):
        try:
            out[label] = fn()
        except Exception as e:  # noqa: BLE001
            out[label] = {"available": False, "detail": f"探测异常: {e}"}
    return out
