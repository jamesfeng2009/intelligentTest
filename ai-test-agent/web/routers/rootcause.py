"""P2 差异化能力：失败根因 LLM 分析闭环 / API→UI 跨链路混合套件 / Midscene 对话式探索调试台。

自动挂载到 /api（见 web/app.py 的 router 自动发现；本文件为唯一新增后端文件，不改 app.py）。

三块能力：
1) 失败分类 → LLM 根因 → 修复建议 → 人工确认写回缺陷库（m.RootCause + knowledge.writeback）。
   - POST /api/root-causes/analyze/{run_id}：读 asset_runs.steps 里失败步骤，调 LLM 给根因；
     无 LLM key / LLM 报错时降级为规则化根因模板（llm_raw 标注“未调用 LLM”），不报错。
   - GET  /api/root-causes?project_id= 列表；
   - POST /api/root-causes/{id}/confirm → human_confirmed=true 并写回缺陷库（writeback 不可用时静默降级）。
   - 安全：LLM 输出只存文本，绝不作为代码执行。
2) API→UI 跨链路混合套件（登录态注入）：
   - POST /api/mixed/suite：先跑 API 用例拿 variables，按 mappings 注入 UI 套件变量，再跑 UI 套件；
     全程写一条 asset_runs(target_type="mixed")。api/ui 执行不可达时优雅降级，不 500。
3) Midscene 对话式探索调试台：
   - POST /api/explorer/run：一句话指令 → 最小 UI 步骤（goto + click/input/assert 近似）→ 调
     ui_service /api/ui/run_steps，回传该步截图与结果。ui_service 不可达时 {ok:false, degraded:true}。

本模块大量函数为纯函数 / 可注入函数，便于 tools/verify_rootcause.py 离线单测。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import api_assets
from .. import models as m
from .. import uiengine
from ..db import get_session
from .auth import require_role

router = APIRouter()

# ui_service 调用复用 ui_orch 的连接封装（不可达即返回 degraded 结构，不抛异常）
from . import ui_orch  # noqa: E402

# API 用例执行内核复用 api_core 的序列化/收集纯函数（不改 api_core.py，只复用）
from . import api_core  # noqa: E402
from agents import api_flow  # noqa: E402

# 缺陷库写回雏形（knowledge/writeback.py）可能由并行 shard 提供；缺失/报错一律静默降级
try:  # pragma: no cover - 取决于并行 shard 是否落盘
    from knowledge.writeback import add_failure_entry as _wb_add_failure  # type: ignore
except Exception:  # noqa: BLE001
    _wb_add_failure = None


# ======================================================================================
# 纯函数区（离线可测）
# ======================================================================================

def _walk_failures(node: Any, out: list[dict]) -> None:
    """递归遍历运行 steps（兼容扁平 UI 步骤 / API 步骤记录 / 套件 case_results 嵌套结构）。

    收集所有 status==failed 的节点为 {seq,name,action,error}。
    """
    if isinstance(node, dict):
        if str(node.get("status") or "").lower() == "failed":
            out.append({
                "seq": node.get("seq"),
                "name": str(node.get("name") or node.get("action") or "step"),
                "action": str(node.get("action") or ""),
                "error": str(node.get("error") or node.get("message")
                             or node.get("error_message") or node.get("failure") or ""),
            })
        for k in ("steps", "children", "cases"):
            v = node.get(k)
            if isinstance(v, list):
                for c in v:
                    _walk_failures(c, out)
    elif isinstance(node, list):
        for c in node:
            _walk_failures(c, out)


def extract_failures(steps: Any) -> list[dict]:
    out: list[dict] = []
    _walk_failures(steps, out)
    return out


def rule_based_rootcause(failures: list[dict]) -> dict:
    """无 LLM 时基于错误特征给规则化根因模板。"""
    blob = " ".join((f.get("error") or "") + " " + (f.get("name") or "") for f in failures).lower()
    n = len(failures)
    if any(k in blob for k in ("timeout", "timed out", "超时", "timeouterror", "waitfor")):
        classification = "ui_timeout"
        root = "UI 元素等待/定位超时：目标元素未在超时窗口内出现，或定位器已失效（DOM 变更/动态渲染延迟）。"
        fix = "核对定位器是否仍指向真实元素、是否需要等待网络/动画完成；必要时调大该步 timeout_ms 或改为文本/role 语义定位。"
    elif any(k in blob for k in ("econn", "err_", "net::", "connect", "unreachable", "refused", "不可达", "拒绝连接")):
        classification = "network"
        root = "目标地址不可达：base_url/接口地址错误、服务未启动或网络/代理不通。"
        fix = "确认被测环境与 base_url 正确、目标服务已启动，并检查本机网络/代理配置。"
    elif any(k in blob for k in ("401", "403", "unauthorized", "forbidden", "未授权", "未登录", "鉴权")):
        classification = "auth"
        root = "鉴权/登录态失效：接口或页面返回 401/403，注入的 token/cookie 已过期或未成功传递。"
        fix = "检查 API 提取变量 → UI 登录态注入链路是否正确、token 是否在有效期内；必要时在前置步骤重新登录。"
    elif any(k in blob for k in ("404", "not found", "405", "not_found")):
        classification = "not_found"
        root = "接口/页面不存在：路径或路由已变更（404/405）。"
        fix = "核对请求路径与页面路由是否随版本变更，更新用例中的 path / goto URL。"
    elif any(k in blob for k in ("assert", "断言", "expected", "期望", "actual", "实际", "to be", "expected:")):
        classification = "assertion"
        root = "断言失败：实际结果与预期不符（数据准备、环境数据或产品行为变更）。"
        fix = "对照失败步骤的 expected/actual 差异，判断是真实缺陷还是测试数据/预期需更新。"
    elif n == 0:
        classification = "no_failure"
        root = "运行记录中未发现失败步骤，无需根因分析。"
        fix = "无需处理；如需复核请检查运行汇总状态。"
    else:
        classification = "unknown"
        root = f"未自动识别的失败（共 {n} 步失败）：错误信息不足以归类，需人工查看日志。"
        fix = "结合步骤 error/logs 人工定位；可尝试更换更语义化的定位器或补充前置数据准备。"
    return {
        "classification": classification,
        "root_cause": root,
        "fix_suggestion": fix,
        "related_defect_ids": [],
    }


def analyze_rootcause(failures: list[dict], context: str = "",
                      llm: Any | None = None) -> dict:
    """对失败步骤做根因分析。

    llm 为 None 时用 create_llm()；无 key / 调用报错时自动降级规则化模板，
    llm_raw 标注降级原因。返回 {classification, root_cause, fix_suggestion,
    related_defect_ids, llm_raw}。LLM 输出只作文本存储，不执行。
    """
    if not failures:
        rc = rule_based_rootcause([])
        return {**rc, "llm_raw": "无失败步骤，规则化生成"}

    err_blob = "\n".join(
        f"- [{f.get('action') or 'step'}] {f.get('name')}: {f.get('error') or '(无错误信息)'}"
        for f in failures[:10]
    )
    system = (
        "你是资深测试架构师。根据 UI/API 自动化失败步骤的错误信息，输出根因分析。"
        "只输出 JSON，字段：classification(脚本问题/产品Bug/环境问题/数据问题/登录态失效/未知), "
        "root_cause(一句话根因), fix_suggestion(可执行修复建议), "
        "related_defect_ids(数组，无则空数组)。不要执行任何代码，只做文本分析。"
    )
    user = f"上下文：{context or '(无)'}\n失败步骤：\n{err_blob}"

    try:
        if llm is None:
            from core.llm import create_llm
            llm = create_llm(role="main")
        raw = llm.chat_json(system, user) if hasattr(llm, "chat_json") else None
        if not isinstance(raw, dict):
            raise ValueError("LLM 未返回 dict")
        # mock/降级模型可能返回无关结构（如 {"text": "..."}）：缺少关键字段即视为不可用
        if not (raw.get("classification") and raw.get("root_cause")):
            raise ValueError("LLM 返回缺少 classification/root_cause 字段")
        return {
            "classification": str(raw.get("classification") or "unknown")[:64],
            "root_cause": str(raw.get("root_cause") or "")[:2000],
            "fix_suggestion": str(raw.get("fix_suggestion") or "")[:2000],
            "related_defect_ids": [int(x) for x in (raw.get("related_defect_ids") or [])
                                   if str(x).lstrip("-").isdigit()],
            "llm_raw": str(raw)[:8000],
        }
    except Exception as e:  # noqa: BLE001  无 key / mock / 网络错误 → 规则化降级
        rc = rule_based_rootcause(failures)
        rc["llm_raw"] = f"未调用 LLM（降级：{type(e).__name__}: {e}）"
        return rc


# ---------------------------------------------------------------- 对话式探索：指令→步骤翻译

_QUOTED_RE = re.compile(r'[“"‘\'「『]([^”"’」』\s]{1,60})[”"’」』]')
_URL_RE = re.compile(r'https?://[^\s，。、；;"\'“”]+')


def _extract_quoted(text: str) -> list[str]:
    return _QUOTED_RE.findall(text)


def _strip_verb(text: str) -> str:
    t = re.sub(r'(点击|点一下|点|选中|按下|悬停|hover)', '', text)
    t = re.sub(r'(输入|填写|填入|键入|input)', '', t, flags=re.IGNORECASE)
    t = re.sub(r'(按钮|链接|link|button|元素)', '', t, flags=re.IGNORECASE)
    return t.strip(" ，。、：:")


def instruction_to_steps(instruction: str, base_url: str = "") -> list[dict]:
    """把“一句话指令”翻译成一组最小可执行 UI 步骤（goto + click/input/assert 近似）。

    纯函数、确定性、离线可测；产出步骤通过 uiengine.validate_steps 校验。
    """
    steps: list[dict] = []
    text = (instruction or "").strip()
    urls = _URL_RE.findall(text)
    quotes = _extract_quoted(text)

    # 1) 导航：指令里含 URL 就 goto 该 URL，否则用入参 base_url
    nav_url = urls[0] if urls else (base_url or "")
    if nav_url:
        steps.append({"action": "goto", "params": {"url": nav_url},
                      "on_fail": "abort", "timeout_ms": 20000})

    # 2) 意图识别（优先级：导航 > 点击 > 输入 > 断言 > 兜底等待）
    is_click = re.search(r'(点击|点一下|点|选中|按下|click)', text, re.IGNORECASE)
    is_input = re.search(r'(输入|填写|填入|键入|input)', text, re.IGNORECASE)
    is_assert = re.search(r'(断言|验证|检查|看到|显示|应该|是否存在|assert|expect|verify)',
                          text, re.IGNORECASE)

    if is_click:
        target_text = quotes[0] if quotes else _strip_verb(text) or "body"
        steps.append({"action": "click",
                      "target": {"locator_type": "text", "locator_value": target_text},
                      "on_fail": "continue", "timeout_ms": 10000})
    elif is_input:
        # 引号内容通常是要输入的“值”；字段名从去掉引号内容与动词后的剩余文本推断
        value = quotes[0] if quotes else ""
        if not value:
            vm = re.search(r'(为|是|等于|[:=])\s*["“\'\"]?([^"”\'\"，。\s]{1,80})', text)
            value = vm.group(2) if vm else ""
        field_text = text
        for q in quotes:
            field_text = field_text.replace(q, "")
        field_text = _strip_verb(field_text) or "输入框"
        steps.append({"action": "input",
                      "target": {"locator_type": "text", "locator_value": field_text},
                      "params": {"value": value},
                      "on_fail": "continue", "timeout_ms": 10000})
    elif is_assert:
        expected = quotes[0] if quotes else _strip_verb(text) or ""
        steps.append({"action": "wait", "params": {"ms": 800},
                      "assert": {"type": "text_visible", "expected": expected},
                      "on_fail": "continue", "timeout_ms": 10000})
    else:
        # 兜底：等待页面稳定后确认 body 存在
        steps.append({"action": "wait", "params": {"ms": 1000},
                      "assert": {"type": "element_exists", "expected": "body"},
                      "on_fail": "continue", "timeout_ms": 10000})
    return steps


# ---------------------------------------------------------------- 混合套件：变量映射

def build_injected_variables(api_variables: dict, mappings: list[dict]) -> dict:
    """按 {from_api_var, to_ui_var} 把 API 提取变量映射为 UI 套件变量。"""
    out: dict[str, Any] = {}
    for mp in mappings or []:
        if not isinstance(mp, dict):
            continue
        src = mp.get("from_api_var")
        dst = mp.get("to_ui_var")
        if not isinstance(src, str) or not src.strip():
            raise HTTPException(400, "mappings.from_api_var 必须是非空字符串")
        if not isinstance(dst, str) or not dst.strip():
            raise HTTPException(400, "mappings.to_ui_var 必须是非空字符串")
        if src in (api_variables or {}):
            out[dst] = api_variables[src]
    return out


# ======================================================================================
# 内部执行器（可被测试 monkeypatch，从而离线验证编排与变量传递）
# ======================================================================================

def _do_api_run_scoped(db: Session, api_case_id: int, project_id: int,
                       body: dict | None = None, user: dict | None = None) -> dict:
    """mixed 入口先校验项目，再调用可被测试替换的执行器。"""
    case = db.get(m.ApiCase, api_case_id)
    if case is None or case.project_id != project_id:
        raise HTTPException(404, "API 用例不存在")
    return _do_api_run(db, api_case_id, body=body, user=user)


def _preflight_api_execution(db: Session, o: m.ApiCase, body: dict,
                            user: dict) -> dict:
    """解析并校验 API 运行时；不发请求，供 mixed 在创建 AssetRun 前整批预检。"""
    api_core._validate_case_payload_types({
        "steps": o.steps, "setup_steps": o.setup_steps, "teardown_steps": o.teardown_steps,
        "variables": o.variables, "cleanup_policy": o.cleanup_policy,
        "resource_plan": o.resource_plan})
    api_core._validate_all_case_refs(db, o.project_id, {
        "steps": o.steps, "setup_steps": o.setup_steps, "teardown_steps": o.teardown_steps},
        endpoint_id=o.endpoint_id or 0, environment_id=o.environment_id or 0)
    raw_env = body.get("environment_id")
    run_env_id = api_assets.parse_int(0 if raw_env in (None, "") else raw_env,
                                     "environment_id")
    raw_auth = body.get("auth_id")
    run_auth_id = api_assets.parse_int(0 if raw_auth in (None, "") else raw_auth,
                                      "auth_id")
    if not run_auth_id and o.steps:
        first = (o.steps[0] or {}) if isinstance(o.steps[0], dict) else {}
        run_auth_id = api_assets.parse_int(first.get("auth_ref") or 0, "auth_ref")
    env, pool, env_id, _snapshot = api_core._resolve_api_runtime(
        db, o.project_id, run_env_id, body.get("base_url") or "", run_auth_id,
        body.get("variables") or {}, case=o, user=user)
    endpoints_by_id = api_core._load_case_endpoints(db, o)
    api_core._apply_endpoint_runtime(env, o, endpoints_by_id)
    if not env.get("base_url") and not any(
            (n or {}).get("path", "").startswith("http") for n in o.steps or []
            if isinstance(n, dict)):
        raise HTTPException(409, "未配置环境或 endpoint Base URL，已阻断；不会请求默认 demo 地址")
    if body.get("expected_content_hash") and body["expected_content_hash"] != o.content_hash:
        raise HTTPException(409, "API 用例内容已变化，请重新确认后执行")
    from web import test_data_policy as tdp
    missing = tdp.find_missing_variables(api_core._case_dict(o, for_execution=True), pool)
    if missing:
        raise HTTPException(409, {"code": "missing_variables",
                                   "message": missing[0].get("reason") or "缺少必需变量",
                                   "details": missing})
    return {"env": env, "pool": pool, "env_id": env_id, "snapshot": _snapshot,
            "endpoints_by_id": endpoints_by_id}


def _do_api_run(db: Session, api_case_id: int, body: dict | None = None,
                user: dict | None = None) -> dict:
    """内部执行 API；环境/引用/写策略与普通 API 运行保持一致。"""
    body = body or {}
    user = user or {"username": "internal", "role": "admin"}
    o = db.get(m.ApiCase, api_case_id)
    if o is None:
        raise HTTPException(404, "API 用例不存在")
    prepared = _preflight_api_execution(db, o, body, user)
    env, pool, env_id = prepared["env"], prepared["pool"], prepared["env_id"]
    endpoints_by_id = prepared["endpoints_by_id"]

    from web import test_data_policy as tdp
    env_row = db.get(m.ApiEnvironment, env_id) if env_id else None
    project = api_assets.get_project(db, o.project_id, user=user)
    environment_type = tdp.environment_kind(env_row, body.get("base_url") or "")
    confirmed_write = body.get("confirm_write_scope") is True or body.get("allow_cleanup") is True
    lifecycle_case = bool(o.setup_steps or o.teardown_steps or o.cleanup_policy or o.resource_plan)
    cleanup_audit: list[dict] = []
    cookie_sender = tdp.make_cookie_sender(api_flow.default_sender)
    common = dict(db=db, project=project, env_row=env_row,
                  environment_type=environment_type, confirmed_write=confirmed_write,
                  case_id=o.id, actor=user.get("username", ""), audit=cleanup_audit,
                  lifecycle_case=lifecycle_case)
    sender = tdp.make_sender(cookie_sender, phase="main", **common)
    setup_sender = tdp.make_sender(cookie_sender, phase="setup", **common)
    cleanup_sender = tdp.make_sender(
        cookie_sender, phase="teardown", **{**common, "confirmed_write": confirmed_write and
                                           bool((o.cleanup_policy or {}).get("enabled", True))})
    evidence = api_flow.run_case(
        api_core._case_dict(o, for_execution=True), endpoints_by_id=endpoints_by_id,
        env=env, variable_pool=pool, variables_resolved=True, sender=sender,
        setup_sender=setup_sender, cleanup_sender=cleanup_sender)
    evidence["cleanup_audit"] = tdp.complete_audit_results(cleanup_audit, evidence)
    return evidence


async def _do_ui_suite(db: Session, suite: m.UiSuite, pool: dict, trigger_by: str,
                       body: dict | None = None, user: dict | None = None,
                       enforce_review: bool = False) -> dict:
    """用给定变量池执行 UI 套件（复用 ui_orch 的连接/证据封装），不另写 asset_runs。

    HTTP mixed 必须传 enforce_review=True；Hermes 已在工具层完成人工确认，
    但仍执行相同的项目归属检查。浏览器边界与证据脱敏保持一致。
    """
    body = body or {}
    user = user or {"username": trigger_by, "role": "admin"}
    case_results: list[dict] = []
    total = passed = failed = errors = timeouts = blocked = 0
    run_secrets = api_assets.collect_secret_values(suite.variables or {})
    # mixed 的 pool 含 API→UI 交接值；即使映射名是 ui_generic，也按敏感交接值清洗。
    for key, value in (pool or {}).items():
        if key != "base_url" and isinstance(value, (str, int, float)) and value not in (None, ""):
            run_secrets.add(str(value))
    degraded = False
    case_ids = [int(x) for x in (suite.case_ids or [])]
    if case_ids:
        owned_cases = db.query(m.UiCase).filter(
            m.UiCase.project_id == suite.project_id, m.UiCase.id.in_(case_ids)).all()
        if len(owned_cases) != len(set(case_ids)):
            raise HTTPException(409, "混合套件引用了不存在或其他项目的 UI 用例，拒绝执行")
    for cid in case_ids:
        c = db.get(m.UiCase, cid)
        if c is None or c.project_id != suite.project_id:
            raise HTTPException(409, f"UI 用例 #{cid} 不存在或不属于当前项目，拒绝执行")
        if enforce_review and not ui_orch._review_enabled(c):
            raise HTTPException(409, {"code": "ui_review_required",
                                       "message": f"UI 用例 #{cid} 尚未审批或内容已变化",
                                       "case_id": cid})
        if enforce_review and body.get("ui_case_content_hashes"):
            hashes = body["ui_case_content_hashes"]
            if not isinstance(hashes, dict):
                raise HTTPException(400, "ui_case_content_hashes 必须是对象")
            expected = hashes.get(str(cid))
            if expected is not None and not isinstance(expected, str):
                raise HTTPException(400, f"UI 用例 #{cid} 的 content hash 必须是字符串")
            if expected not in (None, "") and expected != c.content_hash:
                raise HTTPException(409, f"UI 用例 #{cid} 内容已变化，请重新确认后执行")
        run_secrets.update(api_assets.collect_secret_values(
            {"variables": c.variables or {}, "steps": c.steps or []}))
        case_pool = dict(pool)
        if c.api_setup_case_ids:
            # 与普通 UI 套件一致：setup 失败必须阻断该 UI 用例，不能跳过 setup。
            _links, setup_vars = ui_orch._run_api_setup(db, c, body, user)
            # setup 提取变量只注入当前用例，不能污染同套件后续用例。
            case_pool.update(setup_vars)
        merged = {**case_pool, **(c.variables or {})}
        steps = uiengine.apply_vars(c.steps or [], merged)
        base_url = uiengine.apply_vars(ui_orch._derive_base_url(c), merged)
        result = await ui_orch._post_ui("/api/ui/run_steps", {
            "task_id": f"mixed-{suite.id}-case-{c.id}", "base_url": base_url,
            "steps": steps, "engine": suite.engine or c.engine, "browser": c.browser,
            "timeout": 120000,
        })
        step_results = result.get("steps") or []
        run_secrets.update(api_assets.collect_secret_values(step_results))
        ui_orch._ingest_evidence(db, int(suite.project_id), step_results, None)
        c_status = result.get("status") or "error"
        c_passed = sum(1 for x in step_results if x.get("status") == "passed")
        c_failed = sum(1 for x in step_results if x.get("status") == "failed")
        c_errors = sum(1 for x in step_results if x.get("status") in ("error", "cancelled"))
        c_timeouts = sum(1 for x in step_results if x.get("status") == "timeout")
        c_blocked = sum(1 for x in step_results if x.get("status") == "blocked")
        if not step_results and c_status in ("success", "passed"):
            c_status = "blocked"; c_blocked = 1
            step_results = [{"name": c.name, "status": "blocked", "error": "无步骤证据"}]
        elif not step_results and c_status not in ("skipped",):
            c_status = "error"; c_errors = 1
            step_results = [{"name": c.name, "status": "error",
                             "error": result.get("error") or "无步骤执行证据"}]
        if c_timeouts:
            c_status = "timeout"
        elif c_errors:
            c_status = "error"
        elif c_blocked:
            c_status = "blocked"
        elif c_failed:
            c_status = "failed"
        elif c_status in ("error", "timeout", "blocked") and not (c_errors or c_timeouts or c_blocked):
            if c_status == "timeout": c_timeouts = 1
            elif c_status == "blocked": c_blocked = 1
            else: c_errors = 1
        c_total = c_passed + c_failed + c_errors + c_timeouts
        total += c_total; passed += c_passed; failed += c_failed
        errors += c_errors; timeouts += c_timeouts; blocked += c_blocked
        if result.get("degraded"):
            degraded = True
        for x in step_results:
            ext = x.get("extracted")
            if isinstance(ext, dict):
                pool.update({str(k): v for k, v in ext.items()})
                run_secrets.update(str(v) for v in ext.values()
                                   if isinstance(v, (str, int, float)) and v not in (None, ""))
        case_results.append({"case_id": c.id, "name": c.name, "status": c_status,
                             "passed": c_passed, "failed": c_failed, "error": c_errors,
                             "timeout": c_timeouts, "blocked": c_blocked, "total": c_total,
                             "steps": step_results,
                             "error_message": result.get("error") or ""})
        if c_status not in ("success", "passed") and suite.pre_fail_skip:
            case_results.append({"case_id": None, "name": "(后续用例因前置失败跳过)",
                                 "status": "skipped", "error": ""})
            break
    if timeouts:
        status = "timeout"
    elif errors or (degraded and not passed):
        status = "error"
    elif blocked or not total:
        status = "blocked"
    elif failed:
        status = "failed"
    else:
        status = "success"
    return {"status": status, "passed": passed, "failed": failed, "error": errors,
            "timeout": timeouts, "blocked": blocked, "total": total,
            "cases": api_assets.redact_evidence(case_results, secrets=run_secrets),
            "degraded": degraded}


# ======================================================================================
# 路由
# ======================================================================================

def _rc_dict(r: m.RootCause) -> dict:
    return {
        "id": r.id, "project_id": r.project_id, "run_id": r.run_id,
        "failure_ref": r.failure_ref, "classification": r.classification,
        "root_cause": r.root_cause, "fix_suggestion": r.fix_suggestion,
        "related_defect_ids": r.related_defect_ids or [],
        "llm_raw": r.llm_raw, "human_confirmed": bool(r.human_confirmed),
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


@router.post("/root-causes/analyze/{run_id}")
def analyze_run(run_id: int, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "w"))):
    run = db.get(m.AssetRun, run_id)
    if run is None:
        raise HTTPException(404, "运行记录不存在")
    from .. import api_assets
    if not run.project_id and user.get("role") != "admin":
        raise HTTPException(404, "运行记录缺少可识别的项目归属")
    if run.project_id:
        api_assets.get_project(db, run.project_id, user=user)
    failures = extract_failures(run.steps or [])
    ctx = f"运行类型={run.target_type} 目标={run.target_id} 状态={run.status} 摘要={run.summary}"
    result = analyze_rootcause(failures, context=ctx)
    rc = m.RootCause(
        project_id=run.project_id, run_id=run.id,
        failure_ref=f"{run.target_type}#{run.target_id}",
        classification=result["classification"],
        root_cause=result["root_cause"],
        fix_suggestion=result["fix_suggestion"],
        related_defect_ids=result["related_defect_ids"],
        llm_raw=result.get("llm_raw", ""),
    )
    db.add(rc); db.commit(); db.refresh(rc)
    return _rc_dict(rc)


@router.get("/root-causes")
def list_root_causes(project_id: int | None = None,
                     db: Session = Depends(get_session),
                     user: dict = Depends(require_role("task", "r"))):
    from .. import api_assets
    allowed = api_assets.accessible_project_ids(db, user)
    if user.get("role") == "admin":
        allowed = [*allowed, 0]
    q = db.query(m.RootCause).filter(m.RootCause.project_id.in_(allowed or [-1])) \
        .order_by(m.RootCause.id.desc())
    if project_id:
        api_assets.get_project(db, project_id, user=user)
        q = q.filter_by(project_id=project_id)
    return [_rc_dict(r) for r in q.limit(300).all()]


@router.post("/root-causes/{rc_id}/confirm")
def confirm_root_cause(rc_id: int, db: Session = Depends(get_session),
                      user: dict = Depends(require_role("task", "w"))):
    rc = db.get(m.RootCause, rc_id)
    if rc is None:
        raise HTTPException(404, "根因记录不存在")
    from .. import api_assets
    if not rc.project_id and user.get("role") != "admin":
        raise HTTPException(404, "根因记录缺少可识别的项目归属")
    if rc.project_id:
        api_assets.get_project(db, rc.project_id, user=user, write=True)
    rc.human_confirmed = True
    db.commit()
    # 写回缺陷库：writeback 雏形不可用 / 报错时静默降级，不阻断确认
    if _wb_add_failure is not None:
        try:
            _wb_add_failure(
                db, rc.project_id, rc.run_id,
                rc.classification or "failure",
                {"root_cause": rc.root_cause, "fix_suggestion": rc.fix_suggestion,
                 "failure_ref": rc.failure_ref, "confirmed_by": user.get("username", "")},
            )
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
    return {**_rc_dict(rc), "writeback": bool(_wb_add_failure is not None)}


# ---------------------------------------------------------------- 混合套件

@router.post("/mixed/suite")
async def run_mixed_suite(body: dict = Body(...), db: Session = Depends(get_session),
                          user: dict = Depends(require_role("task", "w"))):
    project_id = api_assets.body_int(body, "project_id")
    api_case_id = api_assets.body_int(body, "api_case_id", minimum=1)
    ui_suite_id = api_assets.body_int(body, "ui_suite_id", minimum=1)
    mappings = body.get("mappings", [])
    if mappings is None:
        mappings = []
    if not isinstance(mappings, list) or any(not isinstance(x, dict) for x in mappings):
        raise HTTPException(400, "mappings 必须是对象数组")
    for index, mapping in enumerate(mappings):
        for field in ("from_api_var", "to_ui_var"):
            if not isinstance(mapping.get(field), str) or not mapping[field].strip():
                raise HTTPException(400, f"mappings[{index}].{field} 必须是非空字符串")
    if "variables" in body and body.get("variables") is not None and \
            not isinstance(body.get("variables"), dict):
        raise HTTPException(400, "variables 必须是对象")
    if "base_url" in body and body.get("base_url") not in (None, ""):
        if not isinstance(body["base_url"], str):
            raise HTTPException(400, "base_url 必须是字符串")
        from urllib.parse import urlparse
        if urlparse(body["base_url"]).scheme not in ("http", "https"):
            raise HTTPException(400, "base_url 仅允许 http/https")
    ui_hashes = body.get("ui_case_content_hashes")
    if ui_hashes is not None and not isinstance(ui_hashes, dict):
        raise HTTPException(400, "ui_case_content_hashes 必须是对象")
    api_assets.get_project(db, project_id, user=user, write=True)
    api_case = api_assets.get_owned(db, m.ApiCase, api_case_id, project_id, "API 用例",
                                    write=True, user=user)
    suite = api_assets.get_owned(db, m.UiSuite, ui_suite_id, project_id, "UI 套件",
                                write=True, user=user)

    # 所有归属、审批、内容与运行参数校验必须先于 API 请求和 AssetRun 创建。
    # 不能让 mixed 成为普通 API/UI 执行策略的旁路。
    from . import ui_orch
    ui_cases: list[m.UiCase] = []
    for index, raw_cid in enumerate(suite.case_ids or []):
        cid = api_assets.parse_int(raw_cid, "ui_suite.case_ids", minimum=1)
        case = db.get(m.UiCase, cid)
        if case is None or case.project_id != project_id:
            raise HTTPException(409, f"UI 套件第 {index + 1} 项不存在或不属于当前项目")
        if not ui_orch._review_enabled(case):
            reason = ("用例内容在评审后已变化，需重新审批" if (case.review or {}).get("content_hash")
                      else "用例尚未审批通过，不能进入 UI 回归")
            raise HTTPException(409, {"code": "ui_review_required",
                                      "message": f"UI 用例 #{cid}：{reason}",
                                      "case_id": cid})
        expected_hash = (ui_hashes or {}).get(str(cid)) if isinstance(ui_hashes, dict) else None
        if expected_hash is not None and not isinstance(expected_hash, str):
            raise HTTPException(400, f"UI 用例 #{cid} 的 content hash 必须是字符串")
        if expected_hash not in (None, "") and expected_hash != case.content_hash:
            raise HTTPException(409, f"UI 用例 #{cid} 内容已变化，请重新确认后执行")
        ui_cases.append(case)
    if not ui_cases:
        raise HTTPException(409, "UI 套件为空，拒绝执行 mixed")
    if body.get("api_content_hash") is not None and not isinstance(body.get("api_content_hash"), str):
        raise HTTPException(400, "api_content_hash 必须是字符串")
    if body.get("api_content_hash") and body["api_content_hash"] != api_case.content_hash:
        raise HTTPException(409, "API 用例内容已变化，请重新确认后执行")
    # 在任何外部请求前解析环境、鉴权、endpoint 与变量引用。
    mixed_body = {**body, "expected_content_hash": body.get("api_content_hash")}
    _preflight_api_execution(db, api_case, mixed_body, user)
    from ci.runner import _api_case_has_write, _api_setup_ids
    write_cases = [api_case]
    for ui_case in ui_cases:
        for setup_id in _api_setup_ids(ui_case):
            setup = api_assets.get_owned(db, m.ApiCase, setup_id, project_id,
                                         "API setup 用例", write=True, user=user)
            _preflight_api_execution(db, setup, mixed_body, user)
            write_cases.append(setup)
    if body.get("confirm_write_scope") is not True and any(
            _api_case_has_write(db, case) for case in write_cases):
        raise HTTPException(409, {"code": "write_scope_confirmation_required",
                                  "message": "mixed 范围包含写接口（含 UI API setup），"
                                             "必须显式 confirm_write_scope=true"})

    run = None
    try:
        # 1) 跑 API 用例拿 variables
        api_evidence = _do_api_run_scoped(db, api_case_id, project_id, mixed_body, user)
        api_variables = api_evidence.get("variables") or {}
        injected = build_injected_variables(api_variables, mappings)
        handoff_secrets = api_assets.collect_secret_values(api_variables)
        # mappings 可能把 token 改名为普通变量；所有实际交接值都按敏感数据处理。
        handoff_secrets.update(str(v) for v in injected.values()
                               if isinstance(v, (str, int, float)) and v not in (None, ""))

        run = m.AssetRun(
            project_id=int(project_id), target_type="mixed", target_id=int(ui_suite_id),
            engine=f"api+{suite.engine}", browser="chromium", status="running",
            trigger_type="manual", trigger_by=user.get("username", ""),
            started_at=datetime.now(),
        )
        db.add(run); db.commit(); db.refresh(run)

        # 2) API 变量按映射注入 UI 套件变量池
        pool: dict[str, Any] = {**(suite.variables or {}), **injected}
        ui_out = await _do_ui_suite(db, suite, pool, user.get("username", ""),
                                    body=mixed_body, user=user, enforce_review=True)

        api_status = str(api_evidence.get("status") or "error")
        if api_status not in ("passed", "success"):
            run.status = ("timeout" if api_status == "timeout" else
                          "blocked" if api_status == "blocked" else
                          "error" if api_status in ("error", "degraded") else "failed")
        else:
            run.status = ui_out["status"]
        run.total = int(ui_out.get("total") or 0) + int(api_evidence.get("total") or 0)
        run.passed = int(ui_out.get("passed") or 0) + int(api_evidence.get("passed") or 0)
        run.failed = int(ui_out.get("failed") or 0) + int(api_evidence.get("failed") or 0)
        run.error = int(ui_out.get("error") or 0) + int(api_evidence.get("error") or 0)
        run.timeout = int(ui_out.get("timeout") or 0) + int(api_evidence.get("timeout") or 0)
        run.blocked = int(ui_out.get("blocked") or 0) + int(api_evidence.get("blocked") or 0)
        from ..api_assets import redact_evidence
        safe_api_variables = redact_evidence(api_variables, secrets=handoff_secrets)
        safe_injected = redact_evidence(injected, secrets=handoff_secrets)
        safe_ui_cases = redact_evidence(ui_out["cases"], secrets=handoff_secrets)
        run.steps = {"api": {"status": api_evidence.get("status"),
                             "variables": safe_api_variables,
                             "injected": safe_injected},
                     "ui": safe_ui_cases}
        run.summary = (f"混合套件 API#{api_case_id}→UI#{ui_suite_id}："
                       f"API={api_status}，UI {ui_out.get('passed', 0)} 通过/"
                       f"{ui_out.get('failed', 0)} 失败，总状态={run.status}，"
                       f"注入 {len(injected)} 个变量")
        run.finished_at = datetime.now()
        db.commit(); db.refresh(run)

        return {
            "run_id": run.id, "status": run.status, "degraded": bool(ui_out["degraded"]),
            "api_status": api_status,
            "injected_variables": safe_injected,
            "ui_passed": ui_out.get("passed", 0), "ui_failed": ui_out.get("failed", 0),
            "ui_cases": safe_ui_cases,
            "error": run.error, "timeout": run.timeout, "blocked": run.blocked,
            "gate_passed": run.status in ("passed", "success") and run.failed == 0 and
                           run.error == 0 and run.timeout == 0 and run.blocked == 0,
        }
    except HTTPException as e:
        # 运行已创建后的 setup/UI 4xx 也必须收口，不能让父 AssetRun 永久 running。
        if run is not None:
            run.status = "blocked" if e.status_code == 409 else "error"
            run.blocked = max(int(run.blocked or 0), 1) if e.status_code == 409 else 0
            run.error = max(int(run.error or 0), 1) if e.status_code != 409 else int(run.error or 0)
            detail = e.detail if isinstance(e.detail, dict) else {}
            run.summary = f"mixed 执行阻断：{detail.get('code') or e.status_code}"
            run.context = {**(run.context or {}), "reason_code": detail.get("code") or "http_error",
                           "http_status": e.status_code}
            run.finished_at = datetime.now()
            db.commit()
        raise
    except Exception as e:  # noqa: BLE001  api/ui 执行器不可用 → 落 error，不允许 running/假绿
        import logging
        logging.getLogger("ai_test.rootcause").exception("mixed suite execution failed")
        if run is not None:
            run.status = "error"
            run.error = max(int(run.error or 0), 1)
            run.summary = f"混合套件执行异常：{type(e).__name__}"
            run.finished_at = datetime.now()
            run.steps = {"error": type(e).__name__}
            db.commit()
        return {"run_id": run.id if run is not None else None, "status": "error",
                "degraded": True, "error": 1, "gate_passed": False,
                "reason": f"混合套件执行失败：{type(e).__name__}"}


# ---------------------------------------------------------------- 对话式探索调试台

@router.post("/explorer/run")
async def explorer_run(body: dict = Body(...), db: Session = Depends(get_session),
                       user: dict = Depends(require_role("task", "w"))):
    base_url = str(body.get("base_url") or "").strip()
    instruction = str(body.get("instruction") or "").strip()
    if not instruction:
        raise HTTPException(400, "指令 instruction 不能为空")
    steps = instruction_to_steps(instruction, base_url)

    result = await ui_orch._post_ui("/api/ui/run_steps", {
        "task_id": f"explorer-{user.get('username','x')}",
        "base_url": base_url, "steps": steps,
        "engine": str(body.get("engine") or "playwright"),
        "browser": str(body.get("browser") or "chromium"),
        "timeout": 90000,
    })

    if result.get("degraded"):
        return {"ok": False, "degraded": True, "translated_steps": steps,
                "steps": steps,
                "reason": result.get("error") or "UI 执行服务不可达"}

    step_results = result.get("steps") or []
    ui_orch._ingest_evidence(step_results, 0)
    screenshot = ""
    for st in step_results:
        if isinstance(st, dict) and st.get("screenshot"):
            screenshot = st["screenshot"]
            break
    status = result.get("status") or "error"
    return {
        "ok": status in ("success", "passed"),
        "degraded": False, "status": status,
        "instruction": instruction, "translated_steps": steps,
        "steps": step_results, "screenshot": screenshot,
        "logs": result.get("logs") or [], "error": result.get("error") or "",
    }
