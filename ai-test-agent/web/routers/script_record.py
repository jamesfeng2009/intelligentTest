"""六期：UI 脚本录制向导 / 导入 / 自动体检 / 浏览器回放沙箱 / 实时日志 /
AI 精装修 / 双轨沉淀 / 历史对比 / 定时与登录态托管。

挂载：本文件定义 router=APIRouter()，由 web/app.py 自动发现挂到 /api。
依赖既有契约：
  - web/uiengine.normalize_codegen_to_steps  （P1-2 双轨沉淀）
  - web/script_sandbox 白名单思路            （P0-4 复用 env 白名单 / RSS 看门狗）
  - web/playwright_runner                     （P0-4 双通道回放）
  - web/script_checkup                        （P0-3 纯静态体检）
  - web/storage_crypto                        （P1-4 登录态加解密）
  - web/routers/rootcause.rule_based_rootcause（P1-3 失败根因）
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from datetime import datetime

from fastapi import APIRouter, Body, Depends, HTTPException, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session

from .. import models as m
from ..db import SessionLocal, get_session
from .. import uiengine
from .. import script_checkup
from .. import storage_crypto
from .. import api_assets
from ..api_assets import accessible_project_ids, can_access_project, get_owned, require_project
from ..playwright_runner import run_script
from . import auth

router = APIRouter()

MAX_UPLOAD_BYTES = 2 * 1024 * 1024  # 上传 ≤ 2MB
ALLOWED_LANG = {"python", "javascript", "typescript"}
_LANG_EXT = {"python": "py", "javascript": "js", "typescript": "ts"}
_TARGET_MAP = {"python": "python", "javascript": "js", "typescript": "ts"}


# ---------------------------------------------------------------- 鉴权（WS 同 chat）
def _auth_ws(token: str) -> dict:
    info = auth._TOKENS.get(token or "")
    if info is None or info["exp"] < time.time():
        raise ValueError("unauthorized")
    return {"username": info["username"], "role": info["role"]}


# ---------------------------------------------------------------- 序列化
def _script_dict(s: m.UiScript) -> dict:
    return {
        "id": s.id, "project_id": s.project_id, "name": s.name,
        "language": s.language, "framework": s.framework,
        "start_url": s.start_url or "", "locator_count": s.locator_count,
        "device_emulation": s.device_emulation or "",
        "save_storage_state": bool(s.save_storage_state),
        "health_status": s.health_status, "content_hash": s.content_hash,
        "version": s.version, "created_by": s.created_by or "",
        "checkup": s.checkup or [],
        "checkup_score": (s.checkup or [{}])[-1].get("score") if isinstance(s.checkup, list) and s.checkup and isinstance(s.checkup[-1], dict) else None,
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
    }


def _run_dict(r: m.UiScriptRun) -> dict:
    return {
        "id": r.id, "script_id": r.script_id, "version": r.version,
        "engine": r.engine, "browser": r.browser, "headless": bool(r.headless),
        "executor_type": r.executor_type, "status": r.status,
        "exit_code": r.exit_code, "logs": (r.logs or "").splitlines() if r.logs else [],
        "failed_line": r.failed_line, "artifacts": r.artifacts or {},
        "duration_ms": r.duration_ms, "trigger_type": r.trigger_type,
        "trigger_by": r.trigger_by or "",
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


# ================================================================ P0-1 codegen 命令
@router.post("/scripts/gen-codegen-cmd")
def gen_codegen_cmd(body: dict = Body(...),
                    user: dict = Depends(auth.require_role("task", "w"))):
    """只拼 playwright codegen 命令字符串并展示，绝不执行系统命令。"""
    start_url = str(body.get("start_url") or "").strip()
    language = str(body.get("language") or "python").strip().lower()
    browser = str(body.get("browser") or "chromium").strip().lower()
    device = str(body.get("device") or "").strip()
    viewport = body.get("viewport") or "1280,720"
    save_storage = bool(body.get("save_storage"))

    if language not in ALLOWED_LANG:
        raise HTTPException(400, f"language 必须是 {sorted(ALLOWED_LANG)} 之一")
    if browser not in ("chromium", "firefox", "webkit"):
        raise HTTPException(400, "browser 必须是 chromium/firefox/webkit")
    if not start_url:
        raise HTTPException(400, "start_url 必填")

    ext = _LANG_EXT[language]
    out_name = f"recorded_script.{ext}"
    parts = ["playwright", "codegen"]
    parts += ["--target", _TARGET_MAP[language]]
    parts += ["--output", out_name]
    parts += ["--browser", browser]
    parts += ["--ignore-https-errors"]
    if device:
        parts += [f'--device="{device}"']
    else:
        parts += [f"--viewport-size={viewport}"]
    if save_storage:
        parts += ["--save-storage=storageState.json"]
    parts.append(start_url)

    cmd = " ".join(parts)
    return {
        "command": cmd,
        "output_file": out_name,
        "note": ("本机安装 Node 后执行该命令即可录制；录制完成把脚本粘贴到「导入」。"
                 "本平台只生成命令，不执行任何系统命令。"),
        "prerequisite": "npx playwright@latest install && npx playwright@latest codegen ...",
    }


# ================================================================ P0-2 导入（幂等 + 版本）
_URL_RE = re.compile(r"""page\.goto\(\s*['"](?P<u>https?://[^'"]+)['"]|goto\(\s*['"](?P<u2>https?://[^'"]+)['"]""")


def _detect_start_url(code: str) -> str:
    m = _URL_RE.search(code or "")
    if not m:
        return ""
    return (m.group("u") or m.group("u2") or "").strip()


def _count_locators(code: str) -> int:
    return len(script_checkup._LOCATOR_COUNT_RE.findall(code or ""))


def _normalize_script(code: str, language: str) -> str:
    """归一化：headless=False → 无头回放；硬编码本机路径参数化。

    注意：替换串不得带行尾内联注释（会把本行后续的 `)`/`,` 注释掉，破坏语法）。
    """
    out = code or ""
    # 录制脚本常以 headless=False 打开浏览器，回放改为无头（CI 友好）
    out = re.sub(r"headless\s*=\s*False", "headless=True", out)
    out = re.sub(r"headless\s*:\s*false", "headless: true", out)
    # 硬编码本机绝对路径 → 占位（避免把开发机路径带进脚本库）
    out = re.sub(r"""['"](?:/(?:Users|home|tmp|var|private|root)/[^'"]+|[A-Za-z]:\\\\[^'"]+)['"]""",
                 '"<parameterized-path>"', out)
    return out


def _hash_content(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


@router.post("/scripts/import", status_code=201)
def import_script(body: dict = Body(...), db: Session = Depends(get_session),
                  user: dict = Depends(auth.require_role("task", "w"))):
    project_id = api_assets.body_int(body, "project_id")
    require_project(db, project_id, write=True, user=user)
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "脚本名称必填")
    language = str(body.get("language") or "python").strip().lower()
    if language not in ALLOWED_LANG:
        raise HTTPException(400, f"language 必须是 {sorted(ALLOWED_LANG)} 之一")

    content = str(body.get("content") or "")
    if not content.strip():
        raise HTTPException(400, "脚本内容为空（content）")
    if len(content.encode("utf-8")) > MAX_UPLOAD_BYTES:
        raise HTTPException(400, f"脚本超过 {MAX_UPLOAD_BYTES//1024}KB 上限")

    content_hash = _hash_content(content)

    # 幂等：同项目同内容 hash 已存在 → 直接返回已有 id，不重建
    dup = (db.query(m.UiScript)
           .filter_by(project_id=project_id, content_hash=content_hash).first())
    if dup is not None:
        return {"id": dup.id, "duplicated": True, "version": dup.version,
                "name": dup.name, "locator_count": dup.locator_count}

    start_url = _detect_start_url(content)
    normalized = _normalize_script(content, language)
    loc_count = _count_locators(content)

    # 同名脚本重新导入（内容已变）→ 版本 +1，不覆盖旧版（旧版留在历史）
    existing = (db.query(m.UiScript)
                .filter_by(project_id=project_id, name=name).first())
    if existing is not None:
        existing.raw_content = content
        existing.normalized_content = normalized
        existing.content_hash = content_hash
        existing.language = language
        existing.start_url = existing.start_url or start_url
        existing.locator_count = loc_count
        existing.version = (existing.version or 1) + 1
        existing.checkup = []
        existing.health_status = "unknown"
        existing.updated_at = datetime.now()
        db.commit()
        db.refresh(existing)
        return {"id": existing.id, "duplicated": False, "version": existing.version,
                "name": existing.name, "locator_count": loc_count, "new_version": True}

    s = m.UiScript(
        project_id=project_id, name=name, language=language, framework="playwright",
        start_url=start_url, raw_content=content, normalized_content=normalized,
        locator_count=loc_count, save_storage_state=bool(body.get("save_storage")),
        device_emulation=str(body.get("device") or ""),
        content_hash=content_hash, version=1,
        created_by=user.get("username", ""), checkup=[], health_status="unknown",
    )
    db.add(s)
    db.commit()
    db.refresh(s)
    return {"id": s.id, "duplicated": False, "version": s.version,
            "name": s.name, "locator_count": loc_count}


# ================================================================ 列表 / 详情 / 体检
@router.get("/scripts")
def list_scripts(project_id: int | None = None, db: Session = Depends(get_session),
                 user: dict = Depends(auth.require_role("task", "r"))):
    if project_id is not None:
        require_project(db, project_id, user=user)
        q = db.query(m.UiScript).filter_by(project_id=project_id)
    else:
        allowed = accessible_project_ids(db, user)
        q = db.query(m.UiScript).filter(m.UiScript.project_id.in_(allowed or [-1]))
    q = q.order_by(m.UiScript.id.desc())
    return [_script_dict(s) for s in q.limit(300).all()]


@router.get("/scripts/{script_id}")
def get_script(script_id: int, db: Session = Depends(get_session),
               user: dict = Depends(auth.require_role("task", "r"))):
    s = get_owned(db, m.UiScript, script_id, label="脚本", user=user)
    d = _script_dict(s)
    d["raw_content"] = s.raw_content
    d["normalized_content"] = s.normalized_content
    return d


@router.post("/scripts/{script_id}/checkup")
def run_checkup(script_id: int, db: Session = Depends(get_session),
                user: dict = Depends(auth.require_role("task", "w"))):
    s = get_owned(db, m.UiScript, script_id, label="脚本", write=True, user=user)
    rep = script_checkup.checkup_script(s.normalized_content or s.raw_content, s.language)
    # 存最近一次体检（含 score）
    s.checkup = [rep]
    s.health_status = "healthy" if rep["score"] >= 80 else ("warn" if rep["score"] >= 50 else "risky")
    s.updated_at = datetime.now()
    db.commit()
    return {"id": s.id, "score": rep["score"], "summary": rep["summary"],
            "issues": rep["issues"], "locator_count": rep["locator_count"]}


# ================================================================ P0-4/P0-5 回放 + 实时日志
_RUN_HUB: dict[str, dict] = {}
_HUB_LOCK = threading.Lock()


def _hub_key(run_id: int | str) -> str:
    # 旧式整数 key 与新 UUID stream key 隔离，防止 SQLite 自增 ID 复用串流。
    return run_id if isinstance(run_id, str) and run_id else f"legacy:{run_id}"


def _hub_append(run_id: int | str, line: str) -> None:
    key = _hub_key(run_id)
    with _HUB_LOCK:
        e = _RUN_HUB.setdefault(key, {"lines": [], "done": False, "final": None})
        e["lines"].append(line)


def _hub_mark_done(run_id: int | str, final: dict) -> None:
    key = _hub_key(run_id)
    with _HUB_LOCK:
        e = _RUN_HUB.setdefault(key, {"lines": [], "done": False, "final": None})
        e["done"] = True
        e["final"] = final


def _resolve_storage_tmp(db: Session, storage_state_id: int | None) -> str | None:
    """把加密的登录态解密到临时文件，返回路径；用完由调用方删除。"""
    if not storage_state_id:
        return None
    ss = db.get(m.UiStorageState, int(storage_state_id))
    if ss is None:
        return None
    try:
        plain = storage_crypto.decrypt_str(ss.encrypted_content)
    except Exception:  # noqa: BLE001
        return None
    fd, path = tempfile.mkstemp(suffix=".json", prefix="ss_")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(plain)
    return path


def _background_run(run_id: int, script_id: int, headless: bool,
                    storage_state_id: int | None, trigger_by: str) -> None:
    """后台线程：回放脚本并落 UiScriptRun 终态；日志实时进 hub。"""
    db = SessionLocal()
    ss_path = None
    try:
        run = db.get(m.UiScriptRun, run_id)
        script = db.get(m.UiScript, script_id)
        stream_key = run.stream_key if run is not None else ""
        if script is None or run is None:
            _hub_mark_done(stream_key or run_id, {"status": "error", "error": "run/script 不存在"})
            return
        code = script.normalized_content or script.raw_content
        ss_path = _resolve_storage_tmp(db, storage_state_id)
        try:
            result = run_script(
                code=code, language=script.language, base_url=script.start_url or "",
                headless=headless, timeout=int(os.environ.get("AI_TEST_SCRIPT_TIMEOUT", "120")),
                storage_state_path=ss_path,
                on_log=lambda line: _hub_append(stream_key or run_id, line),
            )
        except Exception as e:  # noqa: BLE001
            result = {"status": "error", "exit_code": 1, "logs": [f"runner 异常: {e}"],
                      "failed_line": None, "artifacts": {}, "duration_ms": 0,
                      "channel": "", "skip_reason": str(e)}

        run.status = result["status"]
        run.exit_code = result.get("exit_code")
        run.logs = "\n".join(result.get("logs") or [])
        run.failed_line = result.get("failed_line")
        run.artifacts = result.get("artifacts") or {}
        run.duration_ms = result.get("duration_ms") or 0
        run.executor_type = result.get("channel") or "local"
        run.finished_at = datetime.now()
        db.commit()

        final = {**result, "run_id": run_id, "script_id": script_id,
                 "version": script.version}
        _hub_mark_done(stream_key or run_id, final)
    finally:
        # 登录态临时文件用完即删
        if ss_path:
            try:
                os.unlink(ss_path)
            except OSError:
                pass
        db.close()


@router.post("/scripts/{script_id}/run")
def run_script_endpoint(script_id: int, body: dict = Body(default={}),
                        db: Session = Depends(get_session),
                        user: dict = Depends(auth.require_role("task", "w"))):
    """触发回放：立即返回 run_id，后台执行；前端用 WS / 轮询取实时日志与终态。"""
    s = get_owned(db, m.UiScript, script_id, label="脚本", write=True, user=user)
    storage_state_id = body.get("storage_state_id") or None
    if storage_state_id:
        get_owned(db, m.UiStorageState, int(storage_state_id), s.project_id,
                  "登录态", write=True, user=user)
    headless = bool(body.get("headless", True))
    trigger_type = str(body.get("trigger_type") or "manual")
    run = m.UiScriptRun(
        script_id=script_id, stream_key=__import__("uuid").uuid4().hex,
        version=s.version, engine="playwright",
        browser=str(body.get("browser") or "chromium"), headless=headless,
        executor_type="local", status="running",
        trigger_type=trigger_type,
        trigger_by=user.get("username", "") if isinstance(user, dict) else "schedule",
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    t = threading.Thread(
        target=_background_run,
        args=(run.id, script_id, headless, storage_state_id,
              user.get("username", "") if isinstance(user, dict) else "schedule"),
        daemon=True,
    )
    t.start()
    return {"run_id": run.id, "status": "running", "script_id": script_id,
            "stream": f"/api/script-runs/{run.id}/stream?token=..."}


@router.get("/script-runs/{run_id}")
def get_run(run_id: int, db: Session = Depends(get_session),
            user: dict = Depends(auth.require_role("task", "r"))):
    r = db.get(m.UiScriptRun, run_id)
    if r is None:
        raise HTTPException(404, "运行记录不存在")
    get_owned(db, m.UiScript, r.script_id, label="脚本", user=user)
    return _run_dict(r)


@router.websocket("/script-runs/{run_id}/stream")
async def stream_script_run(websocket: WebSocket):
    token = websocket.query_params.get("token", "")
    try:
        user = _auth_ws(token)
    except ValueError:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    try:
        run_id = api_assets.parse_int(websocket.path_params.get("run_id") or 0, "run_id", minimum=1)
    except HTTPException:
        await websocket.close(code=4400)
        return
    with SessionLocal() as db:
        run = db.get(m.UiScriptRun, run_id)
        script = db.get(m.UiScript, run.script_id) if run else None
        if script is None or not can_access_project(db, db.get(m.Project, script.project_id),
                                                   user, write=False):
            await websocket.close(code=4404)
            return
        stream_key = run.stream_key or ""

    async def _hb(stop: asyncio.Event):
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=20)
            except asyncio.TimeoutError:
                try:
                    await websocket.send_json({"type": "heartbeat"})
                except Exception:  # noqa: BLE001
                    return

    stop_hb = asyncio.Event()
    hb = asyncio.create_task(_hb(stop_hb))
    seen = 0
    try:
        while True:
            if not stream_key:
                # 历史无 UUID 的运行不接入进程内 legacy hub，避免 ID 复用串日志；
                # 只从已授权的当前 DB 行读取终态。
                with SessionLocal() as db:
                    current = db.get(m.UiScriptRun, run_id)
                    final = _run_dict(current) if current else None
                    terminal = bool(current and current.status not in {"pending", "running"})
                if terminal:
                    await websocket.send_json({"type": "done", "final": final})
                    break
                await asyncio.sleep(0.5)
                continue
            with _HUB_LOCK:
                e = dict(_RUN_HUB.get(stream_key, {"lines": [], "done": False, "final": None}))
            lines = e["lines"]
            while seen < len(lines):
                await websocket.send_json({"type": "log", "line": lines[seen]})
                seen += 1
            if e["done"]:
                await websocket.send_json({"type": "done", "final": e["final"]})
                break
            await asyncio.sleep(0.3)
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass
    finally:
        stop_hb.set()
        hb.cancel()


# ================================================================ P1-3 历史 + 根因
@router.get("/scripts/{script_id}/runs")
def list_script_runs(script_id: int, db: Session = Depends(get_session),
                      user: dict = Depends(auth.require_role("task", "r"))):
    s = get_owned(db, m.UiScript, script_id, label="脚本", user=user)
    rows = (db.query(m.UiScriptRun).filter_by(script_id=script_id)
            .order_by(m.UiScriptRun.id.desc()).limit(100).all())
    return [_run_dict(r) for r in rows]


@router.get("/script-runs/{run_id}/rootcause")
def run_rootcause(run_id: int, db: Session = Depends(get_session),
                  user: dict = Depends(auth.require_role("task", "r"))):
    """失败运行 → 接 rootcause/selfheal 给根因建议。"""
    from .rootcause import rule_based_rootcause
    r = db.get(m.UiScriptRun, run_id)
    if r is None:
        raise HTTPException(404, "运行记录不存在")
    get_owned(db, m.UiScript, r.script_id, label="脚本", user=user)
    if r.status not in ("failed", "error"):
        return {"run_id": run_id, "status": r.status, "rootcause": None,
                "message": "该运行未失败，无需根因分析"}
    blob = r.logs or ""
    failures = [{"name": f"line:{r.failed_line}", "action": "script", "error": blob[-2000:]}]
    rc = rule_based_rootcause(failures)
    # selfheal 可自愈判定
    try:
        from agents.selfheal import is_self_healable, is_real_bug
        healable = is_self_healable(rc.get("classification", ""))
        real_bug = is_real_bug(rc.get("classification", ""))
    except Exception:  # noqa: BLE001
        healable = real_bug = False
    return {"run_id": run_id, "status": r.status, "rootcause": rc,
            "self_healable": bool(healable), "looks_like_real_bug": bool(real_bug)}


# ================================================================ P1-1 AI 精装修（本版 mock）
@router.post("/scripts/{script_id}/renovate")
def renovate_script(script_id: int, body: dict = Body(default={}),
                    db: Session = Depends(get_session),
                    user: dict = Depends(auth.require_role("task", "w"))):
    """输入 raw + 体检报告，输出修复后脚本 + 结构化 diff（本版为确定性 mock）。
    不静默覆盖：前端 diff 预览确认后才另存新 version。"""
    s = get_owned(db, m.UiScript, script_id, label="脚本", write=True, user=user)
    src = s.normalized_content or s.raw_content
    rep = script_checkup.checkup_script(src, s.language)

    lines = src.splitlines()
    diff: list[dict] = []
    new_lines = list(lines)

    # 确定性 mock 修复：对 missing_wait 的 goto/click 行，其后插入一行等待
    for it in rep["issues"]:
        if it["kind"] == "missing_wait" and it.get("auto_fixable"):
            ln = int(it["line"]) - 1
            if 0 <= ln < len(new_lines):
                if s.language in ("javascript", "typescript"):
                    fix = "await page.waitForLoadState('networkidle').catch(()=>{});"
                else:
                    fix = "page.wait_for_load_state('networkidle')  # auto: 补等待"
                new_lines.insert(ln + 1, fix)
                diff.append({"line": it["line"], "kind": it["kind"],
                             "old": lines[ln], "new": fix,
                             "reason": it["message"], "severity": it["severity"]})
        elif it["kind"] in ("bare_role", "empty_text", "generic_css") and it.get("auto_fixable"):
            ln = int(it["line"]) - 1
            old = lines[ln] if 0 <= ln < len(lines) else ""
            diff.append({"line": it["line"], "kind": it["kind"], "old": old, "new": "",
                         "reason": it["message"], "severity": it["severity"],
                         "suggestion": it["suggestion"]})

    proposed = "\n".join(new_lines)
    return {
        "script_id": s.id, "version": s.version, "mock": True,
        "proposed_content": proposed,
        "diff": diff,
        "checkup_before": {"score": rep["score"], "summary": rep["summary"]},
        "message": "本版为确定性 mock 精装修；前端 diff 预览确认后调用 confirm 另存新 version",
    }


@router.post("/scripts/{script_id}/renovate-confirm", status_code=201)
def renovate_confirm(script_id: int, body: dict = Body(...),
                     db: Session = Depends(get_session),
                     user: dict = Depends(auth.require_role("task", "w"))):
    """确认精装修：把 proposed_content 存为新 version（不覆盖旧版）。"""
    s = get_owned(db, m.UiScript, script_id, label="脚本", write=True, user=user)
    proposed = str(body.get("proposed_content") or "")
    if not proposed.strip():
        raise HTTPException(400, "proposed_content 为空")
    s.normalized_content = proposed
    s.raw_content = proposed
    s.content_hash = _hash_content(proposed)
    s.version = (s.version or 1) + 1
    s.checkup = []
    s.health_status = "unknown"
    s.updated_at = datetime.now()
    db.commit()
    db.refresh(s)
    return {"id": s.id, "version": s.version, "renovated": True}


# ================================================================ P1-2 双轨沉淀
def _locator_hash(lt: str, lv: str) -> str:
    return hashlib.sha1(f"{lt}::{lv}".encode("utf-8")).hexdigest()[:16]


@router.post("/scripts/{script_id}/convert-to-case", status_code=201)
def convert_to_case(script_id: int, body: dict = Body(default={}),
                    db: Session = Depends(get_session),
                    user: dict = Depends(auth.require_role("task", "w"))):
    """normalize_codegen_to_steps → ui_cases；定位器去重沉淀进 ui_elements（按 start_url 归类）。"""
    s = get_owned(db, m.UiScript, script_id, label="脚本", write=True, user=user)
    steps = uiengine.normalize_codegen_to_steps(s.normalized_content or s.raw_content)
    if not steps:
        raise HTTPException(400, "未能从脚本识别出可执行步骤")

    # 按 start_url 归类到 UiPage（没有就建一个）
    page_id = 0
    if s.start_url:
        page = db.query(m.UiPage).filter_by(project_id=s.project_id, url=s.start_url).first()
        if page is None:
            page = m.UiPage(project_id=s.project_id, name=s.start_url.split("/")[-1] or "录制页",
                            url=s.start_url)
            db.add(page)
            db.flush()
        page_id = page.id

    # 定位器去重沉淀：同 (project_id, locator_type, locator_value) 关联不重建
    touched: set[int] = set()
    for st in steps:
        tgt = st.get("target") or {}
        lt = tgt.get("locator_type") or "css"
        lv = tgt.get("locator_value") or ""
        if not lv or lt == "url":
            continue
        el = (db.query(m.UiElement)
              .filter_by(project_id=s.project_id, locator_type=lt, locator_value=lv).first())
        if el is None:
            el = m.UiElement(project_id=s.project_id, page_id=page_id,
                             name=f"{lt}:{lv[:40]}", element_type="custom",
                             locator_type=lt, locator_value=lv)
            db.add(el)
            db.flush()
        tgt["element_id"] = el.id
        touched.add(el.id)

    case = m.UiCase(
        project_id=s.project_id,
        name=f"[脚本#{s.id}] {s.name}",
        description="由脚本录制双轨沉淀生成",
        engine="playwright", browser="chromium",
        steps=steps, variables={}, status="draft",
        tags=["recorded", "from_script"], created_by=user.get("username", ""),
    )
    db.add(case)
    db.flush()

    # 回填 ref_count：扫描本项目所有 ui_cases.steps 引用的 element_id
    counts: dict[int, int] = {}
    for c in db.query(m.UiCase).filter_by(project_id=s.project_id).all():
        for step in (c.steps or []):
            if isinstance(step, dict):
                eid = (step.get("target") or {}).get("element_id")
                if isinstance(eid, int):
                    counts[eid] = counts.get(eid, 0) + 1
    for eid in touched:
        el = db.get(m.UiElement, eid)
        if el is not None:
            el.ref_count = counts.get(eid, 0)
    db.commit()
    db.refresh(case)

    return {"case_id": case.id, "steps": len(steps),
            "elements_sunk": len(touched), "page_id": page_id}


# ================================================================ P1-4 登录态托管（加密）
def _storage_state_dict(x: m.UiStorageState) -> dict:
    return {"id": x.id, "project_id": x.project_id, "name": x.name,
            "filename": x.filename or "", "created_at": x.created_at.isoformat() if x.created_at else None}


@router.get("/storage-states")
def list_storage_states(project_id: int | None = None, db: Session = Depends(get_session),
                        user: dict = Depends(auth.require_role("task", "r"))):
    if project_id is not None:
        require_project(db, project_id, user=user)
        q = db.query(m.UiStorageState).filter_by(project_id=project_id)
    else:
        allowed = accessible_project_ids(db, user)
        q = db.query(m.UiStorageState).filter(m.UiStorageState.project_id.in_(allowed or [-1]))
    q = q.order_by(m.UiStorageState.id.desc())
    return [_storage_state_dict(x) for x in q.limit(200).all()]


@router.post("/storage-states", status_code=201)
def upload_storage_state(body: dict = Body(...), db: Session = Depends(get_session),
                         user: dict = Depends(auth.require_role("task", "w"))):
    project_id = api_assets.body_int(body, "project_id")
    require_project(db, project_id, write=True, user=user)
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "登录态名称必填")
    content = str(body.get("content") or "")
    if not content.strip():
        raise HTTPException(400, "content 为空（storage_state JSON 文本）")
    if len(content.encode("utf-8")) > MAX_UPLOAD_BYTES:
        raise HTTPException(400, f"登录态文件超过 {MAX_UPLOAD_BYTES//1024}KB 上限")
    enc = storage_crypto.encrypt_str(content)
    x = m.UiStorageState(project_id=project_id, name=name,
                         filename=str(body.get("filename") or f"{name}.json"),
                         encrypted_content=enc)
    db.add(x)
    db.commit()
    db.refresh(x)
    return _storage_state_dict(x)


@router.delete("/storage-states/{ss_id}", status_code=204)
def delete_storage_state(ss_id: int, db: Session = Depends(get_session),
                         user: dict = Depends(auth.require_role("task", "w"))):
    x = get_owned(db, m.UiStorageState, ss_id, label="登录态", write=True, user=user)
    db.delete(x)
    db.commit()
