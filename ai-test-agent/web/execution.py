"""统一执行状态、计数与质量门禁。

所有测试执行入口必须复用本模块，禁止再用 ``failed == 0`` 推断成功。
"""
from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Any, Iterable

from sqlalchemy import update

PASSED = "passed"
FAILED = "failed"
ERROR = "error"
TIMEOUT = "timeout"
SKIPPED = "skipped"
BLOCKED = "blocked"

class CiWriteFenceLost(RuntimeError):
    """CI 批次已被恢复/抢占，当前 worker 不得再创建或提交执行结果。"""


def enforce_ci_asset_write(db, context: dict | None, user: dict | None = None) -> None:
    """在 AssetRun 事务内取得 worker 写围栏。

    心跳 UPDATE 与随后的 AssetRun INSERT/UPDATE 同一事务提交。恢复 CAS 也以
    heartbeat_at 为条件，因此“恢复成功”和“迟到子 run 提交”不能同时成立。
    """
    context = context or {}
    run_id = int(context.get("ci_run_id") or 0)
    if not run_id:
        return
    owner = str(context.get("_ci_worker_owner") or "")
    user = user or {}
    if not owner:
        if user.get("service_execution"):
            raise CiWriteFenceLost("CI service execution lacks worker owner")
        return
    from . import models as m

    result = db.execute(update(m.CiRun).where(
        m.CiRun.id == run_id,
        m.CiRun.worker_owner == owner,
        m.CiRun.status.in_(["queued", "running"]),
    ).values(heartbeat_at=datetime.now()))
    if result.rowcount != 1:
        raise CiWriteFenceLost(f"CI run {run_id} lease lost before asset write")
    item_id = int(context.get("ci_item_id") or 0)
    attempt = int(context.get("ci_attempt") or 0)
    item = db.query(m.CiRunItem).filter(
        m.CiRunItem.id == item_id,
        m.CiRunItem.ci_run_id == run_id,
        m.CiRunItem.attempts == attempt,
        m.CiRunItem.status == "running",
    ).populate_existing().first()
    if item is None:
        raise CiWriteFenceLost(f"CI run {run_id} item {item_id} attempt {attempt} fenced")


RESULT_STATUSES = (PASSED, FAILED, ERROR, TIMEOUT, SKIPPED, BLOCKED)
COUNT_KEYS = ("passed", "failed", "error", "timeout", "skipped", "blocked")

_STATUS_ALIASES = {
    "pass": PASSED,
    "success": PASSED,
    "ok": PASSED,
    "done": PASSED,
    "failure": FAILED,
    "fail": FAILED,
    "assertion_failed": FAILED,
    "timed_out": TIMEOUT,
    "time_out": TIMEOUT,
    "cancelled": TIMEOUT,
    "canceled": TIMEOUT,
    "aborted": SKIPPED,
    "skip": SKIPPED,
    "not_run": SKIPPED,
    "pending": BLOCKED,
    "running": BLOCKED,
}

_SECRET_PATTERNS = (
    (re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer|basic|apikey)\s+)[^\s,'\"]+"), r"\1***"),
    (re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret|password|passwd|token)\s*[:=]\s*['\"]?)[^\s,'\"}]+"), r"\1***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1***"),
    (re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1***@"),
)


def parse_run_metadata(body: dict | None) -> dict[str, Any]:
    """校验进入 AssetRun 列/context 的请求元数据，拒绝 NaN/Inf/bool ID。

    数字字符串保留给现有 CI/调度内部调用；统一转换为 int，避免 1e400->inf
    进入 JSON 列后导致详情、报告和 gate 无法编码。
    """
    body = body or {}
    trigger = body.get("trigger_type")
    if trigger in (None, ""):
        trigger = "manual"
    if not isinstance(trigger, str) or len(trigger) > 64:
        raise ValueError("trigger_type 必须是长度不超过 64 的字符串")
    result: dict[str, Any] = {"trigger_type": trigger}
    for key in ("task_id", "schedule_id", "schedule_run_id", "ci_run_id",
                "ci_item_id", "ci_attempt", "case_version", "suite_version"):
        if key not in body or body.get(key) in (None, ""):
            result[key] = None
            continue
        raw = body[key]
        if isinstance(raw, bool):
            raise ValueError(f"{key} 必须是整数，不能是布尔值")
        try:
            if isinstance(raw, int):
                value = raw
            elif isinstance(raw, str):
                text = raw.strip()
                try:
                    value = int(text)
                except ValueError:
                    number = float(text)
                    if not math.isfinite(number) or not number.is_integer():
                        raise ValueError
                    value = int(number)
            elif isinstance(raw, float) and math.isfinite(raw) and raw.is_integer():
                value = int(raw)
            else:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{key} 必须是有限整数") from None
        if value < 0 or value > 9223372036854775807:
            raise ValueError(f"{key} 超出允许范围")
        result[key] = value
    owner = body.get("ci_worker_owner") or ""
    result["ci_worker_owner"] = str(owner)[:300]
    return result


