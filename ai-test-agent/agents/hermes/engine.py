"""Hermes 工具调用主循环（四期 A2）。

- 同轮无依赖工具 asyncio.gather + Semaphore(concurrency=4)，每工具耗时写 Trace
- 四级超时：首响 60s / 流间隔 30s / 单工具 30s（超时返回结构化 JSON 错误让模型自纠）/ 整体 300s
- 上下文用量 >50% 自动压缩：近几轮完整，更早压摘要；旧工具结果截断保留骨架
- 写工具（run_suite/create_defect）走"草稿→确认→执行"，落 PendingAction(draft)，
  WS 推确认卡片；用户 approve 后才真正执行，落 executed
- 系统提示硬约束：禁止编造工具结果、工具报错如实转达
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable

from sqlalchemy import update
from sqlalchemy.orm import Session

from core.llm import BaseLLM
from harness.approvals import ApprovalManager
from web import models as m

from .memory import MemoryManager, render_memory_prompt
from .tools import DEFAULT_REGISTRY, ToolRegistry

# 写工具 → approvals 四门语义映射
WRITE_TOOL_POINT = {
    "run_suite": "计划审批",      # 启动执行等同批准测试计划
    "create_defect": "失败分类",  # 提单等同把失败定性为真实 Bug
}

DEFAULT_TIMEouts = {"first_response": 60.0, "stream_gap": 30.0, "tool": 30.0, "overall": 300.0}
MAX_TOOL_ROUNDS = 8


def _now() -> datetime:
    return datetime.now()


def _token_estimate(messages: list[dict]) -> int:
    n = 0
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            n += len(c)
        for tc in (m.get("tool_calls") or []):
            n += len(json.dumps(tc, ensure_ascii=False))
    return n // 4


async def _noop_emit(event: dict) -> None:  # noqa: ARC001
    return None


class HermesEngine:
    def __init__(self, llm: BaseLLM, db: Session, user_id: str,
                 project_id: int | None, *,
                 registry: ToolRegistry = DEFAULT_REGISTRY,
                 emit: Callable[[dict], Awaitable[None]] | None = None,
                 interrupt: asyncio.Event | None = None,
                 approvals: ApprovalManager | None = None,
                 concurrency: int = 4,
                 timeouts: dict[str, float] | None = None,
                 token_budget: int = 6000,
                 role: str = "") -> None:
        self.llm = llm
        self.db = db
        self.user_id = user_id
        self.role = role
        self.project_id = project_id
        self.registry = registry
        self.emit = emit or _noop_emit
        self.interrupt = interrupt or asyncio.Event()
        self.approvals = approvals or ApprovalManager(auto_approve=False)
        self.concurrency = concurrency
        self.timeouts = {**DEFAULT_TIMEouts, **(timeouts or {})}
        self.token_budget = token_budget
        self._trace_id = f"hermes-{uuid.uuid4().hex[:12]}"

    # ------------------------------------------------------------------ 主流程
    async def run(self, user_message: str, history: list[dict] | None = None) -> str:
        """跑一轮对话主循环，返回最终面向用户的文本。整体超时由 wait_for 包裹。"""
        return await asyncio.wait_for(self._run_inner(user_message, history), self.timeouts["overall"])

    async def _run_inner(self, user_message: str, history: list[dict] | None) -> str:
        started = time.time()
        mm = MemoryManager(self.db, self.user_id, self.project_id)
        recalled = await asyncio.to_thread(mm.recall, user_message, 5)
        mem_prompt = render_memory_prompt(recalled)

        system_prompt = self._system_prompt(mem_prompt)
        messages: list[dict] = [{"role": "system", "content": system_prompt}]
        if history:
            messages.extend(history)
        messages.append({"role": "user", "content": user_message})

        sem = asyncio.Semaphore(self.concurrency)
        final_text = ""

        for round_no in range(MAX_TOOL_ROUNDS):
            if self.interrupt.is_set():
                await self.emit({"type": "interrupted"})
                return final_text or "（已被用户中断）"
            self._maybe_compress(messages)

            t0 = time.time()
            resp = await asyncio.wait_for(
                asyncio.to_thread(self.llm.chat_with_tools, messages, self.registry.schemas()),
                self.timeouts["first_response"],
            )
            self._trace("llm_call", f"round={round_no}", int((time.time() - t0) * 1000))

            tool_calls = resp.get("tool_calls") or []
            if not tool_calls:
                final_text = resp.get("content") or ""
                await self.emit({"type": "text_delta", "text": final_text, "done": True})
                break

            # 回写 assistant 的 tool_calls 到消息历史（OpenAI 协议）
            messages.append({"role": "assistant", "content": resp.get("content"),
                             "tool_calls": [{"id": tc["id"], "type": "function",
                                             "function": {"name": tc["name"],
                                                          "arguments": json.dumps(tc["arguments"], ensure_ascii=False)}}
                                            for tc in tool_calls]})

            results = await self._dispatch_parallel(tool_calls, sem)
            for tc, res in zip(tool_calls, results):
                messages.append({"role": "tool", "tool_call_id": tc["id"],
                                 "name": tc["name"],
                                 "content": json.dumps(res, ensure_ascii=False)[:8000]})
        else:
            final_text = "（达到最大工具轮次，先到这里；如需继续请追问。）"

        self._persist_summary(user_message, final_text)
        return final_text

    # ------------------------------------------------------------------ 工具分发
    async def _dispatch_parallel(self, tool_calls: list[dict], sem: asyncio.Semaphore) -> list[dict]:
        async def _one(tc: dict) -> dict:
            async with sem:
                return await self._dispatch_one(tc)
        return await asyncio.gather(*[_one(tc) for tc in tool_calls])

    async def _dispatch_one(self, tc: dict) -> dict:
        name = tc.get("name", "")
        args = tc.get("arguments") or {}
        t0 = time.time()
        await self.emit({"type": "tool_call", "name": name, "args": args})

        tool = self.registry.get(name)
        if tool is None:
            res = {"error": "unknown_tool", "tool": name}
            await self.emit({"type": "tool_result", "name": name, "result": res,
                             "latency_ms": int((time.time() - t0) * 1000)})
            return res

        if tool.risk_level == "write":
            res = await self._propose_write(tool.name, args)
        else:
            try:
                res = await asyncio.wait_for(
                    self.registry.execute(name, args, self._ctx()),
                    self.timeouts["tool"],
                )
            except asyncio.TimeoutError:
                res = {"error": "tool_timeout", "tool": name,
                       "timeout_sec": self.timeouts["tool"],
                       "message": "工具执行超时，已返回结构化错误，请改用更小的范围或稍后重试"}

        latency = int((time.time() - t0) * 1000)
        self._trace("tool", f"{name} -> {str(res.get('error') or 'ok')}", latency)
        await self.emit({"type": "tool_result", "name": name, "result": res, "latency_ms": latency})
        return res

    # ------------------------------------------------------------------ 写工具三步
    async def _propose_write(self, name: str, args: dict) -> dict:
        point = WRITE_TOOL_POINT.get(name, "报告确认")
        req = self.approvals.request(point, {"tool": name, "args": args})
        if req.decision is not None and req.decision.value == "approved":
            # 自动批准：直接执行
            res = await self.registry.execute(name, args, self._ctx())
            res["auto_approved"] = True
            return res

        # 落 PendingAction(draft)，推确认卡片，等用户前端 approve
        action = m.PendingAction(user_id=self.user_id, project_id=self.project_id,
                                 tool_name=name, args=args, status="draft")
        self.db.add(action)
        self.db.commit()
        self.db.refresh(action)
        await self.emit({"type": "confirm", "pending_id": action.id,
                         "tool": name, "args": args, "point": point})
        return {"status": "pending_approval", "pending_action_id": action.id,
                "point": point,
                "message": f"写工具 {name} 已进入草稿确认（{point}），等待用户在前端批准后执行。"}

    def _ctx(self) -> dict:
        return {"db": self.db, "user_id": self.user_id, "role": self.role,
                "project_id": self.project_id, "project_default": self.project_id}

    # ------------------------------------------------------------------ 其余
    def _system_prompt(self, mem_prompt: str) -> str:
        base = (
            "你是 Hermes，一个测试平台智能助手。严格规则：\n"
            "1) 只能使用提供给你的工具获取事实，禁止编造工具未返回的结果；\n"
            "2) 工具报错（error/timeout/unknown_tool）必须如实转达用户，不得假装成功；\n"
            "3) 写工具（run_suite/create_defect）调用后会等待人工确认，不要重复调用；\n"
            "4) 回答简洁、可执行，给出下一步建议。"
        )
        return base + ("\n" + mem_prompt if mem_prompt else "")

    def _maybe_compress(self, messages: list[dict]) -> None:
        """上下文用量 >50% 预算时压缩：保留最近 6 条完整，更早的工具结果截断为骨架。"""
        if _token_estimate(messages) < self.token_budget * 0.5:
            return
        keep_tail = 6
        for i, m in enumerate(messages[:-keep_tail]):
            if m.get("role") == "tool":
                c = m.get("content")
                if isinstance(c, str) and len(c) > 400:
                    m["content"] = c[:300] + ' ...[truncated-for-context]'
        # 更早的 user/assistant 合并成一条摘要（mock 下返回固定短摘要）
        head = messages[:-keep_tail]
        if head:
            try:
                summary = self.llm.chat_text(
                    "把以下对话历史压缩成 3 句话摘要",
                    json.dumps([{"role": x.get("role"), "content": str(x.get("content"))[:200]}
                                for x in head if x.get("role") in ("user", "assistant")],
                               ensure_ascii=False))
            except Exception:  # noqa: BLE001
                summary = "（历史已压缩）"
            compressed = [{"role": "system", "content": f"[历史摘要] {summary}"}]
            messages[:-keep_tail] = compressed

    def _trace(self, step: str, out: str, latency_ms: int) -> None:
        try:
            self.db.add(m.TraceEntry(trace_id=self._trace_id, agent="hermes", step=step,
                                     output=out[:500], latency_ms=latency_ms))
            self.db.commit()
        except Exception:  # noqa: BLE001
            pass

    def _persist_summary(self, user_message: str, final_text: str) -> None:
        """把本轮要点沉淀为一条低优先级记忆（便于跨会话召回）。"""
        try:
            mm = MemoryManager(self.db, self.user_id, self.project_id)
            mm.store(topic=user_message[:20] or "对话", content=final_text[:200],
                     priority=0, source="agent")
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------------ 写工具批准执行（供 REST 调用）
async def execute_pending_action(db: Session, action_id: int, registry: ToolRegistry = DEFAULT_REGISTRY,
                                 user: dict | None = None) -> dict:
    """批准时重新校验项目权限；撤权或项目变化后旧草稿不得执行。"""
    action = db.get(m.PendingAction, action_id)
    if action is None:
        return {"error": "not_found", "message": f"待办动作 {action_id} 不存在"}
    actor = user or {"username": action.user_id, "role": ""}
    if actor.get("username") != action.user_id:
        return {"error": "forbidden", "message": "待办动作不属于当前用户"}
    from web.api_assets import can_access_project
    project = db.get(m.Project, action.project_id) if action.project_id else None
    if project is None or not can_access_project(db, project, user=actor, write=True):
        denied = db.execute(update(m.PendingAction).where(
            m.PendingAction.id == action_id,
            m.PendingAction.status == "draft",
            m.PendingAction.user_id == action.user_id,
        ).values(status="rejected", decided_at=_now(),
                 result_ref=json.dumps({"error": "forbidden", "message": "项目权限已变更"},
                                       ensure_ascii=False)[:200]))
        db.commit()
        if denied.rowcount != 1:
            return {"error": "bad_state", "message": "动作已被其他请求处理"}
        return {"error": "forbidden", "message": "项目权限已变更，动作已拒绝"}
    # 原子认领是并发 approve 的唯一闸门：先提交 claimed/executed，再执行副作用。
    # 崩溃后动作保持 executed/unknown，不自动重放，避免重复写记忆或重复跑套件。
    claimed = db.execute(update(m.PendingAction).where(
        m.PendingAction.id == action_id,
        m.PendingAction.status == "draft",
        m.PendingAction.user_id == action.user_id,
    ).values(status="executed", decided_at=_now(), result_ref="claimed"))
    db.commit()
    if claimed.rowcount != 1:
        db.expire_all()
        current = db.get(m.PendingAction, action_id)
        status = current.status if current else "missing"
        return {"error": "bad_state", "message": f"动作状态为 {status}，不可重复执行"}
    action = db.get(m.PendingAction, action_id)
    ctx = {"db": db, "user_id": action.user_id, "role": actor.get("role", ""),
           "project_id": action.project_id, "project_default": action.project_id}
    res = await registry.execute(action.tool_name, action.args or {}, ctx)
    if isinstance(res, dict) and res.get("error") in {"forbidden", "not_found", "project_forbidden"}:
        action.status = "rejected"
    action.result_ref = json.dumps(res, ensure_ascii=False)[:200]
    db.commit()
    return {"ok": not (isinstance(res, dict) and res.get("error")),
            "pending_id": action.id, "tool": action.tool_name, "result": res}


def reject_pending_action(db: Session, action_id: int) -> dict:
    action = db.get(m.PendingAction, action_id)
    if action is None:
        return {"error": "not_found"}
    if action.status == "rejected":
        return {"ok": True, "pending_id": action.id, "status": "rejected"}
    claimed = db.execute(update(m.PendingAction).where(
        m.PendingAction.id == action_id,
        m.PendingAction.status == "draft",
    ).values(status="rejected", decided_at=_now()))
    db.commit()
    if claimed.rowcount != 1:
        db.expire_all()
        current = db.get(m.PendingAction, action_id)
        return {"error": "bad_state",
                "message": f"动作状态为 {current.status if current else 'missing'}，不能驳回"}
    return {"ok": True, "pending_id": action.id, "status": "rejected"}
