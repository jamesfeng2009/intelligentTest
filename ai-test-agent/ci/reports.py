"""CI 统一报告：状态归一、JUnit XML 与受控产物索引。"""
from __future__ import annotations

import html
import json
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from web import models as m
from web.execution import evaluate_gate, flatten_rows

TERMINAL = {"passed", "failed", "error", "timeout", "blocked", "cancelled", "done"}
XML_INVALID = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]")


def xml_text(value: Any, limit: int | None = None) -> str:
    text = XML_INVALID.sub("\ufffd", str(value if value is not None else ""))
    if limit and len(text) > limit:
        text = text[:limit] + "...[truncated]"
    return text


def ci_asset_runs(db: Session, run: m.CiRun) -> list[m.AssetRun]:
    ids = [x.run_id for x in db.query(m.CiRunItem).filter_by(ci_run_id=run.id).all() if x.run_id]
    if hasattr(m, "CiRunAttempt"):
        ids.extend(x.run_id for x in db.query(m.CiRunAttempt).filter_by(ci_run_id=run.id).all()
                   if x.run_id)
    ids = sorted({int(x) for x in ids if x})
    if not ids:
        return []
    child_ids = [x.id for x in db.query(m.AssetRun).filter(
        m.AssetRun.parent_run_id.in_(ids)).all()]
    all_ids = sorted(set(ids + child_ids))
    return db.query(m.AssetRun).filter(m.AssetRun.id.in_(all_ids)).all()