def ensure_strict_json_evidence(value: Any) -> None:
    """在提交前按 FastAPI JSONResponse 规则验证响应与 JSON 列。

    Starlette/FastAPI 使用 ``allow_nan=False``；若 NaN/Inf 或不可序列化对象
    在 commit 后才暴露，HTTP 500 会与已提交的 passed/gate0 矛盾。
    """
    from fastapi.encoders import jsonable_encoder
    import json

    json.dumps(jsonable_encoder(value), ensure_ascii=False, allow_nan=False)


def sanitize_error(value: Any, limit: int = 1200) -> str:
    """移除常见凭证；错误证据仍保留足够的诊断信息。"""
    text = str(value or "").strip()
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    text = re.sub(r"\s+", " ", text)
    return text[:limit]


def normalize_status(value: Any, default: str = ERROR) -> str:
    raw = str(value or "").strip().lower()
    if raw in RESULT_STATUSES:
        return raw
    return _STATUS_ALIASES.get(raw, default)


def empty_counts() -> dict[str, int]:
    return {key: 0 for key in COUNT_KEYS}


def _iter_agent_results(raw_results: Any) -> Iterable[tuple[str, dict]]:
    if isinstance(raw_results, list):
        for item in raw_results:
            if isinstance(item, dict):
                yield str(item.get("agent") or item.get("kind") or "runner"), item
        return
    if isinstance(raw_results, dict):
        for kind, value in raw_results.items():
            if isinstance(value, dict):
                yield str(kind), value


def collect_results(raw_results: Any, *, agent_errors: bool = True) -> tuple[list[dict], dict[str, int]]:
    """将单线结果或 ``{agent: output}`` 展平并计数。

    没有逐项 results 的 Agent 异常会合成为一条 error，避免异常被空列表吞掉。
    仅生成用例/评审而没有执行项的 Agent 不合成通过项；最终由 total=0 阻断。
    """
    counts = empty_counts()
    items: list[dict] = []

    if isinstance(raw_results, list):
        for row in raw_results:
            if not isinstance(row, dict):
                row = {"name": "runner", "status": ERROR, "error": f"非法结果项: {row!r}"}
            status = normalize_status(row.get("status"), ERROR)
            clean = dict(row)
            clean["status"] = status
            if status in (ERROR, TIMEOUT, FAILED, BLOCKED):
                clean["error"] = sanitize_error(clean.get("error") or clean.get("message") or "未提供错误详情")
            items.append(clean)
            counts[status] += 1
        return items, counts

    for kind, output in _iter_agent_results(raw_results):
        rows = output.get("results")
        if isinstance(rows, list) and rows:
            for row in rows:
                if not isinstance(row, dict):
                    row = {"name": kind, "status": ERROR, "error": f"非法结果项: {row!r}"}
                status = normalize_status(row.get("status"), ERROR)
                clean = dict(row)
                clean["status"] = status
                clean.setdefault("agent", kind)
                if status in (ERROR, TIMEOUT, FAILED, BLOCKED):
                    clean["error"] = sanitize_error(clean.get("error") or clean.get("message") or "未提供错误详情")
                items.append(clean)
                counts[status] += 1
            continue

        error_text = output.get("error")
        if agent_errors and error_text:
            status = normalize_status(output.get("status"), ERROR)
            if status not in (ERROR, TIMEOUT, BLOCKED):
                status = ERROR
            item = {
                "name": f"{kind}_agent",
                "agent": kind,
                "status": status,
                "error": sanitize_error(error_text),
                "synthetic": True,
            }
            items.append(item)
            counts[status] += 1

    return items, counts


