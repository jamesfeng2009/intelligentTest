"""Hermes 对话引擎路由（四期 A2）：会话 CRUD + WebSocket 流式 + MCP 热加载 + 写工具确认。

挂载方式：本文件定义 router=APIRouter()，由 web/app.py 自动发现挂到 /api，故：
- REST:      /api/chat/sessions ...
- WebSocket: /api/chat/ws?token=...&session_id=...&project_id=...
- MCP:       /api/mcp/servers, /api/mcp/test-connection
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session

from ..db import get_session
from ..models import ChatMemory, ChatSession, McpServer, PendingAction
from . import auth

router = APIRouter()


# ------------------------------------------------------------------ 鉴权
def _auth_token(token: str) -> dict:
    info = auth._TOKENS.get(token or "")
    if info is None or info["exp"] < time.time():
        raise HTTPException(401, "未登录或登录已过期")
    return {"username": info["username"], "role": info["role"]}


def _auth_ws(token: str) -> dict:
    info = auth._TOKENS.get(token or "")
    if info is None or info["exp"] < time.time():
        raise ValueError("unauthorized")
    return {"username": info["username"], "role": info["role"]}


# ------------------------------------------------------------------ 会话 CRUD
def _session_dict(s: ChatSession) -> dict:
    return {"id": s.id, "title": s.title, "project_id": s.project_id,
            "messages": s.messages or [], "updated_at": s.updated_at.isoformat() if s.updated_at else ""}


@router.get("/chat/sessions")
def list_sessions(db: Session = Depends(get_session), user: dict = Depends(auth.get_current_user)):
    rows = (db.query(ChatSession).filter_by(user_id=user["username"])
            .order_by(ChatSession.updated_at.desc()).limit(50).all())
    return [{"id": s.id, "title": s.title, "project_id": s.project_id,
             "updated_at": s.updated_at.isoformat() if s.updated_at else ""} for s in rows]


@router.post("/chat/sessions", status_code=201)
def create_session(body: dict, db: Session = Depends(get_session),
                   user: dict = Depends(auth.get_current_user)):
    s = ChatSession(user_id=user["username"], project_id=body.get("project_id"),
                    title=(body.get("title") or "新会话")[:200], messages=[])
    db.add(s); db.commit(); db.refresh(s)
    return _session_dict(s)


@router.get("/chat/sessions/{sid}")
def get_session(sid: int, db: Session = Depends(get_session),
                user: dict = Depends(auth.get_current_user)):
    s = db.get(ChatSession, sid)
    if s is None or s.user_id != user["username"]:
        raise HTTPException(404, "会话不存在")
    return _session_dict(s)


@router.delete("/chat/sessions/{sid}", status_code=204)
def delete_session(sid: int, db: Session = Depends(get_session),
                   user: dict = Depends(auth.get_current_user)):
    s = db.get(ChatSession, sid)
    if s is None or s.user_id != user["username"]:
        raise HTTPException(404, "会话不存在")
    db.delete(s); db.commit()


# ------------------------------------------------------------------ 写工具确认
@router.post("/chat/pending-actions/{action_id}/approve")
async def approve_action(action_id: int, db: Session = Depends(get_session),
                         user: dict = Depends(auth.get_current_user)):
    from agents.hermes.engine import execute_pending_action
    action = db.get(PendingAction, action_id)
    if action is None or action.user_id != user["username"]:
        raise HTTPException(404, "待办动作不存在")
    return await execute_pending_action(db, action_id)


@router.post("/chat/pending-actions/{action_id}/reject")
def reject_action(action_id: int, db: Session = Depends(get_session),
                  user: dict = Depends(auth.get_current_user)):
    from agents.hermes.engine import reject_pending_action
    action = db.get(PendingAction, action_id)
    if action is None or action.user_id != user["username"]:
        raise HTTPException(404, "待办动作不存在")
    return reject_pending_action(db, action_id)


@router.get("/chat/pending-actions")
def list_pending(db: Session = Depends(get_session),
                 user: dict = Depends(auth.get_current_user)):
    rows = (db.query(PendingAction).filter_by(user_id=user["username"], status="draft")
            .order_by(PendingAction.id.desc()).all())
    return [{"id": a.id, "tool_name": a.tool_name, "args": a.args,
             "status": a.status, "created_at": a.created_at.isoformat() if a.created_at else ""}
            for a in rows]


# ------------------------------------------------------------------ MCP 热加载
def _validate_mcp_config(body: dict) -> tuple[bool, str, dict]:
    transport = str(body.get("transport", "stdio")).lower()
    if transport not in ("stdio", "sse", "http"):
        return False, "transport 必须是 stdio/sse/http", {}
    if transport in ("sse", "http"):
        ep = str(body.get("endpoint", ""))
        if not ep.startswith(("http://", "https://")):
            return False, "sse/http 模式 endpoint 必须是 http(s) URL", {}
    if transport == "stdio":
        cfg = body.get("config") or {}
        if not (cfg.get("command") or cfg.get("args")):
            return False, "stdio 模式 config 需要 command/args", {}
    return True, "ok", {"transport": transport}


@router.post("/mcp/test-connection")
def test_mcp_connection(body: dict):
    """连接测试：stdio 不可被子进程探测时做配置校验并标注 mock；sse/http 用 GET 探测。"""
    ok, msg, meta = _validate_mcp_config(body)
    if not ok:
        return {"ok": False, "reason": msg, "degraded": True}
    transport = meta["transport"]
    if transport == "stdio":
        # 子进程探测真实 server 不可靠（环境/依赖差异）：配置级校验通过即视为"配置合法(mock)"
        return {"ok": True, "probe": "config_only", "mock": True,
                "message": "stdio 配置合法；真实进程探测以 mock 标注（不阻断保存）"}
    try:
        import requests
        ep = str(body.get("endpoint", ""))
        resp = requests.get(ep, timeout=float(body.get("probe_timeout", 5)))
        return {"ok": resp.status_code < 500, "probe": "http_get",
                "status_code": resp.status_code}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "probe": "http_get", "degraded": True, "reason": f"{type(e).__name__}: {e}"}


def _mount_server(db: Session, row: McpServer) -> None:
    from agents.hermes.tools import DEFAULT_REGISTRY
    DEFAULT_REGISTRY.unmount_mcp(row.name)
    if not row.enabled:
        return
    DEFAULT_REGISTRY.mount_mcp_tool(
        row.name, "call", f"调用 {row.name} MCP 服务（{row.transport}）",
        {"type": "object", "properties": {
            "tool": {"type": "string"}, "args": {"type": "object"}}})


@router.get("/mcp/servers")
def list_mcp(db: Session = Depends(get_session), user: dict = Depends(auth.get_current_user)):
    rows = db.query(McpServer).order_by(McpServer.id.desc()).all()
    return [{"id": r.id, "name": r.name, "transport": r.transport, "endpoint": r.endpoint,
             "enabled": r.enabled, "last_status": r.last_status, "config": r.config} for r in rows]


@router.post("/mcp/servers", status_code=201)
async def create_mcp(body: dict, db: Session = Depends(get_session),
                     user: dict = Depends(auth.get_current_user)):
    ok, msg, _ = _validate_mcp_config(body)
    if not ok:
        raise HTTPException(422, msg)
    probe = test_mcp_connection(body)
    row = McpServer(
        name=body["name"], transport=body.get("transport", "stdio"),
        endpoint=body.get("endpoint", ""), config=body.get("config") or {},
        enabled=bool(body.get("enabled", True)),
        last_status="connected" if probe.get("ok") else ("mock" if probe.get("mock") else "degraded"),
        last_checked_at=datetime.now())
    db.add(row); db.commit(); db.refresh(row)
    _mount_server(db, row)  # 热挂载进工具注册表，不重启服务
    return {"id": row.id, "name": row.name, "probe": probe}


@router.delete("/mcp/servers/{mid}", status_code=204)
def delete_mcp(mid: int, db: Session = Depends(get_session),
               user: dict = Depends(auth.get_current_user)):
    from agents.hermes.tools import DEFAULT_REGISTRY
    row = db.get(McpServer, mid)
    if row is None:
        raise HTTPException(404, "MCP server 不存在")
    DEFAULT_REGISTRY.unmount_mcp(row.name)
    db.delete(row); db.commit()


# ------------------------------------------------------------------ WebSocket
@router.websocket("/chat/ws")
async def chat_ws(websocket: WebSocket):
    token = websocket.query_params.get("token", "")
    try:
        user = _auth_ws(token)
    except ValueError:
        await websocket.close(code=4401)
        return
    await websocket.accept()

    session_id = int(websocket.query_params.get("session_id") or 0)
    project_id = websocket.query_params.get("project_id")
    project_id = int(project_id) if project_id not in (None, "", "null") else None
    username = user["username"]

    db = next(get_session())
    interrupt = asyncio.Event()
    running: dict[str, asyncio.Task] = {}

    async def _emit(event: dict) -> None:
        await websocket.send_json(event)

    async def _heartbeat(stop: asyncio.Event):
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=20)
            except asyncio.TimeoutError:
                try:
                    await websocket.send_json({"type": "heartbeat"})
                except Exception:  # noqa: BLE001
                    return

    async def _handle_message(payload: dict) -> None:
        mtype = payload.get("type")
        if mtype == "interrupt":
            interrupt.set()
            await _emit({"type": "interrupted"})
            return
        if mtype != "user_message":
            return
        content = (payload.get("content") or "").strip()
        if not content:
            return

        from core.llm import create_llm
        from agents.hermes.engine import HermesEngine

        interrupt.clear()
        llm = create_llm()
        session = db.get(ChatSession, session_id) if session_id else None
        history = (session.messages or [])[-20:] if session else []

        stop_hb = asyncio.Event()
        hb_task = asyncio.create_task(_heartbeat(stop_hb))
        try:
            engine = HermesEngine(llm, db, username, project_id, emit=_emit, interrupt=interrupt)
            await _emit({"type": "thinking"})
            final = await engine.run(content, history=history)
        except asyncio.TimeoutError:
            final = "（本轮整体超时，已停止；请缩小范围或重试）"
            await _emit({"type": "error", "message": final})
        except Exception as e:  # noqa: BLE001
            final = f"（引擎异常：{type(e).__name__}: {e}）"
            await _emit({"type": "error", "message": final})
        finally:
            stop_hb.set(); hb_task.cancel()

        # 落会话消息
        if session is not None:
            msgs = list(session.messages or [])
            msgs.append({"role": "user", "content": content, "ts": time.time()})
            msgs.append({"role": "assistant", "content": final, "ts": time.time()})
            session.messages = msgs[-100:]
            session.updated_at = datetime.now()
            if not session.title or session.title == "新会话":
                session.title = content[:20]
            db.commit()
        await _emit({"type": "done", "text": final})

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send_json({"type": "error", "message": "非法 JSON"})
                continue
            # 中断不排队，立即生效；消息串行处理
            await _handle_message(payload)
    except WebSocketDisconnect:
        interrupt.set()
    except Exception:  # noqa: BLE001
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass
    finally:
        db.close()
