"""P2 差异化能力离线单测（不连真实 HTTP / 不依赖外部 LLM）。

覆盖：
  1. 失败步骤提取（扁平 UI 步骤 / 套件嵌套 case_results）
  2. 规则化根因分类（无 LLM 降级）+ LLM 根因（mock）+ LLM 不可达降级分支
  3. m.RootCause CRUD / 列表 / 人工确认写回缺陷库（mock writeback）
  4. mixed 套件编排：mock api/ui run，验证 API 变量→UI 变量映射传递；执行器抛错→degraded
  5. explorer 指令→步骤翻译（goto/click/input/assert/兜底）
  6. ui_service 不可达降级分支（explorer degraded）

用法：python3 tools/verify_rootcause.py   （打印 ✅/❌，退出码 0）
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from web.db import Base  # noqa: E402
from web import models as m  # noqa: E402
from web.routers import rootcause as rc  # noqa: E402

_PASS = 0
_FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  ✅ {name}")
    else:
        _FAIL += 1
        _PASS += 0
        print(f"  ❌ {name}  {detail}")


def section(title: str) -> None:
    print(f"\n=== {title} ===")


# ---------------------------------------------------------------- in-memory DB
def _make_db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    proj = m.Project(name="P2测试", description="")
    db.add(proj); db.commit(); db.refresh(proj)
    return db, proj.id


_USER = {"username": "tester", "role": "admin"}


# ================================================================================
def main() -> None:
    # ---------- 1. 失败步骤提取 ----------
    section("1. 失败步骤提取（扁平 / 嵌套）")
    flat = [
        {"action": "goto", "status": "passed"},
        {"action": "click", "name": "点击登录", "status": "failed", "error": "Timeout 30000ms exceeded"},
    ]
    fl = rc.extract_failures(flat)
    check("扁平步骤提取 1 个失败", len(fl) == 1 and "Timeout" in fl[0]["error"], str(fl))
    nested = {"cases": [
        {"name": "caseA", "status": "failed", "error": "401 unauthorized",
         "steps": [{"action": "request", "name": "登录", "status": "failed", "error": "401"}]},
        {"name": "caseB", "status": "success", "steps": []},
    ]}
    nl = rc.extract_failures(nested)
    check("套件嵌套递归提取", len(nl) == 2 and any("401" in x["error"] for x in nl), str(nl))

    # ---------- 2. 根因分析 ----------
    section("2. 根因分析（规则 / mock LLM / LLM 降级）")
    rb = rc.rule_based_rootcause([{"error": "element.click Timeout 10000ms"}])
    check("超时规则分类", rb["classification"] == "ui_timeout", rb)
    rb_auth = rc.rule_based_rootcause([{"error": "HTTP 403 Forbidden"}])
    check("鉴权规则分类", rb_auth["classification"] == "auth", rb_auth)
    rb_net = rc.rule_based_rootcause([{"error": "ECONNREFUSED 127.0.0.1:8399"}])
    check("网络规则分类", rb_net["classification"] == "network", rb_net)

    class _FakeLLM:
        def chat_json(self, system, user):
            return {"classification": "产品Bug", "root_cause": "按钮文案变更",
                    "fix_suggestion": "更新定位器", "related_defect_ids": [11, "12"]}

    ok = rc.analyze_rootcause([{"error": "assert expected 'A' got 'B'"}], llm=_FakeLLM())
    check("mock LLM 走通并落 llm_raw", ok["classification"] == "产品Bug"
          and ok["related_defect_ids"] == [11, 12] and bool(ok["llm_raw"]), ok)

    class _BrokenLLM:
        def chat_json(self, system, user):
            raise RuntimeError("no api key")

    fb = rc.analyze_rootcause([{"error": "element.click Timeout 5000ms"}], llm=_BrokenLLM())
    check("LLM 报错降级规则模板", fb["classification"] == "ui_timeout"
          and "未调用 LLM" in fb["llm_raw"], fb)
    none_rc = rc.analyze_rootcause([], llm=_FakeLLM())
    check("无失败步骤", none_rc["classification"] == "no_failure", none_rc)

    # ---------- 3. RootCause CRUD / 确认写回 ----------
    section("3. m.RootCause 写库 / 列表 / 确认写回")
    db, pid = _make_db()
    run_row = m.AssetRun(project_id=pid, target_type="ui_case", target_id=1,
                         engine="playwright", status="failed",
                         steps=[{"action": "click", "status": "failed",
                                 "error": "Timeout waiting for element"}],
                         summary="1 失败")
    db.add(run_row); db.commit(); db.refresh(run_row)

    # 确认确认写回：替换 writeback 为 spy
    calls: dict = {}
    def _spy_wb(database, project_id, task_id, kind, failure):
        calls["called"] = True
        calls["args"] = (project_id, task_id, kind, failure)
    orig_wb = rc._wb_add_failure
    rc._wb_add_failure = _spy_wb
    try:
        created = rc.analyze_run(run_row.id, db=db, user=_USER)
        check("analyze 落库 RootCause", created["id"] > 0 and created["classification"] == "ui_timeout", str(created))
        lst = rc.list_root_causes(project_id=pid, db=db, user=_USER)
        check("列表按 project 过滤", any(x["id"] == created["id"] for x in lst))
        conf = rc.confirm_root_cause(created["id"], db=db, user=_USER)
        check("确认 human_confirmed", conf["human_confirmed"] is True)
        check("确认触发 writeback spy", calls.get("called") is True
              and calls["args"][0] == pid and calls["args"][1] == run_row.id, str(calls))
    finally:
        rc._wb_add_failure = orig_wb

    # writeback 缺失时静默降级不报错
    rc._wb_add_failure = None
    try:
        rc.confirm_root_cause(created["id"], db=db, user=_USER)
        check("writeback 缺失静默降级", True)
    except Exception as e:  # noqa: BLE001
        check("writeback 缺失静默降级", False, str(e))
    finally:
        rc._wb_add_failure = orig_wb

    # ---------- 4. mixed 套件编排（mock api/ui，验证变量传递） ----------
    section("4. mixed 套件：API→UI 变量映射传递")
    orig_api = rc._do_api_run
    orig_ui = rc._do_ui_suite
    captured: dict = {}
    rc._do_api_run = lambda database, cid, **kwargs: {"status": "passed", "variables": {"token": "TK123", "uid": "7"}}
    async def _fake_ui(database, suite, pool, trigger_by, **kwargs):
        captured["pool"] = dict(pool)
        return {"status": "success", "passed": 2, "failed": 0, "total": 2,
                "cases": [], "variables": pool, "degraded": False}
    rc._do_ui_suite = _fake_ui
    try:
        api_case = m.ApiCase(project_id=pid, name="登录",
                             steps=[{"type": "request", "name": "登录", "method": "POST",
                                     "path": "/login"}], version=1, status="enabled")
        db.add(api_case)
        ui_case = m.UiCase(project_id=pid, name="已审批 UI", status="enabled",
                           steps=[{"action": "goto", "params": {"url": "https://app.test"}}],
                           variables={}, engine="playwright")
        ui_case.content_hash = rc.ui_orch._hash_case(ui_case)
        ui_case.review = {"decision": "approved", "reviewed_by": "qa",
                          "content_hash": ui_case.content_hash}
        db.add(ui_case); db.flush()
        suite_row = m.UiSuite(project_id=pid, name="登录态登录后套件", case_ids=[ui_case.id],
                              variables={"base_url": "https://app"}, engine="playwright")
        db.add(suite_row); db.commit(); db.refresh(suite_row)
        body = {"project_id": pid, "api_case_id": api_case.id, "ui_suite_id": suite_row.id,
                "confirm_write_scope": True, "base_url": "http://127.0.0.1:9",
                "mappings": [{"from_api_var": "token", "to_ui_var": "token"}]}
        out = asyncio.run(rc.run_mixed_suite(body, db=db, user=_USER))
        check("mixed 跑通", out["status"] == "success" and out["api_status"] == "passed", str(out))
        check("变量注入到 UI 变量池", captured["pool"].get("token") == "TK123", str(captured))
        check("injected_variables 响应掩码且不回传明文",
              out["injected_variables"] == {"token": "********"} and
              "TK123" not in str(out), str(out))
        # asset_runs 写了一条 mixed
        mixed_run = db.query(m.AssetRun).filter_by(target_type="mixed").first()
        check("mixed 写一条运行记录", mixed_run is not None and mixed_run.failed == 0)

        # 执行器抛错 → 落 error，不 500、不留 running、不假绿
        def _boom(database, cid, **kwargs):
            raise RuntimeError("api engine import missing TK123")
        rc._do_api_run = _boom
        out2 = asyncio.run(rc.run_mixed_suite(body, db=db, user=_USER))
        check("api 执行器异常→error、gate 阻断且异常消息不回传密钥",
              out2.get("status") == "error" and out2.get("degraded") is True and
              out2.get("gate_passed") is False and "TK123" not in str(out2), str(out2))
    finally:
        rc._do_api_run = orig_api
        rc._do_ui_suite = orig_ui

    # 纯函数：映射
    section("4b. build_injected_variables 纯函数")
    inj = rc.build_injected_variables({"a": 1, "b": 2}, [{"from_api_var": "a", "to_ui_var": "TOKEN"},
                                                         {"from_api_var": "missing", "to_ui_var": "X"}])
    check("只映射存在的变量", inj == {"TOKEN": 1}, str(inj))

    # ---------- 5. explorer 指令→步骤翻译 ----------
    section("5. 指令→步骤翻译")
    s_click = rc.instruction_to_steps('点击"登录"按钮', "https://app.test")
    check("点击指令→goto+click", s_click[0]["action"] == "goto"
          and s_click[0]["params"]["url"] == "https://app.test"
          and any(x["action"] == "click" and x["target"]["locator_value"] == "登录" for x in s_click),
          str(s_click))
    s_input = rc.instruction_to_steps('在用户名输入"admin"')
    inp = [x for x in s_input if x["action"] == "input"][0]
    check("输入指令→input value", inp["params"]["value"] == "admin", str(inp))
    s_assert = rc.instruction_to_steps('断言页面显示"欢迎"')
    ast = [x for x in s_assert if x.get("assert")]
    check("断言指令→text_visible", ast and ast[-1]["assert"]["type"] == "text_visible"
          and ast[-1]["assert"]["expected"] == "欢迎", str(s_assert))
    s_nav = rc.instruction_to_steps('打开 https://x.io/home 并登录')
    check("指令内 URL 覆盖 base", s_nav[0]["action"] == "goto"
          and s_nav[0]["params"]["url"] == "https://x.io/home", str(s_nav))
    # 翻译出的步骤必须通过 uiengine 校验
    from web import uiengine as _ue
    all_steps = s_click + s_input + s_assert + s_nav
    errs = _ue.validate_steps(all_steps)
    check("翻译步骤通过 uiengine.validate_steps", not errs, str(errs))

    # ---------- 6. explorer ui_service 不可达降级 ----------
    section("6. explorer ui_service 不可达降级")
    orig_post = rc.ui_orch._post_ui
    async def _down(path, payload, timeout=90):
        return {"status": "degraded", "degraded": True, "error": "ui_service 连接拒绝"}
    rc.ui_orch._post_ui = _down
    try:
        res = asyncio.run(rc.explorer_run({"base_url": "https://app.test",
                                           "instruction": '点击"登录"'}, db=db, user=_USER))
        check("explorer 不可达→{ok:false,degraded:true}", res.get("ok") is False
              and res.get("degraded") is True and res.get("translated_steps"), str(res))
    finally:
        rc.ui_orch._post_ui = orig_post

    # ---------- 汇总 ----------
    print(f"\n========== 结果：{_PASS} 通过 / {_FAIL} 失败 ==========")
    sys.exit(0 if _FAIL == 0 else 1)


if __name__ == "__main__":
    main()