def summarize(raw_results: Any, *, fatal_error: str | None = None,
              cancelled: bool = False) -> dict[str, Any]:
    """生成统一摘要；total 为实际执行项，skipped/blocked 不计入通过率分母。"""
    items, counts = collect_results(raw_results)
    if fatal_error:
        status = TIMEOUT if cancelled else ERROR
        counts[status] += 1
        items.append({"name": "task_runner", "agent": "runner", "status": status,
                      "error": sanitize_error(fatal_error)})

    total = sum(counts[key] for key in (PASSED, FAILED, ERROR, TIMEOUT))
    completed = total
    rate = round(counts[PASSED] / total * 100, 2) if total else 0.0

    if counts[TIMEOUT]:
        execution_status = TIMEOUT
    elif counts[ERROR]:
        execution_status = ERROR
    elif counts[BLOCKED] or total == 0:
        execution_status = BLOCKED
    elif counts[FAILED]:
        execution_status = FAILED
    elif counts[SKIPPED]:
        execution_status = SKIPPED
    else:
        execution_status = PASSED

    task_status = "done" if execution_status == PASSED else "failed"
    return {
        "status": task_status,
        "execution_status": execution_status,
        **counts,
        "total": total,
        "completed": completed,
        "passed_rate": rate,
        "results": items,
    }


def parse_quality_options(body: dict[str, Any] | None, *,
                          defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    """在任何外部请求/run 创建前严格解析质量阈值。

    与 evaluate_gate 的 fail-closed 双保险：API/UI 入口拒绝 NaN、Inf、越界和
    小数失败预算；内部/历史快照若绕过入口，evaluate_gate 仍不得通过。
    """
    body = body or {}
    defaults = defaults or {}
    raw_rate = body.get("min_pass_rate", defaults.get("min_pass_rate", 100.0))
    raw_failed = body.get("max_failed", defaults.get("max_failed", 0))
    if raw_rate in (None, ""):
        raw_rate = defaults.get("min_pass_rate", 100.0)
    if raw_failed in (None, ""):
        raw_failed = defaults.get("max_failed", 0)
    if isinstance(raw_rate, bool) or not isinstance(raw_rate, (int, float, str)):
        raise ValueError("min_pass_rate 必须是 0–100 的有限数字")
    if isinstance(raw_failed, bool) or not isinstance(raw_failed, (int, float, str)):
        raise ValueError("max_failed 必须是非负整数")
    try:
        rate = float(raw_rate)
        failed_numeric = float(raw_failed)
        failed = int(failed_numeric)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("质量门禁阈值不是有效数字")
    if not math.isfinite(rate) or not 0 <= rate <= 100:
        raise ValueError("min_pass_rate 必须是 0–100 的有限数字")
    if (not math.isfinite(failed_numeric) or failed_numeric < 0 or
            not failed_numeric.is_integer()):
        raise ValueError("max_failed 必须是非负整数")
    raw_policy = body.get("gate_policy")
    if raw_policy is not None and not isinstance(raw_policy, dict):
        raise ValueError("gate_policy 必须是对象")
    if raw_policy:
        try:
            ensure_strict_json_evidence(raw_policy)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"gate_policy 必须是严格 JSON，不能包含 NaN/Inf: {exc}") from exc
    raw_revision = (raw_policy or {}).get("revision", 0)
    if raw_revision in (None, ""):
        raw_revision = 0
    if isinstance(raw_revision, bool) or not isinstance(raw_revision, (int, float, str)):
        raise ValueError("gate_policy.revision 必须是非负整数")
    try:
        revision_numeric = float(raw_revision)
        revision = int(revision_numeric)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("gate_policy.revision 必须是非负整数")
    if (not math.isfinite(revision_numeric) or revision_numeric < 0 or
            not revision_numeric.is_integer()):
        raise ValueError("gate_policy.revision 必须是非负整数")
    raw_allow_skipped = body.get("allow_skipped",
                                 defaults.get("allow_skipped", False))
    if raw_allow_skipped is None:
        raw_allow_skipped = False
    if isinstance(raw_allow_skipped, bool):
        pass
    elif isinstance(raw_allow_skipped, int) and raw_allow_skipped in (0, 1):
        # 与 CI 既有策略一致：JSON 数字 0/1 是明确布尔值；字符串和其他数字
        # 不做真值转换，避免 "false" 被当成 True。
        raw_allow_skipped = bool(raw_allow_skipped)
    else:
        raise ValueError("allow_skipped 必须是布尔值 true/false 或数字 0/1")
    for collection in ("expected_cases", "required_cases"):
        value = body.get(collection)
        if value is not None and not isinstance(value, list):
            raise ValueError(f"{collection} 必须是数组")
        for index, case in enumerate(value or []):
            if not isinstance(case, dict):
                raise ValueError(f"{collection}[{index}] 必须是对象")
            for field in ("target_refs", "matched_by"):
                refs = case.get(field)
                if refs is not None and not isinstance(refs, list):
                    raise ValueError(f"{collection}[{index}].{field} 必须是数组")
                if field == "target_refs":
                    for ref_index, ref in enumerate(refs or []):
                        if not isinstance(ref, dict):
                            raise ValueError(
                                f"{collection}[{index}].target_refs[{ref_index}] 必须是对象")
    return {"min_pass_rate": rate, "max_failed": failed,
            "policy_revision": revision,
            "allow_skipped": raw_allow_skipped}


