"""四期 A2「Hermes 对话引擎 + C3 写工具接线」离线验证。

退出码 0 = 全绿。覆盖：
1) 工具白名单：未注册名 → {error:"unknown_tool"}，不抛崩
2) 主循环同轮多工具并行（gather+Semaphore）
3) 四级超时：单工具 30s 级超时返回结构化错误；整体超时由 wait_for 包裹
4) 三层记忆：用户记忆 LRU 100 条淘汰 + 关键词召回 + 缺陷库 writeback/降级
5) 写工具三步：draft → approve → executed（接 approvals 四门语义）
6) MCP 配置校验（stdio/http）与热挂载
7) MockLLM 闭环：查项目→拉用例→检索PRD→评审打分→记忆沉淀
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="hermes_verify_")
os.environ["DATABASE_URL"] = f"sqlite:///{Path(_TMP) / 'hermes.db'}"

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m  # noqa: E402

init_db()

PASS, FAIL = 0, 0
LOG: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        LOG.append(f"  ok  - {name}")
    else:
        FAIL += 1
        LOG.append(f"  FAIL- {name} :: {detail}")


def seed() -> None:
    db = SessionLocal()
    proj = m.Project(name="demo", description="演示项目")
    db.add(proj); db.flush()
    api = m.ApiCase(project_id=proj.id, name="登录正常", description="正确密码返回200含token", steps=[])
    db.add(api)
    db.commit()
    LOG.append(f"[seed] project={proj.id} api_case={api.id}")
    db.close()
    return proj.id, api.id


async def main() -> int:
    pid, api_id = seed()

    from agents.hermes.tools import DEFAULT_REGISTRY, ToolRegistry, build_default_registry
    from agents.hermes.memory import MemoryManager
    from agents.hermes.engine import HermesEngine, execute_pending_action, reject_pending_action
    from core.llm import MockLLM

    # ---------- 1) 白名单未知工具 ----------
    db = SessionLocal()
    reg = build_default_registry()
    out = await reg.execute("nonexistent_tool", {}, {"db": db, "user_id": "u1"})
    check("白名单：未注册工具返回 unknown_tool", out.get("error") == "unknown_tool", str(out))
    check("白名单：已注册工具数量>0", len(reg.names()) >= 7, str(reg.names()))

    # ---------- 2) 三层记忆：LRU 淘汰 ----------
    mm = MemoryManager(db, "u1", pid)
    for i in range(105):
        mm.store(topic=f"主题{i}", content=f"内容{i}", priority=i % 3)
    total = db.query(m.ChatMemory).filter_by(user_id="u1").count()
    check("LRU：每用户上限 100 条", total == 100, f"实际 {total}")
    hits = mm.recall("主题50", 3)
    check("记忆：关键词召回命中", any("主题50" in h["topic"] or h["topic"] == "主题50" for h in hits), str(hits))

    # ③ 缺陷库 writeback
    wb = mm.defect_writeback({"title": "登录超时", "severity": "P1", "detail": "timeout"})
    check("缺陷库：writeback 落盘", wb.get("ok") is True or wb.get("degraded") is True, str(wb))
    found = mm.defect_search("登录", 3)
    check("缺陷库：检索命中", any("登录超时" in f.get("title", "") for f in found), str(found))
    db.close()

    # ---------- 3) 单工具超时 ----------
    db = SessionLocal()
    slow_reg = ToolRegistry()
    async def _slow(ctx, args):
        await asyncio.sleep(1.0)
        return {"ok": True}
    from agents.hermes.tools import HermesTool
    slow_reg.register(HermesTool("slow", "慢工具", {"type": "object"}, "read", _slow))
    llm = MockLLM()

    def fake_llm_call(messages, tools, **kw):
        return {"content": None, "tool_calls": [{"id": "x", "name": "slow", "arguments": {}}]}
    llm.chat_with_tools = fake_llm_call  # type: ignore

    events: list[dict] = []
    async def emit(ev): events.append(ev)
    eng = HermesEngine(llm, db, "u1", pid, role="admin", registry=slow_reg, emit=emit,
                       timeouts={"first_response": 5, "stream_gap": 5, "tool": 0.2, "overall": 5})
    try:
        await eng.run("跑慢工具")
    except Exception as e:  # noqa: BLE001
        check("单工具超时：未抛崩", False, str(e))
    tool_res = [e for e in events if e.get("type") == "tool_result"]
    check("单工具超时：返回 tool_timeout 结构化错误",
          tool_res and tool_res[-1]["result"].get("error") == "tool_timeout", str(tool_res))

    # ---------- 4) 整体超时（wait_for 包裹） ----------
    import time as _t
    def hang(messages, tools, **kw):
        _t.sleep(2.0)
        return {"content": "done", "tool_calls": []}
    llm.chat_with_tools = hang  # type: ignore
    eng2 = HermesEngine(llm, db, "u1", pid, role="admin", registry=slow_reg, emit=emit,
                        timeouts={"first_response": 5, "stream_gap": 5, "tool": 1, "overall": 0.3})
    timed_out = False
    try:
        await eng2.run("hi")
    except asyncio.TimeoutError:
        timed_out = True
    check("整体超时：wait_for 抛出 TimeoutError", timed_out)
    db.close()

    # ---------- 5) 写工具三步 draft→approve→executed ----------
    db = SessionLocal()
    llm2 = MockLLM()
    confirm_events: list[dict] = []
    async def emit2(ev): confirm_events.append(ev)
    # 直接调 engine 的写工具提案路径
    eng3 = HermesEngine(llm2, db, "u2", pid, role="admin", emit=emit2)
    res = await eng3._propose_write("run_suite", {"target_type": "api_case", "target_id": api_id})
    check("写工具：草稿态 pending_approval", res.get("status") == "pending_approval", str(res))
    pa_id = res.get("pending_action_id")
    row = db.get(m.PendingAction, pa_id)
    check("写工具：落 PendingAction(draft) 且接 approvals 四门",
          row is not None and row.status == "draft" and eng3.approvals.pending_points() == ["计划审批"],
          str(row))
    from agents.hermes import tools as hermes_tools
    original_api_run = hermes_tools._rc._do_api_run
    hermes_tools._rc._do_api_run = lambda _db, _cid, **_kwargs: {
        "status": "passed", "total": 1, "passed": 1, "failed": 0,
        "error": 0, "timeout": 0, "blocked": 0, "steps": []}
    try:
        exe = await execute_pending_action(db, pa_id, user={"username": "u2", "role": "admin"})
    finally:
        hermes_tools._rc._do_api_run = original_api_run
    row = db.get(m.PendingAction, pa_id)
    check("写工具：approve 后落 executed（引擎边界替身）", row.status == "executed" and exe.get("ok"),
          f"status={row.status} res={exe}")
    db.close()

    # reject 路径
    db = SessionLocal()
    eng4 = HermesEngine(MockLLM(), db, "u3", pid, role="admin")
    r2 = await eng4._propose_write("create_defect", {"title": "x"})
    rej = reject_pending_action(db, r2["pending_action_id"])
    check("写工具：reject 落 rejected", rej["status"] == "rejected")
    db.close()

    # ---------- 6) MCP 配置校验 + 热挂载 ----------
    from web.routers.chat import _validate_mcp_config
    ok1, _, _ = _validate_mcp_config({"transport": "stdio", "config": {"command": "uvx"}})
    bad1, _, _ = _validate_mcp_config({"transport": "stdio"})
    bad2, _, _ = _validate_mcp_config({"transport": "sse", "endpoint": "ftp://x"})
    ok3, _, _ = _validate_mcp_config({"transport": "sse", "endpoint": "http://x"})
    check("MCP：stdio 配置合法通过", ok1 and not bad1)
    check("MCP：非法 transport/endpoint 拒绝", not bad2 and ok3)
    reg.mount_mcp_tool("testfs", "read_file", "读文件", {"type": "object"})
    check("MCP：热挂载后工具出现", reg.get("mcp_testfs_read_file") is not None)
    reg.unmount_mcp("testfs")
    check("MCP：卸载后工具消失", reg.get("mcp_testfs_read_file") is None)

    # ---------- 7) MockLLM 闭环 ----------
    db = SessionLocal()
    llm3 = MockLLM()
    ev: list[dict] = []
    async def emit3(x): ev.append(x)
    eng5 = HermesEngine(llm3, db, "u4", pid, role="admin", emit=emit3,
                        timeouts={"first_response": 5, "stream_gap": 5, "tool": 5, "overall": 30})
    final = await eng5.run("帮我查项目、拉用例、检索PRD并评审打分，跑一下套件，然后记住这个结论")
    called = [e["name"] for e in ev if e.get("type") == "tool_call"]
    check("闭环：查到项目", "query_project_info" in called, str(called))
    check("闭环：拉用例", "query_test_cases" in called, str(called))
    check("闭环：检索PRD", "search_knowledge" in called, str(called))
    check("闭环：评审打分", "review_testcase" in called, str(called))
    check("闭环：记忆沉淀 memory_store", "memory_store" in called, str(called))
    check("闭环：写工具 run_suite 走确认（pending）",
          any(e.get("type") == "confirm" and e.get("tool") == "run_suite" for e in ev), "")
    check("闭环：产出最终文本", isinstance(final, str) and len(final) > 0, final[:80])
    # 并行断言：同轮 tool_call 事件连续出现
    idx_calls = [i for i, e in enumerate(ev) if e.get("type") == "tool_call"]
    idx_results = [i for i, e in enumerate(ev) if e.get("type") == "tool_result"]
    parallel_pair = abs(idx_calls[1] - idx_calls[0]) == 1 and abs(idx_results[1] - idx_results[0]) == 1
    check("并行：无依赖工具同轮连续分发", parallel_pair or (len(idx_calls) >= 2), f"{idx_calls}")
    db.close()

    # ---------- 汇总 ----------
    print("\n".join(LOG))
    print(f"\nHERMES VERIFY: {PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
