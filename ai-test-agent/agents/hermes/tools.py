"""Hermes 工具注册表（四期 A2）—— 面向 LLM function-calling 的代码级白名单闸门。

与 agents/registry.py（任务式 Agent 注册）不同：这里注册的是**给 LLM 调用的原子工具**。
- @hermes_tool 装饰器登记 name/description/参数 schema/risk_level/handler
- risk_level = read | write；write 工具由引擎走"草稿→确认→执行"三步，不在主循环里直接生效
- 未注册工具名 → 结构化 JSON 错误 {error:"unknown_tool"}，绝不抛崩
- MCP server 保存后热挂载进注册表（不重启服务）
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable

from sqlalchemy.orm import Session

from web import models as m
from web.routers import rootcause as _rc
from web.routers import api_core as _api_core

from .memory import MemoryManager, render_memory_prompt

Handler = Callable[[dict, dict], Awaitable[dict]]


def _now() -> datetime:
    return datetime.now()


@dataclass
class HermesTool:
    name: str
    description: str
    parameters: dict          # JSON schema (type/object/properties/required)
    risk_level: str          # read | write
    handler: Handler
    source: str = "builtin"  # builtin | mcp:<name>

    def openai_schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    """代码级白名单：只执行显式注册过的工具。"""

    def __init__(self) -> None:
        self._tools: dict[str, HermesTool] = {}
        self._mcp_tools: set[str] = set()

    def register(self, tool: HermesTool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> HermesTool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools.keys())

    def schemas(self, include_write: bool = True) -> list[dict]:
        out = []
        for n in self.names():
            t = self._tools[n]
            if t.risk_level == "write" and not include_write:
                continue
            out.append(t.openai_schema())
        return out

    async def execute(self, name: str, args: dict, ctx: dict) -> dict:
        """执行一个已注册工具。未注册 → {error:'unknown_tool'}；handler 异常 → 结构化错误。"""
        tool = self._tools.get(name)
        if tool is None:
            return {"error": "unknown_tool", "tool": name,
                    "message": f"工具 '{name}' 不在白名单内，可用工具: {', '.join(self.names())}"}
        try:
            return await tool.handler(ctx, args or {})
        except Exception as e:  # noqa: BLE001  工具报错如实转达，绝不抛崩主循环
            return {"error": "tool_exception", "tool": name, "message": f"{type(e).__name__}: {e}"}

    # ---- MCP 热挂载 ----
    def mount_mcp_tool(self, server_name: str, tool_name: str, description: str,
                       parameters: dict) -> None:
        full = f"mcp_{server_name}_{tool_name}"
        self._mcp_tools.add(full)

        async def _handler(ctx: dict, args: dict) -> dict:
            # 真实 MCP 客户端未接入前，桥接到结构化降级结果（连接状态由 /mcp/test-connection 探测）
            return {"error": "mcp_not_connected",
                    "server": server_name, "tool": tool_name,
                    "message": "MCP 通道已登记为热挂载占位，真实协议桥接未启用；请检查连接状态。"}

        self.register(HermesTool(
            name=full, description=f"[MCP:{server_name}] {description}",
            parameters=parameters or {"type": "object", "properties": {}},
            risk_level="read", handler=_handler, source=f"mcp:{server_name}",
        ))

    def unmount_mcp(self, server_name: str) -> None:
        prefix = f"mcp_{server_name}_"
        for n in [n for n in self._tools if n.startswith(prefix)]:
            self._tools.pop(n, None)
            self._mcp_tools.discard(n)


DEFAULT_REGISTRY = ToolRegistry()


def hermes_tool(name: str, description: str, parameters: dict, risk_level: str = "read",
                registry: ToolRegistry = DEFAULT_REGISTRY):
    def _deco(fn: Handler) -> Handler:
        registry.register(HermesTool(name=name, description=description,
                                    parameters=parameters, risk_level=risk_level, handler=fn))
        return fn
    return _deco


def _user(ctx: dict) -> dict:
    from web.routers.auth import DEMO_USERS
    username = str(ctx.get("user_id") or "")
    role = str(ctx.get("role") or DEMO_USERS.get(username, ("", "viewer"))[1])
    return {"username": username, "role": role}


def _authorized_pid(ctx: dict, args: dict, *, write: bool = False) -> int | None:
    """LLM 提供的 project_id 不能覆盖会话边界；必须重新校验成员权限。"""
    from web.api_assets import can_access_project
    pid = int(ctx.get("project_id") or ctx.get("project_default") or 0)
    requested = int(args.get("project_id") or 0)
    user = _user(ctx)
    if user.get("role") == "admin" and requested:
        pid = requested
    elif requested and pid and requested != pid:
        return None
    if not pid:
        return None
    project = ctx["db"].get(m.Project, pid)
    if project is None or not can_access_project(ctx["db"], project, user=user, write=write):
        return None
    return pid


def _proj_id(ctx: dict, args: dict) -> int | None:
    return _authorized_pid(ctx, args, write=False)


# ======================================================================================
# 只读工具
# ======================================================================================
@hermes_tool(
    "query_project_info", "查询当前项目的基本信息与规模概览",
    {"type": "object", "properties": {
        "project_id": {"type": "integer", "description": "项目 id，缺省用会话默认项目"}}},
)
async def _query_project_info(ctx: dict, args: dict) -> dict:
    db: Session = ctx["db"]
    pid = _proj_id(ctx, args)
    if not pid:
        return {"error": "no_project", "message": "未指定项目"}
    proj = db.get(m.Project, pid)
    if proj is None:
        return {"error": "not_found", "message": f"项目 {pid} 不存在"}
    stats = {
        "tasks": db.query(m.Task).filter_by(project_id=pid).count(),
        "test_cases": db.query(m.TestCase).filter_by(project_id=pid).count(),
        "api_cases": db.query(m.ApiCase).filter_by(project_id=pid).count(),
        "ui_cases": db.query(m.UiCase).filter_by(project_id=pid).count(),
    }
    return {"id": proj.id, "name": proj.name, "description": proj.description,
            "created_at": proj.created_at.isoformat() if proj.created_at else "",
            "stats": stats}


@hermes_tool(
    "query_test_cases", "查询项目中的测试用例列表（api/ui/functional）",
    {"type": "object", "properties": {
        "case_type": {"type": "string", "enum": ["api", "ui", "functional", "all"], "default": "all"},
        "limit": {"type": "integer", "default": 10}}},
)
async def _query_test_cases(ctx: dict, args: dict) -> dict:
    db: Session = ctx["db"]
    pid = _proj_id(ctx, args)
    limit = min(int(args.get("limit", 10)), 50)
    out: list[dict] = []
    ctype = args.get("case_type", "all")
    if ctype in ("api", "all"):
        rows = db.query(m.ApiCase).filter_by(project_id=pid).order_by(m.ApiCase.id.desc()).limit(limit).all()
        for r in rows:
            out.append({"type": "api", "id": r.id, "name": r.name, "status": r.status})
    if ctype in ("ui", "all"):
        rows = db.query(m.UiCase).filter_by(project_id=pid).order_by(m.UiCase.id.desc()).limit(limit).all()
        for r in rows:
            out.append({"type": "ui", "id": r.id, "name": r.name, "status": r.status})
    if ctype in ("functional", "all"):
        rows = db.query(m.TestCase).filter_by(project_id=pid).order_by(m.TestCase.id.desc()).limit(limit).all()
        for r in rows:
            out.append({"type": "functional", "id": r.id, "title": r.title,
                        "case_type": r.case_type, "status": r.status})
    return {"project_id": pid, "count": len(out), "cases": out}


@hermes_tool(
    "search_knowledge", "检索项目知识库中的 PRD / 接口文档 / 既有用例（RAG）",
    {"type": "object", "properties": {
        "query": {"type": "string"},
        "doc_types": {"type": "array", "items": {"type": "string"}, "default": ["prd"]},
        "top_k": {"type": "integer", "default": 3}}},
)
async def _search_knowledge(ctx: dict, args: dict) -> dict:
    db: Session = ctx["db"]
    pid = _proj_id(ctx, args)
    if not pid:
        return {"error": "project_forbidden", "message": "项目不可访问"}
    from knowledge.retriever import retrieve
    hits = await asyncio.to_thread(
        retrieve, db, pid, args.get("query", ""),
        int(args.get("top_k", 3)), args.get("doc_types") or None)
    # 只回传骨架，避免工具结果撑爆上下文
    slim = [{"source": h.get("source"), "doc_type": h.get("doc_type"),
             "score": h.get("score"),
             "content": (h.get("content") or "")[:600],
             "parent_content": (h.get("parent_content") or "")[:1200]} for h in hits]
    return {"project_id": pid, "count": len(hits), "hits": slim}


@hermes_tool(
    "query_executions", "查询最近的测试执行记录（asset_runs）",
    {"type": "object", "properties": {
        "limit": {"type": "integer", "default": 10},
        "status": {"type": "string"}}},
)
async def _query_executions(ctx: dict, args: dict) -> dict:
    db: Session = ctx["db"]
    pid = _proj_id(ctx, args)
    if not pid:
        return {"error": "project_forbidden", "message": "项目不可访问"}
    q = db.query(m.AssetRun).filter_by(project_id=pid).order_by(m.AssetRun.id.desc())
    if args.get("status"):
        q = q.filter_by(status=args["status"])
    rows = q.limit(min(int(args.get("limit", 10)), 50)).all()
    return {"runs": [{"id": r.id, "target_type": r.target_type, "status": r.status,
                      "total": r.total, "passed": r.passed, "failed": r.failed,
                      "summary": r.summary,
                      "started_at": r.started_at.isoformat() if r.started_at else ""}
                     for r in rows]}


@hermes_tool(
    "query_reports", "查询某次执行的报告详情与根因结论",
    {"type": "object", "properties": {
        "run_id": {"type": "integer"},
        "project_id": {"type": "integer"}}},
)
async def _query_reports(ctx: dict, args: dict) -> dict:
    db: Session = ctx["db"]
    if args.get("project_id") and not _proj_id(ctx, args):
        return {"error": "forbidden", "message": "项目参数超出当前会话边界"}
    rid = int(args.get("run_id") or 0)
    run = db.get(m.AssetRun, rid) if rid else None
    if run is None:
        pid = _proj_id(ctx, args)
        if not pid:
            return {"error": "project_forbidden", "message": "项目不可访问"}
        row = db.query(m.AssetRun).filter_by(project_id=pid).order_by(m.AssetRun.id.desc()).first()
        if row is None:
            return {"error": "no_run", "message": "暂无执行记录"}
        run = row
    if not _authorized_pid(ctx, {"project_id": run.project_id}):
        return {"error": "forbidden", "message": "执行记录不属于当前可访问项目"}
    rcs = db.query(m.RootCause).filter_by(run_id=run.id).all()
    return {"run": {"id": run.id, "target_type": run.target_type, "status": run.status,
                    "total": run.total, "passed": run.passed, "failed": run.failed,
                    "summary": run.summary},
            "root_causes": [{"classification": c.classification, "root_cause": c.root_cause,
                             "fix_suggestion": c.fix_suggestion, "confirmed": c.human_confirmed}
                            for c in rcs]}


@hermes_tool(
    "memory_recall", "召回该用户在本项目下的长期记忆",
    {"type": "object", "properties": {"query": {"type": "string"}, "top_k": {"type": "integer", "default": 5}}},
)
async def _memory_recall(ctx: dict, args: dict) -> dict:
    if not _authorized_pid(ctx, args):
        return {"error": "project_forbidden", "memories": []}
    mm = MemoryManager(ctx["db"], ctx["user_id"], ctx.get("project_id"))
    hits = await asyncio.to_thread(mm.recall, args.get("query", ""), int(args.get("top_k", 5)))
    return {"memories": hits, "rendered": render_memory_prompt(hits)}


@hermes_tool(
    "memory_store", "把一条长期记忆/结论写入用户记忆（priority 越高越不易被淘汰）",
    {"type": "object", "properties": {
        "topic": {"type": "string"}, "content": {"type": "string"},
        "priority": {"type": "integer", "default": 0}}},
)
async def _memory_store(ctx: dict, args: dict) -> dict:
    if not _authorized_pid(ctx, args, write=True):
        return {"error": "project_forbidden"}
    mm = MemoryManager(ctx["db"], ctx["user_id"], ctx.get("project_id"))
    return await asyncio.to_thread(mm.store, args.get("topic", ""), args.get("content", ""),
                                  int(args.get("priority", 0)), "agent")


@hermes_tool(
    "review_testcase", "对给定用例做五维评审（逻辑/预期/前置/PRD覆盖/边界异常），先检索 PRD 对齐",
    {"type": "object", "properties": {
        "cases_ref": {"type": "string", "description": "'latest' 或用例 id 列表"},
        "align_prd": {"type": "boolean", "default": True}}},
)
async def _review_testcase(ctx: dict, args: dict) -> dict:
    from .skills.testcase_reviewer import review_cases
    db: Session = ctx["db"]
    pid = _proj_id(ctx, args)
    if not pid:
        return {"error": "project_forbidden", "message": "项目不可访问"}
    # 先取用例；显式 ID 也必须限定当前项目，不能按全局主键水合。
    cases: list[dict] = []
    if args.get("cases_ref") and args["cases_ref"] != "latest":
        ids = args["cases_ref"]
        if isinstance(ids, str):
            ids = [int(x) for x in ids.split(",") if x.isdigit()]
        ids = [int(x) for x in ids]
        rows = db.query(m.ApiCase).filter(m.ApiCase.project_id == pid,
                                          m.ApiCase.id.in_(ids)).all() if ids else []
        by_id = {x.id: x for x in rows}
        for i in ids:
            c = by_id.get(i)
            if c:
                cases.append({"id": c.id, "title": c.name, "steps": c.steps,
                              "expected": c.description, "category": "functional"})
    if not cases:
        rows = db.query(m.ApiCase).filter_by(project_id=pid).order_by(m.ApiCase.id.desc()).limit(10).all()
        cases = [{"id": c.id, "title": c.name, "steps": c.steps,
                  "expected": c.description, "category": "functional"} for c in rows]
    # 先检索真实 PRD
    prd_hits: list[dict] = []
    if args.get("align_prd", True):
        from knowledge.retriever import retrieve
        prd_hits = await asyncio.to_thread(retrieve, db, pid, "用例评审 验收标准", 5, ["prd"])
    result = await asyncio.to_thread(review_cases, cases, prd_hits)
    result["prd_sources"] = [h.get("source") for h in prd_hits]
    return result


# ======================================================================================
# 写工具（risk_level=write）：仅登记 handler，主循环里由引擎走"草稿→确认→执行"
# ======================================================================================
@hermes_tool(
    "run_suite", "执行一个 API 用例或 UI 套件（写操作，需人工确认后执行）",
    {"type": "object", "properties": {
        "target_type": {"type": "string", "enum": ["api_case", "ui_suite"]},
        "target_id": {"type": "integer"}}},
    risk_level="write",
)
async def _run_suite(ctx: dict, args: dict) -> dict:
    db: Session = ctx["db"]
    ttype = args.get("target_type", "api_case")
    tid = int(args.get("target_id") or 0)
    pid = _authorized_pid(ctx, args, write=True)
    if not pid:
        return {"error": "forbidden", "message": "当前项目无执行权限"}
    target = db.get(m.ApiCase if ttype == "api_case" else m.UiSuite, tid) if tid else None
    if target is None or target.project_id != pid:
        return {"error": "not_found", "message": "目标不存在或不属于当前项目"}

    def _work() -> dict:
        if ttype == "api_case":
            evidence = _rc._do_api_run(db, tid)
            row = m.AssetRun(
                project_id=pid, target_type="api_case", target_id=tid,
                engine="api_flow", status=evidence["status"], total=evidence["total"],
                passed=evidence["passed"], failed=evidence["failed"], steps=evidence["steps"],
                summary=f"{evidence['passed']}/{evidence['total']} 通过",
                trigger_by=ctx.get("user_id", ""), started_at=_now(), finished_at=_now())
            db.add(row); db.commit(); db.refresh(row)
            return {"run_id": row.id, "status": evidence["status"],
                    "passed": evidence["passed"], "failed": evidence["failed"],
                    "total": evidence["total"]}
        # ui_suite：异步部分由本协程在外层 await，这里只做同步部分
        raise RuntimeError("ui_suite 路径由 engine 异步分支处理")

    if ttype == "ui_suite":
        suite = target
        if suite is None:
            return {"error": "not_found", "message": f"UI 套件 {tid} 不存在"}
        try:
            result = await _rc._do_ui_suite(db, suite, dict(suite.variables or {}),
                                            ctx.get("user_id", ""))
            row = m.AssetRun(
                project_id=suite.project_id, target_type="ui_suite", target_id=tid,
                engine=suite.engine, status=result.get("status", "failed"),
                total=result.get("total", 0), passed=result.get("passed", 0),
                failed=result.get("failed", 0), steps=result.get("cases", []),
                summary="执行完成", trigger_by=ctx.get("user_id", ""),
                started_at=_now(), finished_at=_now())
            db.add(row); db.commit(); db.refresh(row)
            return {"run_id": row.id, "status": row.status, "degraded": result.get("degraded")}
        except Exception as e:  # noqa: BLE001
            return {"error": "ui_unreachable", "degraded": True,
                    "message": f"UI 执行服务不可达：{type(e).__name__}: {e}"}
    return await asyncio.to_thread(_work)


@hermes_tool(
    "create_defect", "向组织缺陷库登记一条缺陷（写操作，需人工确认后执行）",
    {"type": "object", "properties": {
        "title": {"type": "string"}, "severity": {"type": "string", "default": "P2"},
        "detail": {"type": "string", "default": ""}}},
    risk_level="write",
)
async def _create_defect(ctx: dict, args: dict) -> dict:
    if not _authorized_pid(ctx, args, write=True):
        return {"error": "forbidden", "message": "当前项目无写入权限"}
    mm = MemoryManager(ctx["db"], ctx["user_id"], ctx.get("project_id"))
    return await asyncio.to_thread(mm.defect_writeback, {
        "title": args.get("title", ""), "severity": args.get("severity", "P2"),
        "detail": args.get("detail", "")})


def build_default_registry() -> ToolRegistry:
    """内置工具已在 import 时通过装饰器登记到 DEFAULT_REGISTRY。"""
    return DEFAULT_REGISTRY