def evaluate_gate(summary: dict[str, Any], *, min_pass_rate: float = 100.0,
                  max_failed: int = 0, allow_skipped: bool = False,
                  critical_names: list[str] | None = None,
                  expected_cases: list[dict[str, Any]] | None = None,
                  required_cases: list[dict[str, Any]] | None = None,
                  policy_version: str = "gate-v2",
                  policy_fingerprint: str = "",
                  policy_revision: int = 0,
                  threshold_source: str = "request",
                  defer_quality_thresholds: bool = False) -> dict[str, Any]:
    """唯一质量门禁判定。

    ``max_failed`` 只允许豁免断言失败；error/timeout/blocked/空结果不可豁免。
    ``expected_cases`` 是运行时冻结的关键用例，未出现/未执行同样阻断；
    ``required_cases`` 只要求真实执行，断言失败仍可受失败预算约束。
    """
    reasons: list[str] = []
    invalid_observed = False
    observed_values: dict[str, int] = {}
    try:
        for field in (FAILED, ERROR, TIMEOUT, BLOCKED, SKIPPED, "total", PASSED):
            raw = summary.get(field, 0)
            if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
                raise ValueError(field)
            numeric = float(raw or 0)
            value = int(numeric)
            if (not math.isfinite(numeric) or numeric < 0 or
                    not numeric.is_integer()):
                raise ValueError(field)
            observed_values[field] = value
        failed = observed_values[FAILED]
        errors = observed_values[ERROR]
        timeouts = observed_values[TIMEOUT]
        blocked = observed_values[BLOCKED]
        skipped = observed_values[SKIPPED]
        total = observed_values["total"]
        passed_count = observed_values[PASSED]
        raw_rate = summary.get("passed_rate")
        rate = 0.0 if raw_rate is None else float(raw_rate)
        if not math.isfinite(rate) or rate < 0 or rate > 100:
            raise ValueError("passed_rate")
        # total 在 CI 中常表示“有效执行数”，blocked/skipped 是额外未执行目标，
        # 不能计入上限；只约束实际已执行状态，兼容 fail-fast 与历史摘要。
        if total and passed_count + failed + errors + timeouts > total:
            raise ValueError("executed status counts exceed total")
    except (TypeError, ValueError, OverflowError):
        failed = errors = timeouts = blocked = skipped = total = passed_count = 0
        rate = 0.0
        invalid_observed = True

    if invalid_observed:
        reasons.append("执行结果统计非法（计数必须为非负有限整数，且不得超过 total），按阻断处理")
    if timeouts:
        reasons.append(f"{timeouts} 项超时")
    if errors:
        reasons.append(f"{errors} 项执行错误")
    if blocked:
        reasons.append(f"{blocked} 项阻断/未执行")
    if total == 0:
        reasons.append("没有有效执行用例")
    if skipped and not allow_skipped:
        reasons.append(f"{skipped} 项跳过（当前不允许跳过）")
    quality_rejected = False
    invalid_policy = False
    try:
        threshold_rate = float(min_pass_rate)
        threshold_failed = int(max_failed or 0)
        if (not math.isfinite(threshold_rate) or not 0 <= threshold_rate <= 100 or
                isinstance(min_pass_rate, bool) or isinstance(max_failed, bool) or
                threshold_failed < 0 or
                float(max_failed or 0) != threshold_failed):
            raise ValueError("invalid quality threshold")
    except (TypeError, ValueError, OverflowError):
        threshold_rate = 100.0
        threshold_failed = 0
        invalid_policy = True
        quality_rejected = True
        reasons.append("质量门禁阈值非法（必须为 0–100 的有限通过率及非负整数失败预算），按拒绝处理")
    if not defer_quality_thresholds and not invalid_policy and not invalid_observed:
        if failed > threshold_failed:
            reasons.append(f"断言失败 {failed} 项，超过允许值 {threshold_failed}")
            quality_rejected = True
        if total and (not math.isfinite(rate) or rate + 1e-9 < threshold_rate):
            reasons.append(f"通过率 {rate:.2f}%，低于阈值 {threshold_rate:.2f}%")
            quality_rejected = True

    critical = {str(x) for x in (critical_names or []) if x}
    critical_failed: list[str] = []
    critical_missing: list[str] = []
    required_missing: list[str] = []
    case_decisions: list[dict[str, Any]] = []

    def case_ref(case: dict[str, Any]) -> str:
        kind = str(case.get("ref_type") or "api_case")
        return f"{kind}:{case.get('case_id', case.get('id'))}"

    observed: dict[str, list[dict[str, Any]]] = {}
    for item in summary.get("case_results") or []:
        if not isinstance(item, dict) or item.get("case_id") is None:
            continue
        kind = str(item.get("ref_type") or item.get("target_type") or "api_case")
        observed.setdefault(f"{kind}:{item.get('case_id')}", []).append(item)

    def matches(case: dict[str, Any]) -> list[dict[str, Any]]:
        ref = case_ref(case)
        rows = observed.get(ref) or []
        refs = case.get("target_refs") or []
        # 套件关联身份优先于 case_id：冻结的是 link_id 时，另一次重复执行
        # 不能替它证明“已执行/通过”。旧快照没有该字段时保持 case 级匹配。
        if case.get("suite_item_id") is not None:
            expected_item = str(case.get("suite_item_id"))
            expected_refs = refs or ([case["target_ref"]] if case.get("target_ref") else [])

            def same_target(x: dict) -> bool:
                observed_ref = x.get("target_ref") or {}
                observed_refs = ([observed_ref] if observed_ref else []) + (x.get("target_refs") or [])
                if not expected_refs or not observed_refs:
                    # 旧摘要可能完全没有 target 信息；同 run/同 case+item 已是最强可用身份。
                    return True
                return any(a.get("target_type") == b.get("target_type")
                           and str(a.get("target_id")) == str(b.get("target_id"))
                           for a in expected_refs for b in observed_refs
                           if isinstance(a, dict) and isinstance(b, dict))

            rows = [x for x in rows
                    if x.get("suite_item_id") is not None
                    and str(x.get("suite_item_id")) == expected_item
                    and same_target(x)]
            return rows
        if not refs:
            return rows
        scoped = []
        for row in rows:
            target = row.get("target_ref") or {}
            if any(target.get("target_type") == x.get("target_type") and
                   int(target.get("target_id") or 0) == int(x.get("target_id") or 0)
                   for x in refs):
                scoped.append(row)
        return scoped

    frozen_critical = [x for x in (expected_cases or []) if isinstance(x, dict)]
    for case in frozen_critical:
        if case.get("ref_type") == "name" and case.get("case_id") is None:
            critical_missing.append(f"{case.get('name')}(未选中)")
            case_decisions.append({"ref": f"name:{case.get('name')}", "ref_type": "name",
                                   "case_id": None, "name": case.get("name"), "required": True,
                                   "critical": True, "status": "missing", "passed": False,
                                   "matched_by": ["critical_name"]})
            continue
        ref = case_ref(case)
        rows = matches(case)
        name = str(case.get("name") or (rows[0] if rows else {}).get("name") or ref)
        if not rows:
            status, passed = "missing", False
            critical_missing.append(f"{name}(未执行/缺失)")
        else:
            statuses = [normalize_status(x.get("status"), "missing") for x in rows]
            status = next((s for s in ("error", "timeout", "blocked", "failed", "skipped")
                           if s in statuses), statuses[0])
            passed = all(s == PASSED for s in statuses) and all(
                int(x.get("error") or 0) == 0 and int(x.get("timeout") or 0) == 0 and
                int(x.get("blocked") or 0) == 0 for x in rows)
            if not passed:
                if status in ("missing", "skipped", "blocked"):
                    critical_missing.append(f"{name}({status})")
                else:
                    critical_failed.append(name)
        case_decisions.append({"ref": ref, "ref_type": case.get("ref_type") or "api_case",
                               "case_id": case.get("case_id", case.get("id")),
                               "name": name, "required": True,
                               "critical": True, "status": status, "passed": passed,
                               "version": case.get("version"),
                               "suite_item_id": case.get("suite_item_id"),
                               "suite_index": case.get("suite_index"),
                               "target_refs": case.get("target_refs") or [],
                               "matched_by": case.get("matched_by") or []})
        if not passed and status not in ("missing", "skipped", "blocked") and \
                name not in critical_failed:
            critical_failed.append(name)
    # 旧调用只给名称/ID 列表时仍检查结果中的 critical 标记。
    result_aliases = summary.get("results") or []
    case_result_rows = summary.get("case_results") or []
    if case_result_rows:
        primary_results = []
        for index, item in enumerate(case_result_rows):
            if not isinstance(item, dict):
                primary_results.append(item)
                continue
            merged = dict(item)
            # 兼容只在 results 别名上携带 critical/run 身份的旧调用；按同一顺序补齐。
            alias = result_aliases[index] if index < len(result_aliases) else None
            if isinstance(alias, dict):
                for key in ("critical", "run_id", "suite_item_id", "target_ref"):
                    if key not in merged and key in alias:
                        merged[key] = alias[key]
            primary_results.append(merged)
    else:
        primary_results = result_aliases
    item_critical_present = any(
        isinstance(item, dict) and item.get("critical") for item in primary_results)
    if critical or not frozen_critical or item_critical_present:
        # results 与 case_results 常是同一批节点的两个别名，不能拼接后重复判定。
        for item in primary_results:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            is_critical = bool(item.get("critical")) or name in critical or str(item.get("id")) in critical
            if is_critical and normalize_status(item.get("status"), "missing") != PASSED:
                label = name or str(item.get("id") or item.get("case_id") or "unknown")
                if label not in critical_failed and f"{label}({item.get('status')})" not in critical_missing:
                    critical_failed.append(label)
    if critical_failed:
        reasons.append("关键用例未通过或未执行: " + ", ".join(critical_failed[:10]))
    if critical_missing:
        reasons.append("关键用例缺失、跳过或未实际执行: " + ", ".join(critical_missing[:10]))

    for case in required_cases or []:
        if not isinstance(case, dict):
            continue
        ref = case_ref(case)
        rows = matches(case)
        statuses = [normalize_status(x.get("status"), "missing") for x in rows]
        status = next((s for s in ("error", "timeout", "blocked", "failed", "skipped")
                       if s in statuses), statuses[0] if statuses else "missing")
        executed = bool(rows) and all(s in (PASSED, FAILED, ERROR, TIMEOUT) for s in statuses)
        name = str(case.get("name") or (rows[0] if rows else {}).get("name") or ref)
        case_decisions.append({"ref": ref, "ref_type": case.get("ref_type") or "api_case",
                               "case_id": case.get("case_id", case.get("id")),
                               "name": name, "required": True,
                               "critical": False, "status": status, "executed": executed,
                               "version": case.get("version"),
                               "suite_item_id": case.get("suite_item_id"),
                               "suite_index": case.get("suite_index"),
                               "target_refs": case.get("target_refs") or []})
        if not executed:
            required_missing.append(f"{name}({status})")
    if required_missing:
        reasons.append("必须执行集合缺失或未实际执行: " + ", ".join(required_missing[:10]))

    # CI 会在 AssetRun 落库后用冻结的 CI policy 重算阈值；但延迟阈值不等于
    # 把真实断言失败写成 passed。保留 failed/1，后续可由 CI policy 改判。
    deferred_failure = bool(defer_quality_thresholds and failed and not reasons and not invalid_policy)
    if not reasons and not deferred_failure:
        decision = PASSED
        exit_code = 0
        reason_code = "passed"
    elif timeouts:
        decision = BLOCKED
        exit_code = 3
        reason_code = "timeout"
    elif errors:
        decision = BLOCKED
        exit_code = 2
        reason_code = "execution_error"
    elif blocked or total == 0:
        decision = BLOCKED
        exit_code = 4 if total == 0 and not blocked else 2
        reason_code = "no_effective_tests" if total == 0 else "blocked"
    elif critical_failed or (quality_rejected and failed):
        decision = FAILED
        exit_code = 1
        reason_code = "critical_case_not_passed" if critical_failed else "quality_gate_failed"
    elif critical_missing or required_missing:
        decision = FAILED
        exit_code = 4
        reason_code = "critical_case_missing" if critical_missing else "required_case_not_executed"
    elif quality_rejected or deferred_failure:
        decision = FAILED
        exit_code = 1
        reason_code = "quality_gate_failed" if quality_rejected else "quality_gate_deferred_failure"
    else:
        decision = FAILED
        exit_code = 1
        reason_code = "quality_gate_failed"

    return {
        "decision": decision,
        "passed": decision == PASSED,
        "exit_code": exit_code,
        "reason_code": reason_code,
        "reasons": reasons,
        "thresholds": {
            "min_pass_rate": threshold_rate,
            "max_failed": threshold_failed,
            "allow_skipped": bool(allow_skipped),
            "critical_names": sorted(critical),
            "critical_case_ids": sorted({f"{x.get('ref_type', 'api_case').replace('_case', '')}:{x.get('case_id')}"
                                          for x in frozen_critical if x.get("case_id") is not None}),
            "required_case_ids": sorted({int(x.get("case_id")) for x in (required_cases or [])
                                          if isinstance(x, dict) and x.get("case_id") is not None}),
        },
        "policy": {"version": policy_version, "fingerprint": policy_fingerprint,
                   "revision": int(policy_revision or 0), "source": threshold_source,
                   "immutable_snapshot": True},
        "critical_failed": critical_failed,
        "critical_missing": critical_missing,
        "required_missing": required_missing,
        "case_decisions": case_decisions,
    }


def gate_from_config(config: dict[str, Any] | None) -> dict[str, Any]:
    """从任务/套件快照构造门禁参数；只接受白名单阈值。"""
    config = config or {}
    return {key: config[key] for key in
            ("min_pass_rate", "max_failed", "allow_skipped", "critical_names",
             "expected_cases", "required_cases", "policy_version", "policy_fingerprint",
             "policy_revision", "threshold_source", "defer_quality_thresholds")
            if key in config}


def apply_gate(summary: dict[str, Any], gate: dict[str, Any] | None = None,
               config: dict[str, Any] | None = None) -> dict[str, Any]:
    result = dict(summary)
    if gate and "exit_code" in gate and "thresholds" in gate:
        result["gate"] = gate
    else:
        result["gate"] = evaluate_gate(summary, **gate_from_config(config or gate))
    return result


def flatten_rows(results: Any) -> list[dict]:
    """供报告/PR 明细遍历，兼容旧的 ``{agent: {results: []}}`` 结构。"""
    rows, _ = collect_results(results)
    return rows