def _numeric_case_id(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        text = str(value).strip()
        if not text.isdigit():
            return None
        cid = int(text)
        return cid if 0 < cid <= 2_147_483_647 else None
    except (TypeError, ValueError):
        return None


def _case_instance_key(value: dict, *, default_kind: str = "api_case") -> tuple:
    """同 case 的每次套件关联/run 都是独立报告行，不能按 case_id 去重。"""
    cid = _numeric_case_id(value.get("case_id") or value.get("id"))
    kind = str(value.get("ref_type") or value.get("target_type") or default_kind)
    item_id = value.get("suite_item_id", value.get("link_id"))
    run_id = value.get("run_id") or value.get("child_run_id")
    target = value.get("target_ref") or {}
    target_key = (str(target.get("target_type") or ""), _numeric_case_id(target.get("target_id")))
    return kind, cid, str(item_id) if item_id is not None else "", \
        _numeric_case_id(run_id), target_key


def _observed_case_key(value: dict) -> tuple:
    """跨 case_results/not_run/gate_decisions 合并同一事实。

    有关联身份时以 (kind,cid,suite_item_id) 为准；run_id 在部分 gate 决策中
    缺失，不能因此把同一关联再补一行。无关联身份的单例才使用 run_id。
    """
    kind, cid, item_id, run_id, target = _case_instance_key(value)
    if item_id:
        # item_id 只在所属 target 内唯一。target_ref（单数）与 target_refs
        # （复数）先统一成排序后的 target 元组，既合并同一事实，也不能跨
        # suite/run 错并相同 item 字符串。
        targets = []
        for raw_target in ([target] if isinstance(target, dict) else []) + \
                (value.get("target_refs") or []):
            if isinstance(raw_target, dict):
                targets.append(f"{raw_target.get('target_type')}:"
                               f"{raw_target.get('target_id')}")
        target_identity = ",".join(sorted(set(targets)))
        return kind, cid, item_id, target_identity
    # 无 item 身份时 run_id 在 case_results/not_run/gate 间也可能不一致
    # （例如父运行 ID 与子运行 ID）；同 target 同 case 只合并一次。
    return kind, cid, "", target


def test_rows_for_asset(asset: m.AssetRun | None, item: m.CiRunItem) -> list[dict]:
    """提取叶子步骤，避免 suite→case→step 三层重复计数。"""
    rows: list[dict] = []
    covered_case_keys: set[tuple] = set()

    def remember_parent_case(value: dict) -> None:
        cid = _numeric_case_id(value.get("case_id"))
        if cid is not None:
            # 子步骤可能只带 name/type/status，父 case 必须继承其真实类型。
            kind = str(value.get("ref_type") or value.get("case_type") or
                       value.get("target_type") or
                       ("ui_case" if value.get("engine") == "playwright" or
                        value.get("suite_index") is not None or
                        str(value.get("suite_item_id") or "").startswith("ui_suite:")
                        else "api_case"))
            covered_case_keys.add(_observed_case_key({**value, "ref_type": kind}))

    def walk(value: Any) -> None:
        if isinstance(value, list):
            for entry in value:
                walk(entry)
            return
        if not isinstance(value, dict):
            return
        children = value.get("steps")
        cases = value.get("cases")
        nested = value.get("children")
        child_lists = [x for x in (children, cases, nested) if isinstance(x, list) and x]
        if child_lists:
            remember_parent_case(value)
            before = len(rows)
            for child_list in child_lists:
                walk(child_list)
            # IF/LOOP 本身不是额外请求；有叶子证据时只报告叶子。空分支/异常
            # 容器没有叶子时仍保留自身，避免 JUnit 0 测试或假通过。
            if len(rows) == before and value.get("status"):
                rows.append(value)
            return
        if value.get("status") and (value.get("name") or value.get("id") or value.get("case_id")):
            rows.append(value)

    if asset is not None:
        # 先给 asset.steps 中缺少 ref_type/item 的父 case 节点补齐唯一冻结身份，
        # 否则 walk 已把它加入 rows，后续 observed 无法识别为同一关联。
        early_context = asset.context if isinstance(asset.context, dict) else {}
        early_selected = ((early_context.get("gate_policy") or {}).get("selected_cases") or [])
        unique_identity: dict[tuple, dict] = {}
        identity_counts: dict[tuple, int] = {}
        for frozen in early_selected:
            if not isinstance(frozen, dict) or frozen.get("case_id") is None:
                continue
            key = (str(frozen.get("ref_type") or "api_case"), _numeric_case_id(frozen["case_id"]))
            identity_counts[key] = identity_counts.get(key, 0) + 1
            unique_identity[key] = frozen
        unique_identity = {key: value for key, value in unique_identity.items()
                           if identity_counts.get(key) == 1 and value.get("suite_item_id") is not None}

        def enrich_step_identity(value: Any) -> None:
            if isinstance(value, list):
                for entry in value:
                    enrich_step_identity(entry)
                return
            if not isinstance(value, dict):
                return
            cid = _numeric_case_id(value.get("case_id"))
            if cid is not None:
                kind = str(value.get("ref_type") or value.get("case_type") or
                           ("ui_case" if item.target_type.startswith("ui_") or
                            value.get("suite_index") is not None or
                            str(value.get("suite_item_id") or "").startswith("ui_suite:")
                            else "api_case"))
                frozen = unique_identity.get((kind, cid))
                if frozen is not None:
                    value.setdefault("ref_type", frozen.get("ref_type") or kind)
                    if value.get("suite_item_id") is None:
                        value["suite_item_id"] = frozen.get("suite_item_id")
                    if not value.get("target_refs"):
                        value["target_refs"] = frozen.get("target_refs") or []
            for child in value.values():
                if isinstance(child, (dict, list)):
                    enrich_step_identity(child)

        enrich_step_identity(asset.steps or [])
        walk(asset.steps or [])
        # fail-fast 的后续用例可能只出现在 case_results/not_run/gate decisions。
        seen_case_keys = set()
        for row in rows:
            cid = _numeric_case_id(row.get("case_id") or row.get("id"))
            if cid is not None:
                seen_case_keys.add(_observed_case_key(row))
        observed: list[Any] = []
        summary = asset.summary if isinstance(asset.summary, dict) else {}
        if not summary and isinstance(asset.summary, str) and asset.summary:
            try:
                summary = json.loads(asset.summary)
            except (TypeError, ValueError):
                summary = {}
        observed.extend(summary.get("case_results") or [])
        observed.extend(summary.get("not_run") or [])
        context = asset.context if isinstance(asset.context, dict) else {}
        observed.extend(context.get("case_results") or [])
        observed.extend(context.get("not_run") or [])
        # API 扁平 steps 不携带 case_id；用 case_summaries 标记已有步骤的已执行
        # 用例，避免再补一条同 case 的合成 failure。无步骤的 blocked 仍需补行。
        summaries = context.get("case_summaries") or []
        observed.extend(summaries)
        for case in summaries:
            if not isinstance(case, dict) or not int(case.get("step_count") or 0):
                continue
            cid = _numeric_case_id(case.get("case_id"))
            if cid is None:
                continue
            kind = str(case.get("ref_type") or "api_case")
            frozen = unique_identity.get((kind, cid))
            if case.get("suite_item_id") is None and frozen is not None:
                case["suite_item_id"] = frozen.get("suite_item_id")
                if not case.get("target_refs"):
                    case["target_refs"] = frozen.get("target_refs") or []
            covered_case_keys.add(_observed_case_key(case))
        gate = asset.gate or {}
        observed.extend(gate.get("case_decisions") or [])
        # 冻结快照可给旧版 blocked/not_run 补齐 item 身份。只有该 case 在目标
        # 中恰好一个关联时才推断；重复 case 且摘要缺身份时绝不猜。
        selected_cases = ((context.get("gate_policy") or {}).get("selected_cases") or [])
        selected_by_case: dict[tuple, list[dict]] = {}
        for frozen in selected_cases:
            if isinstance(frozen, dict) and frozen.get("case_id") is not None:
                selected_by_case.setdefault(
                    (str(frozen.get("ref_type") or "api_case"), int(frozen["case_id"])),
                    []).append(frozen)
        def resolve_observed_kind(case: dict, cid: int | None) -> str:
            explicit = case.get("ref_type") or case.get("case_type")
            if explicit:
                return str(explicit)
            kinds = {key[0] for key in selected_by_case if key[1] == cid}
            if len(kinds) == 1:
                return next(iter(kinds))
            if item.target_type.startswith("ui_"):
                return "ui_case"
            return "api_case"

        for case in observed:
            if not isinstance(case, dict):
                continue
            cid = _numeric_case_id(case.get("case_id"))
            kind = resolve_observed_kind(case, cid)
            if not case.get("ref_type"):
                case["ref_type"] = kind
            choices = selected_by_case.get((kind, cid), [])
            if not choices:
                continue
            selected_match = None
            if case.get("suite_item_id") is not None:
                same_item = [x for x in choices
                             if str(x.get("suite_item_id") or "") == str(case["suite_item_id"])]
                observed_target = case.get("target_ref") or {}
                if observed_target:
                    same_target = [x for x in same_item
                                   if any(t.get("target_type") == observed_target.get("target_type") and
                                          str(t.get("target_id")) == str(observed_target.get("target_id"))
                                          for t in (x.get("target_refs") or []) if isinstance(t, dict))]
                    if len(same_target) == 1:
                        selected_match = same_target[0]
                elif len(same_item) == 1:
                    selected_match = same_item[0]
            elif len(choices) == 1 and choices[0].get("suite_item_id") is not None:
                selected_match = choices[0]
            if selected_match is None:
                continue
            # 旧 gate decision 可能没有 item；即使其它来源已有 run_id，也用唯一
            # 冻结关联补齐，才能和 case_results/not_run 合并为同一事实。
            if case.get("suite_item_id") is None:
                case["suite_item_id"] = selected_match["suite_item_id"]
            if not case.get("target_refs"):
                case["target_refs"] = selected_match.get("target_refs") or []
        # API 扁平请求叶子没有 case_id；除了叶子行，还必须保留真实用例汇总，
        # 否则 JUnit 只剩 request-step，无法追溯到套件中的用例/关联。UI 的父
        # 用例已有步骤叶子，继续用 covered 机制避免重复合成 failed。
        existing_case_instances = {
            _case_instance_key(row) for row in rows
            if _numeric_case_id(row.get("case_id") or row.get("id")) is not None}
        executed_nonpass_summaries = []
        for case in summaries:
            if not isinstance(case, dict) or not int(case.get("step_count") or 0):
                continue
            cid = _numeric_case_id(case.get("case_id"))
            if cid is None or str(case.get("ref_type") or "api_case") != "api_case":
                continue
            status = str(case.get("status") or "error")
            if status in ("failed", "error", "timeout", "blocked", "cancelled"):
                # 失败已有真实叶子；不再生成同 case 的第二条 failure/error。
                executed_nonpass_summaries.append(case)
                covered_case_keys.add(_observed_case_key(case))
                continue
            instance_key = _case_instance_key(case)
            if instance_key not in existing_case_instances:
                rows.append({"name": case.get("name") or f"api_case#{cid}",
                             "case_id": cid, "ref_type": "api_case",
                             "suite_item_id": case.get("suite_item_id"),
                             "run_id": case.get("run_id"),
                             "target_refs": case.get("target_refs") or [],
                             "status": status,
                             "error": case.get("error") or case.get("error_message") or "",
                             "duration_ms": int(case.get("duration_ms") or 0),
                             "case_summary": True, "synthetic": False})
                existing_case_instances.add(instance_key)
            covered_case_keys.add(_observed_case_key(case))
        # 旧资产的扁平失败叶子没有 case_id。只有唯一非通过摘要时才补身份，
        # 多 case 无法可靠归属时不猜测、不把别的用例名称写进证据。
        unowned_nonpass = [row for row in rows
                           if _numeric_case_id(row.get("case_id") or row.get("id")) is None and
                           str(row.get("status") or "") in
                           ("failed", "error", "timeout", "blocked", "cancelled")]
        if len(executed_nonpass_summaries) == 1:
            case = executed_nonpass_summaries[0]
            for row in unowned_nonpass:
                row["case_id"] = case.get("case_id")
                row["case_name"] = case.get("name")
                row["ref_type"] = "api_case"
                if case.get("suite_item_id") is not None:
                    row["suite_item_id"] = case.get("suite_item_id")

        emitted_observed: set[tuple] = set()
        for case in observed:
            cid = _numeric_case_id(case.get("case_id"))
            if not isinstance(case, dict) or cid is None:
                continue
            kind = str(case.get("ref_type") or "api_case")
            status = str(case.get("status") or "blocked")
            if status == "missing":
                status = "blocked"
            instance_key = _case_instance_key(case)
            observed_key = _observed_case_key(case)
            if not case.get("suite_item_id") and len(selected_by_case.get((kind, cid), [])) > 1:
                # 重复 case 且旧摘要无 item：只合并状态/错误/run 完全相同的记录，
                # 不同关联不能因 case_id 相同而被吞掉。
                observed_key = observed_key + (
                    str(case.get("status") or ""), str(case.get("error") or case.get("reason") or ""),
                    str(case.get("run_id") or case.get("child_run_id") or ""))
            # 已执行叶子只覆盖它自己的关联；同 case 的 blocked 另一项必须补行。
            # 同一事实的 case_results/not_run/gate decision 只输出一次；但叶子
            # 仅为 skipped 而 case 摘要为 blocked（setup 失败）时，必须升级该事实，
            # 不能被 skipped 叶子覆盖成“主动跳过”。
            existing_instance_rows = [row for row in rows
                                       if _observed_case_key(row) == observed_key]
            if existing_instance_rows and status in ("blocked", "error", "failed", "timeout"):
                for row in existing_instance_rows:
                    if str(row.get("status") or "") == "skipped":
                        row["status"] = status
                        row["error"] = (case.get("error") or case.get("reason") or
                                        row.get("error") or "用例阻断")
                        row["synthetic"] = bool(row.get("synthetic"))
                        row["case_id"] = cid
                        row["ref_type"] = kind
                        if case.get("suite_item_id") is not None:
                            row["suite_item_id"] = case.get("suite_item_id")
                        if case.get("run_id"):
                            row["run_id"] = case.get("run_id")
                        row["reason_code"] = case.get("reason_code") or "case_blocked"
            if observed_key in emitted_observed or observed_key in seen_case_keys or \
                    observed_key in covered_case_keys:
                continue
            emitted_observed.add(observed_key)
            seen_case_keys.add(observed_key)
            rows.append({"name": case.get("name") or f"{kind}#{cid}",
                         "case_id": cid, "ref_type": kind, "status": status,
                         "suite_item_id": case.get("suite_item_id"),
                         "run_id": case.get("run_id"),
                         "target_refs": case.get("target_refs") or [],
                         "error": case.get("error") or case.get("reason") or "未实际执行/缺少步骤证据",
                         "duration_ms": 0, "synthetic": True})
    if asset is not None:
        try:
            asset_total = int(asset.total or 0)
            asset_blocked = int(asset.blocked or 0)
        except (TypeError, ValueError):
            asset_total, asset_blocked = 0, 0
        if asset_total == 0 and asset_blocked > 0 and item.target_type == "api_case":
            # 旧/简化 API 资产可能没有 case_summaries，但明确持久化了 blocked。
            # 单目标下只把首条主流程 skipped 升级为 blocked；后续未执行叶子仍 skipped。
            for row in rows:
                if str(row.get("status") or "") == "skipped":
                    row["status"] = "blocked"
                    row["case_id"] = item.target_id
                    row["ref_type"] = "api_case"
                    row["error"] = (item.error or row.get("error") or
                                    "前置 setup 未通过，主流程被阻断")
                    row["reason_code"] = "api_setup_blocked"
                    break
        row_statuses = {str(r.get("status") or "") for r in rows}
        has_non_pass = bool(row_statuses & {"failed", "error", "timeout", "blocked",
                                            "cancelled", "skipped"})
        gate = asset.gate if isinstance(asset.gate, dict) else {}
        no_effective_gate = gate.get("reason_code") == "no_effective_tests"
        # 空 IF、0 次 LOOP、wait-only 的容器可能显示 passed，但执行器没有
        # 有效测试项且总门禁为 blocked。不能让这种 passed 容器成为唯一 JUnit
        # testcase；全 skipped 则继续如实报告 skipped。
        if (asset_total == 0 and not has_non_pass and
                (asset_blocked > 0 or no_effective_gate or item.status == "blocked")):
            rows = [{"name": item.target_name or f"{item.target_type}#{item.target_id}",
                     "case_id": item.target_id if item.target_type == "api_case" else None,
                     "ref_type": item.target_type, "status": "blocked",
                     "error": (item.error or gate.get("reason_code") or
                               "没有有效测试步骤（no_effective_tests）"),
                     "duration_ms": 0, "synthetic": True,
                     "reason_code": "no_effective_tests"}]
    if any(r.get("synthetic") and r.get("case_id") is not None for r in rows):
        # UI 响应可能额外带一条无 case_id 的“后续用例跳过”聚合展示节点；
        # 已展开真实 blocked 用例时，JUnit 不再重复统计该占位。
        rows = [r for r in rows if not (
            r.get("case_id") is None and "后续用例因前置失败跳过" in str(r.get("name") or ""))]
    if not rows:
        # 无步骤证据本身就是阻断/错误，不能生成 0 测试的空 JUnit 还显示通过。
        status = item.status if item.status in ("failed", "error", "timeout", "blocked", "skipped") else "error"
        rows.append({"name": item.target_name or f"{item.target_type}#{item.target_id}",
                     "status": status, "error": item.error or "没有可报告的步骤证据",
                     "duration_ms": 0, "synthetic": True})
    return rows


def build_junit(run: m.CiRun, items: list[m.CiRunItem], assets: dict[int, m.AssetRun]) -> bytes:
    gate = run.gate or {}
    root = ET.Element("testsuites", {
        "name": f"ci-run-{run.id}", "project": str(run.project_id),
        "commit": xml_text(run.target_commit or run.commit),
        "branch": xml_text(run.branch), "repo": xml_text(run.repo),
        "status": xml_text(run.status), "gate_passed": str(bool(gate.get("passed"))).lower(),
        "exit_code": str(gate.get("exit_code") if gate.get("exit_code") is not None else ""),
        "reason_code": xml_text(str(gate.get("reason_code") or "")),
    })
    total = failures = errors = skipped = 0
    for item in items:
        asset = assets.get(int(item.run_id or 0))
        rows = test_rows_for_asset(asset, item)
        failures += sum(r.get("status") == "failed" for r in rows)
        errors += sum(r.get("status") in ("error", "blocked", "timeout", "cancelled") for r in rows)
        skipped += sum(r.get("status") == "skipped" for r in rows)
        total += len(rows)
        suite = ET.SubElement(root, "testsuite", {
            "name": xml_text(f"{item.target_type}:{item.target_name or item.target_id}"),
            "tests": str(len(rows)),
            "failures": str(sum(r.get("status") == "failed" for r in rows)),
            "errors": str(sum(r.get("status") in ("error", "blocked", "timeout", "cancelled") for r in rows)),
            "skipped": str(sum(r.get("status") == "skipped" for r in rows)),
            "time": f"{sum(float(r.get('duration_ms') or 0) for r in rows) / 1000:.3f}",
            "timestamp": xml_text(run.created_at.isoformat() if run.created_at else ""),
            "hostname": xml_text(f"ci-run-{run.id}"),
        })
        for row in rows:
            status = row.get("status") or "error"
            case = ET.SubElement(suite, "testcase", {
                "classname": xml_text(row.get("agent") or row.get("suite") or item.target_type),
                "name": xml_text(
                    (f"{row['case_name']} / {row.get('name')}"
                     if row.get("case_name") and row.get("name") and
                     row.get("name") != row.get("case_name")
                     else (row.get("name") or row.get("case_name") or row.get("id") or "unnamed"))),
                "time": f"{max(0.0, float(row.get('duration_ms') or 0)) / 1000:.3f}",
            })
            if status == "failed":
                node = ET.SubElement(case, "failure", {
                    "message": xml_text(row.get("error") or "断言失败", 1000)})
                node.text = xml_text(json.dumps(row.get("assertions") or row, ensure_ascii=False,
                                                default=str), 20000)
            elif status in ("error", "blocked", "timeout", "cancelled"):
                node = ET.SubElement(case, "error", {
                    "type": xml_text(status), "message": xml_text(row.get("error") or status, 1000)})
                node.text = xml_text(row.get("logs") or row.get("error") or "", 20000)
            elif status == "skipped":
                ET.SubElement(case, "skipped", {"message": xml_text(row.get("error") or "skipped", 800)})
        props = ET.SubElement(suite, "properties")
        gate_json = json.dumps(run.gate or {}, ensure_ascii=False, sort_keys=True, default=str)
        ET.SubElement(props, "property", {"name": "ai-test-ci-run", "value": str(run.id)})
        ET.SubElement(props, "property", {"name": "ai-test-gate", "value": xml_text(gate_json)})
        attempt_rows = (item.result or {}).get("attempts") or []
        if len(attempt_rows) > 1:
            # item.result 保存安全摘要；完整逐次 run_id 由 API attempts 端点查询。
            ET.SubElement(props, "property", {"name": "ai-test-attempts",
                                              "value": str(len(attempt_rows))})
            ET.SubElement(props, "property", {"name": "ai-test-first-attempt",
                                              "value": xml_text(json.dumps(
                                                  (item.result or {}).get("first_attempt") or {},
                                                  ensure_ascii=False))})
    root.set("tests", str(total)); root.set("failures", str(failures))
    root.set("errors", str(errors)); root.set("skipped", str(skipped))
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def report_html(run: m.CiRun, data: dict) -> str:
    gate = run.gate or {}
    rows = []
    for target in data.get("targets") or []:
        rows.append("<tr>" + "".join(f"<td>{html.escape(str(value))}</td>" for value in (
            target.get("target_type"), target.get("name") or f"#{target.get('target_id')}",
            target.get("status"), target.get("run_id") or "", target.get("error") or "")) + "</tr>")
    reasons = "".join(f"<li>{html.escape(str(x))}</li>" for x in gate.get("reasons") or [])
    failed_rows = []
    for target in data.get("targets") or []:
        result = target.get("result") or {}
        cases = result.get("cases") or []
        if not cases and target.get("status") in ("failed", "error", "timeout", "blocked"):
            cases = [{"name": target.get("name"), "status": target.get("status"),
                      "error": target.get("error") or ""}]
        for case in cases:
            if not isinstance(case, dict) or case.get("status") not in (
                    "failed", "error", "timeout", "blocked", "skipped"):
                continue
            failed_rows.append("<li>" + html.escape(str(case.get("name") or
                                f"case:{case.get('case_id')}")) +
                               " [" + html.escape(str(case.get("status"))) + "] " +
                               html.escape(str(case.get("error") or case.get("error_message") or "")) +
                               "</li>")
    failed_section = ("<h2>失败/未执行用例</h2><ul>" + "".join(failed_rows) + "</ul>") if failed_rows else ""
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>CI Run {run.id}</title><style>body{{font-family:system-ui;max-width:1100px;margin:32px auto;padding:0 16px}}
table{{border-collapse:collapse;width:100%}}th,td{{border:1px solid #ddd;padding:8px;text-align:left}}
.pass{{color:#087f5b}}.fail{{color:#c92a2a}}code{{background:#f1f3f5;padding:2px 5px}}</style>
<h1>CI Run #{run.id} <span class="{ 'pass' if gate.get('passed') else 'fail'}">{html.escape(str(run.status))}</span></h1>
<p>project={run.project_id} commit=<code>{html.escape(run.target_commit or run.commit or '')}</code>
branch=<code>{html.escape(run.branch)}</code> repo=<code>{html.escape(run.repo)}</code></p>
<p>exit_code={gate.get('exit_code')} reason_code=<code>{html.escape(str(gate.get('reason_code') or ''))}</code></p>
<ul>{reasons}</ul>{failed_section}<table><thead><tr><th>类型</th><th>名称</th><th>状态</th><th>Run</th><th>错误</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></html>"""


def unified_asset_dict(db: Session, run: m.AssetRun) -> dict:
    counts = {"total": run.total, "passed": run.passed, "failed": run.failed,
              "error": run.error, "timeout": run.timeout, "skipped": run.skipped,
              "blocked": run.blocked, "passed_rate": run.passed_rate}
    gate = run.gate or evaluate_gate(counts)
    # AssetRun.status 是本目标自身门禁/执行结论；CI 批次可能依据冻结预算放行
    # 其中的普通失败。发布是否阻断必须查询 ref_type=ci，而不是把两者混为一谈。
    execution_status = ("timeout" if run.timeout else "error" if run.error else
                        "blocked" if run.blocked else "failed" if run.failed else
                        "passed" if run.status == "passed" else run.status)
    context = run.context if isinstance(run.context, dict) else {}
    return {"ref": f"run:{run.id}", "run_id": run.id, "project_id": run.project_id,
            "status": run.status, "execution_status": execution_status,
            "gate_scope": "asset_run", "ci_run_id": context.get("ci_run_id"),
            "release_gate_ref": (f"ci:{context['ci_run_id']}" if context.get("ci_run_id") else None),
            "counts": counts, **counts,
            "gate": gate, "exit_code": gate.get("exit_code"), "reason_code": gate.get("reason_code"),
            # 该字典也通过 /api/ci/unified-status 返回给 Service Token；普通用户
            # 的 /api/asset-runs 链接不能作为 CI 下载地址。
            "report_url": f"/api/ci/asset-runs/{run.id}/report",
            "finished_at": run.finished_at.isoformat() if run.finished_at else None}


def unified_task_dict(task: m.Task) -> dict:
    result = task.result or {}
    counts = {k: int(result.get(k) or 0) for k in
              ("total", "passed", "failed", "error", "timeout", "skipped", "blocked")}
    counts["passed_rate"] = float(result.get("passed_rate") or 0.0)
    gate = result.get("gate") or {}
    if not gate and task.status in ("done", "failed", "cancelled"):
        gate = evaluate_gate(counts)
    if task.status in ("pending", "running"):
        status = "running" if task.status == "running" else "queued"
    elif gate:
        status = ("passed" if gate.get("passed") else
                  "timeout" if gate.get("exit_code") == 3 else
                  "blocked" if gate.get("exit_code") in (2, 4) else "failed")
    else:
        status = result.get("execution_status") or "failed"
    return {"ref": f"task:{task.id}", "task_id": task.id, "project_id": task.project_id,
            "status": status, "counts": counts, **counts,
            "gate": gate, "exit_code": gate.get("exit_code"), "reason_code": gate.get("reason_code"),
            "report_url": f"/api/ci/tasks/{task.id}/report",
            "finished_at": task.finished_at.isoformat() if task.finished_at else None}
