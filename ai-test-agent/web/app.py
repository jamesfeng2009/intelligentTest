"""FastAPI 应用入口（T36）：REST API + 静态托管 + 产物存储路由。

启动：
    cd ai-test-agent && python -m uvicorn web.app:app --port 8000
"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import DataError, StatementError
from sqlalchemy.orm import Session

from .db import get_session, init_db
from .routers import auth  # 登录/鉴权函数直连；其余业务路由由下方自动发现挂载
from .storage import create_storage

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

app = FastAPI(
    title="AI 测试智能体平台",
    description="多 Agent + Harness 的智能测试平台：任务编排 / 黑盒 API·UI / 白盒分析 / 知识库 RAG / 评估体系 / CI 集成",
    version="0.7.0",
)

# CORS：默认仅放行本机同源/本地开发，生产跨域前端用 ALLOWED_ORIGINS 环境变量配置具体域名
# （如 ALLOWED_ORIGINS=https://test.example.com,https://admin.example.com）
_ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()] \
    or ["http://localhost:8000", "http://127.0.0.1:8000"]
app.add_middleware(
    CORSMiddleware, allow_origins=_ALLOWED_ORIGINS, allow_methods=["*"], allow_headers=["*"],
)
# GZip 压缩（≥500B 响应自动压缩；静态 JS/CSS/JSON 传输体积约减 60-70%）
app.add_middleware(GZipMiddleware, minimum_size=500)


@app.exception_handler(RequestValidationError)
async def _invalid_request(_request: Request, exc: RequestValidationError):
    # 路径/查询中的超大整数或非法 ID 是客户端输入错误，不能变成 500。
    errors = exc.errors()
    if any(x.get("type") in {"int_parsing", "int_type", "greater_than", "less_than"}
           for x in errors):
        return JSONResponse(status_code=400, content={"detail": "整数参数格式或范围非法"})
    return JSONResponse(status_code=422, content={"detail": errors})


@app.exception_handler(DataError)
@app.exception_handler(OverflowError)
async def _database_value_error(_request: Request, _exc: Exception):
    # 不让超大数字/非法类型在驱动绑定阶段以 500 泄露 SQL 或堆栈。
    return JSONResponse(status_code=400, content={"detail": "请求字段超出数据库允许范围"})


@app.exception_handler(StatementError)
async def _database_statement_error(_request: Request, exc: StatementError):
    if isinstance(exc.orig, (OverflowError, ValueError, TypeError)):
        return JSONResponse(status_code=400, content={"detail": "请求字段超出数据库允许范围"})
    raise exc


@app.on_event("startup")
def _startup() -> None:
    init_db()
    from . import queue

    queue.start_worker()
    from ci.runner import recover_interrupted_runs, start_recovery_monitor
    from .db import SessionLocal

    db = SessionLocal()
    try:
        # 新进程没有旧 worker；无 owner/旧心跳批次必须先收口，不能永久 queued/running。
        recover_interrupted_runs(db, startup=True)
    except Exception:  # noqa: BLE001  启动不能因单次回收失败而完全不可用，监控会继续重试
        import logging
        logging.getLogger("ai_test.ci").warning("ci startup recovery failed", exc_info=True)
        db.rollback()
    finally:
        db.close()
    start_recovery_monitor()


@app.get("/api/health")
def health():
    return {"ok": True, "service": "ai-test-agent", "version": "0.7.0"}


# 认证
@app.post("/api/auth/login")
def login(body: dict, db: Session = Depends(get_session)):
    info = auth.authenticate(str(body.get("username", "")), str(body.get("password", "")))
    if info is None:
        raise HTTPException(401, "用户名或密码错误")
    # P2-3：登录同时下发 refresh token（旧前端只用 info["token"] 仍完全兼容）
    raw_refresh, expires = auth.issue_refresh_token(db, info["username"])
    info["refresh_token"] = raw_refresh
    info["refresh_expires_at"] = expires.isoformat()
    return info


@app.post("/api/auth/refresh")
def refresh(body: dict, db: Session = Depends(get_session)):
    """P2-3：access 过期后用 refresh 换新 access（refresh 轮换，旧 refresh 重放被拒）。"""
    raw = str(body.get("refresh_token", "") or "")
    if not raw:
        raise HTTPException(401, "缺少 refresh_token")
    return auth.rotate_refresh_token(db, raw)


@app.get("/api/auth/me")
def me(user: dict = Depends(auth.get_current_user)):
    return user


# 业务路由（自动发现：web/routers/ 下任何定义了 `router = APIRouter()` 的模块自动挂载到 /api）
# 新增功能只需在 routers/ 下新建一个文件并定义 router，无需改动本文件，避免多人并行合并冲突。
# auth 模块只提供登录/鉴权函数（无 router），显式跳过。
import importlib
import pkgutil

from . import routers as _routers_pkg

for _mi in pkgutil.iter_modules(_routers_pkg.__path__):
    _modname = _mi.name
    if _modname.startswith("_") or _modname == "auth":
        continue
    try:
        _mod = importlib.import_module(f".routers.{_modname}", __package__)
        if hasattr(_mod, "router"):
            app.include_router(_mod.router, prefix="/api")
    except Exception as _e:  # noqa: BLE001 单个新路由加载失败不阻断平台启动
        import logging

        logging.getLogger("uvicorn.error").warning("router load failed: %s: %s", _modname, _e)


# 产物存储访问
_storage = create_storage()


# 证据文件不提供匿名路径；使用按 run/project 授权的 media/artifact 下载接口。


# 前端静态托管（12 页面 SPA）
if FRONTEND_DIR.is_dir():
    _static = StaticFiles(directory=str(FRONTEND_DIR), html=True)

    # 静态资源缓存策略：
    # - index.html 永远协商缓存（no-cache），保证发版入口立即生效
    # - /assets/* 也是 no-cache（协商缓存，带 ETag）：文件名无内容 hash，
    #   强缓存会导致发版后用户继续跑旧 app.js（如 #/cases 落到 dashboard 的 bug）；
    #   文件未变时浏览器仍走 304，body 为空，弱网开销可忽略
    @app.middleware("http")
    async def _static_cache_header(request, call_next):
        response = await call_next(request)
        if request.scope.get("route") is None:  # StaticFiles 挂载不走 route，命中即静态
            path = request.url.path
            if path.startswith("/assets/"):
                response.headers["Cache-Control"] = "no-cache"
            elif "." not in path.rsplit("/", 1)[-1] or path == "/" or path.endswith(".html"):
                response.headers["Cache-Control"] = "no-cache"
        return response

    app.mount("/", _static, name="frontend")
