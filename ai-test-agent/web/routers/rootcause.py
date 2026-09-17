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
        if src and dst and src in (api_variables or {}):
            out[str(dst)] = api_variables[src]
    return out


# ======================================================================================
# 内部执行器（可被测试 monkeypatch，从而离线验证编排与变量传递）
# ======================================================================================

def _do_api_run(db: Session, api_case_id: int) -> dict:
    """内部执行 API 用例，返回 api_flow evidence（含 variables）。不复用 HTTP，直接调引擎。"""
    o = db.get(m.ApiCase, api_case_id)
    if o is None:
        raise HTTPException(404, "API 用例不存在")

    env_row = db.get(m.ApiEnvironment, o.environment_id) if o.environment_id else None
    if env_row is None:
        env_row = db.query(m.ApiEnvironment).filter_by(project_id=o.project_id, is_default=True).first()
    if env_row:
        env = {"base_url": env_row.base_url or "", "headers": env_row.headers or {},
               "variables": env_row.variables or {}}
        env_id = env_row.id
    else:
        env = {"base_url": "", "headers": {}, "variables": {}}
        env_id = 0

    pool_rows = db.query(m.ApiVariablePool).filter(
        m.ApiVariablePool.project_id == o.project_id,
        (m.ApiVariablePool.environment_id == 0) | (m.ApiVariablePool.environment_id == env_id),
    ).all()
    pool = {r.key: r.value for r in pool_rows}

    used_ids: set[int] = set()
    api_core._collect_endpoint_ids(o.steps or [], used_ids)
    if o.endpoint_id:
        used_ids.add(int(o.endpoint_id))
    eps = db.query(m.ApiEndpoint).filter(m.ApiEndpoint.id.in_(used_ids)).all() if used_ids else []
    endpoints_by_id = {e.id: api_core._ep_dict(e) for e in eps}

    case_dict = api_core._case_dict(o)
    return api_flow.run_case(case_dict, endpoints_by_id=endpoints_by_id, env=env, variable_pool=pool)


async def _do_ui_suite(db: Session, suite: m.UiSuite, pool: dict, trigger_by: str) -> dict:
    """用给定变量池执行 UI 套件（复用 ui_orch 的连接/证据封装），不另写 asset_runs。"""
    case_results: list[dict] = []
    total = passed = failed = 0
    degraded = False
    for cid in (suite.case_ids or []):
        c = db.get(m.UiCase, int(cid))
        if c is None:
            case_results.append({"case_id": cid, "name": f"#{cid}", "status": "skipped",
                                 "error": "用例不存在"})
            continue
        merged = {**pool, **(c.variables or {})}
        steps = uiengine.apply_vars(c.steps or [], merged)
        base_url = uiengine.apply_vars(ui_orch._derive_base_url(c), merged)
        result = await ui_orch._post_ui("/api/ui/run_steps", {
            "task_id": f"mixed-{suite.id}-case-{c.id}", "base_url": base_url,
            "steps": steps, "engine": suite.engine or c.engine, "browser": c.browser,
            "timeout": 120000,
        })
        step_results = result.get("steps") or []
        ui_orch._ingest_evidence(step_results, 0)
        c_status = result.get("status") or "error"
        c_passed = sum(1 for x in step_results if x.get("status") == "passed")
        c_failed = sum(1 for x in step_results if x.get("status") == "failed")
        total += len(step_results); passed += c_passed; failed += c_failed
        if result.get("degraded"):
            degraded = True
        for x in step_results:
            ext = x.get("extracted")
            if isinstance(ext, dict):
                pool.update({str(k): v for k, v in ext.items()})
        case_results.append({"case_id": c.id, "name": c.name, "status": c_status,
                             "passed": c_passed, "failed": c_failed,
                             "steps": step_results, "error": result.get("error") or ""})
        if c_status not in ("success", "passed") and suite.pre_fail_skip:
            case_results.append({"case_id": None, "name": "(后续用例因前置失败跳过)",
                                 "status": "skipped", "error": ""})
            break
    if degraded and failed == 0 and passed == 0:
        status = "degraded"
    elif failed > 0:
        status = "failed"
    else:
        status = "success"
    return {"status": status, "passed": passed, "failed": failed, "total": total,
            "cases": case_results, "variables": pool, "degraded": degraded}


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
    q = db.query(m.RootCause).order_by(m.RootCause.id.desc())
    if project_id:
        q = q.filter_by(project_id=project_id)
    return [_rc_dict(r) for r in q.limit(300).all()]


@router.post("/root-causes/{rc_id}/confirm")
def confirm_root_cause(rc_id: int, db: Session = Depends(get_session),
                      user: dict = Depends(require_role("task", "w"))):
    rc = db.get(m.RootCause, rc_id)
    if rc is None:
        raise HTTPException(404, "根因记录不存在")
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
    project_id = body.get("project_id")
    api_case_id = body.get("api_case_id")
    ui_suite_id = body.get("ui_suite_id")
    mappings = body.get("mappings") or []
    if not project_id or db.get(m.Project, project_id) is None:
        raise HTTPException(404, "项目不存在")
    if not api_case_id or not ui_suite_id:
        raise HTTPException(400, "api_case_id 与 ui_suite_id 必填")

    try:
        # 1) 跑 API 用例拿 variables
        api_evidence = _do_api_run(db, int(api_case_id))
        api_variables = api_evidence.get("variables") or {}
        injected = build_injected_variables(api_variables, mappings)

        suite = db.get(m.UiSuite, int(ui_suite_id))
        if suite is None:
            raise HTTPException(404, "UI 套件不存在")

        run = m.AssetRun(
            project_id=int(project_id), target_type="mixed", target_id=int(ui_suite_id),
            engine=f"api+{suite.engine}", browser="chromium", status="running",
            trigger_type="manual", trigger_by=user.get("username", ""),
            started_at=datetime.now(),
        )
        db.add(run); db.commit(); db.refresh(run)

        # 2) API 变量按映射注入 UI 套件变量池
        pool: dict[str, Any] = {**(suite.variables or {}), **injected}
        ui_out = await _do_ui_suite(db, suite, pool, user.get("username", ""))

        run.status = ui_out["status"]
        run.total = ui_out["total"]
        run.passed = ui_out["passed"]
        run.failed = ui_out["failed"]
        run.steps = {"api": {"status": api_evidence.get("status"),
                             "variables": api_variables, "injected": injected},
                     "ui": ui_out["cases"]}
        run.summary = (f"混合套件 API#{api_case_id}→UI#{ui_suite_id}："
                       f"API={api_evidence.get('status')}，UI {ui_out['passed']} 通过/"
                       f"{ui_out['failed']} 失败，注入 {len(injected)} 个变量")
        run.finished_at = datetime.now()
        db.commit(); db.refresh(run)

        return {
            "run_id": run.id, "status": run.status, "degraded": bool(ui_out["degraded"]),
            "api_status": api_evidence.get("status"),
            "injected_variables": injected,
            "ui_passed": ui_out["passed"], "ui_failed": ui_out["failed"],
            "ui_cases": ui_out["cases"],
        }
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001  api/ui 执行器不可用 → 优雅降级
        return {"status": "degraded", "degraded": True,
                "reason": f"混合套件执行降级：{type(e).__name__}: {e}"}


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
