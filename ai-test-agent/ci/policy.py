"""CI 质量策略规范化、版本指纹与运行时关键用例快照。"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any

from sqlalchemy.orm import Session

from web import models as m

POLICY_VERSION = "ci-gate-v2"
POLICY_KEYS = ("min_pass_rate", "max_failed", "allow_skipped",
               "critical_case_ids", "critical_tags", "required_case_ids",
               "critical_names")


class PolicyError(ValueError):
    pass


def _id_list(value: Any, field: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 500:
        raise PolicyError(f"{field} 必须是最多 500 项的整数或 api:/ui: 限定数组")
    result: set[Any] = set()
    for raw in value:
        if isinstance(raw, bool):
            raise PolicyError(f"{field} 含非法 ID")
        kind = ""
        number = raw
        if isinstance(raw, str) and ":" in raw:
            kind, number = raw.split(":", 1)
            kind = {"api": "api_case", "api_case": "api_case",
                    "ui": "ui_case", "ui_case": "ui_case"}.get(kind, kind)
            if kind not in ("api_case", "ui_case"):
                raise PolicyError(f"{field} 类型必须是 api/ui/api_case/ui_case")
        try:
            if isinstance(number, bool):
                raise ValueError
            cid = int(number)
        except (TypeError, ValueError):
            raise PolicyError(f"{field} 含非法 ID")
        if cid <= 0 or cid > 2_147_483_647 or str(number).strip() != str(cid):
            raise PolicyError(f"{field} 含非法 ID")
        result.add(f"{kind}:{cid}" if kind else cid)
    return sorted(result, key=lambda x: str(x))


def _text_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 100:
        raise PolicyError(f"{field} 必须是最多 100 项的字符串数组")
    result = set()
    for raw in value:
        text = str(raw or "").strip()
        if not text or len(text) > 64:
            raise PolicyError(f"{field} 含空标签或超过 64 字符的标签")
        result.add(text)
    return sorted(result)


def normalize_policy(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = raw or {}
    if not isinstance(raw, dict):
        raise PolicyError("gate 必须是对象")
    unknown = set(raw) - set(POLICY_KEYS)
    if unknown:
        raise PolicyError("不支持的 gate 配置: " + ", ".join(sorted(unknown)))
    if isinstance(raw.get("min_pass_rate"), bool):
        raise PolicyError("min_pass_rate 必须是 0..100 的有限数字，不能是布尔值")
    try:
        rate = float(raw.get("min_pass_rate", 100.0))
        failed = int(raw.get("max_failed", 0))
    except (TypeError, ValueError, OverflowError):
        raise PolicyError("min_pass_rate/max_failed 必须是数字")
    if not math.isfinite(rate) or not 0 <= rate <= 100:
        raise PolicyError("min_pass_rate 必须是 0..100 的有限数字")
    if isinstance(raw.get("max_failed"), bool) or failed < 0 or failed != raw.get("max_failed", 0) \
            and str(raw.get("max_failed", "")).strip() != str(failed):
        raise PolicyError("max_failed 必须是非负整数")
    if raw.get("allow_skipped", False) not in (True, False):
        raise PolicyError("allow_skipped 必须是布尔值")
    names = _text_list(raw.get("critical_names"), "critical_names")
    return {
        "min_pass_rate": rate,
        "max_failed": failed,
        "allow_skipped": bool(raw.get("allow_skipped", False)),
        "critical_case_ids": _id_list(raw.get("critical_case_ids"), "critical_case_ids"),
        "critical_tags": _text_list(raw.get("critical_tags"), "critical_tags"),
        "required_case_ids": _id_list(raw.get("required_case_ids"), "required_case_ids"),
        "critical_names": names,
    }


def fingerprint(policy: dict[str, Any]) -> str:
    raw = json.dumps(policy, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def project_default(db: Session, project: m.Project) -> tuple[dict[str, Any], int]:
    try:
        return normalize_policy(project.gate_policy or {}), int(project.gate_policy_revision or 0)
    except PolicyError as exc:
        raise PolicyError(f"项目默认 gate_policy 非法: {exc}")


def resolve_policy(db: Session, project: m.Project, override: dict[str, Any] | None) -> dict[str, Any]:
    default, revision = project_default(db, project)
    if override is not None:
        if not isinstance(override, dict):
            raise PolicyError("gate 必须是对象")
        # 请求提供的字段覆盖项目默认值；未提供字段继承默认值。
        merged = {**default, **override}
        source = "project_default+request" if project.gate_policy else "request"
    else:
        merged = default
        source = "project_default" if project.gate_policy else "system_default"
    normalized = normalize_policy(merged)
    return {**normalized, "version": POLICY_VERSION, "revision": revision,
            "source": source, "fingerprint": fingerprint(normalized)}


def _case_entry(row: Any, ref_type: str, reasons: list[str]) -> dict[str, Any]:
    return {"ref_type": ref_type, "case_id": row.id, "name": row.name,
            "version": int(getattr(row, "version", 1) or 1),
            "tags": list(getattr(row, "tags", None) or []),
            "matched_by": reasons}


def freeze_cases(db: Session, project_id: int, targets: list[dict],
                 policy: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """返回 selected/expected-critical/required 快照；只读触发时的数据库状态。"""
    # 普通单例目标按 (kind, case_id) 去重；套件成员每次关联都有独立 suite_item_id，
    # 不能因同一 case_id 出现两次而覆盖前一次变量、critical 与 target_refs。
    selected: dict[tuple[str, int, int], dict[str, Any]] = {}
    suite_members: list[dict[str, Any]] = []
    for target in targets:
        kind, tid, row = target["target_type"], target["target_id"], target["row"]
        if kind == "api_case":
            entry = _case_entry(row, "api_case", ["target"])
            entry["target_refs"] = [{"target_type": "api_case", "target_id": row.id}]
            selected[("api_case", row.id, 0)] = entry
        elif kind == "ui_case":
            entry = _case_entry(row, "ui_case", ["target"])
            entry["target_refs"] = [{"target_type": "ui_case", "target_id": row.id}]
            selected[("ui_case", row.id, 0)] = entry
        elif kind == "api_suite":
            links = db.query(m.ApiSuiteCase).filter_by(suite_id=row.id, enabled=True).order_by(
                m.ApiSuiteCase.sort_order, m.ApiSuiteCase.id).all()
            for link in links:
                case = db.get(m.ApiCase, link.case_id)
                if case is None or case.project_id != project_id:
                    continue
                entry = _case_entry(case, "api_case", ["suite"])
                entry["suite_id"] = row.id
                entry["suite_item_id"] = link.id
                entry["suite_critical"] = bool(link.critical)
                entry["target_refs"] = [{"target_type": "api_suite", "target_id": row.id}]
                suite_members.append(entry)
                direct_key = ("api_case", case.id, 0)
                if direct_key in selected:
                    selected[direct_key].setdefault("target_refs", []).append(
                        {"target_type": "api_suite", "target_id": row.id})
                selected[("api_case", case.id, link.id)] = entry
        elif kind == "ui_suite":
            for cid in row.case_ids or []:
                case = db.get(m.UiCase, int(cid))
                if case is None or case.project_id != project_id:
                    continue
                entry = _case_entry(case, "ui_case", ["suite"])
                entry["suite_id"] = row.id
                # UI 套件目前以有序 case_ids 编排，没有独立关联行；用运行时槽位
                # 形成稳定的 (suite_id, suite_index) 身份，区分重复 case。
                suite_index = len([x for x in suite_members
                                   if x.get("suite_id") == row.id and x.get("ref_type") == "ui_case"])
                # 跨套件不能只存槽位 0：不同套件的第 0 项会互相覆盖。
                item_key = f"ui_suite:{row.id}:item:{suite_index}"
                entry["suite_item_id"] = item_key
                entry["suite_index"] = suite_index
                entry["target_refs"] = [{"target_type": "ui_suite", "target_id": row.id}]
                suite_members.append(entry)
                direct_key = ("ui_case", case.id, 0)
                if direct_key in selected:
                    selected[direct_key].setdefault("target_refs", []).append(
                        {"target_type": "ui_suite", "target_id": row.id})
                selected[("ui_case", case.id, item_key)] = entry

    def parse_ref(raw: Any) -> tuple[str, int]:
        if isinstance(raw, str) and ":" in raw:
            kind, number = raw.split(":", 1)
            kind = {"api": "api_case", "api_case": "api_case",
                    "ui": "ui_case", "ui_case": "ui_case"}.get(kind)
            if kind is None:
                raise PolicyError(f"非法用例类型: {kind}")
            number = number.strip()
            if not number.isdigit() or not 1 <= int(number) <= 2_147_483_647:
                raise PolicyError("非法用例 ID")
            return kind, int(number)
        if isinstance(raw, bool):
            raise PolicyError("非法用例 ID")
        try:
            cid = int(raw)
        except (TypeError, ValueError):
            raise PolicyError("非法用例 ID")
        if cid <= 0 or cid > 2_147_483_647 or str(raw).strip() != str(cid):
            raise PolicyError("非法用例 ID")
        return "", cid

    def lookup(kind: str, cid: int):
        if kind == "api_case":
            row = db.get(m.ApiCase, cid)
        elif kind == "ui_case":
            row = db.get(m.UiCase, cid)
        else:
            row = db.get(m.ApiCase, cid) or db.get(m.UiCase, cid)
        # 未选中的跨项目 ID 只能显示匿名 #id，禁止泄漏他项目名称/版本。
        return row if row is not None and int(getattr(row, "project_id", 0) or 0) == project_id else None

    explicit_critical = [parse_ref(x) for x in policy["critical_case_ids"]]
    required = [parse_ref(x) for x in policy["required_case_ids"]]
    tags = set(policy["critical_tags"])
    critical_names = set(policy.get("critical_names") or [])
    critical: dict[tuple[str, int, int], dict[str, Any]] = {}
    missing: list[dict[str, Any]] = []
    for requested_kind, cid in explicit_critical:
        matches = [entry for (kind, tid, item_id), entry in selected.items()
                   if cid == tid and (not requested_kind or kind == requested_kind)]
        if not matches:
            # 显式 ID 未选中也必须留下可诊断快照，执行时会判缺失。
            row = lookup(requested_kind, cid)
            kind = requested_kind or ("api_case" if isinstance(row, m.ApiCase) else "ui_case" if row else "api_case")
            missing.append({"ref_type": kind, "case_id": cid,
                            "name": getattr(row, "name", "") or f"#{cid}",
                            "version": int(getattr(row, "version", 1) or 1),
                            "matched_by": ["explicit_critical_id"], "selected": False})
        for entry in matches:
            item = dict(entry)
            item["matched_by"] = sorted(set(item["matched_by"] + ["explicit_critical_id"]))
            critical[(entry["ref_type"], cid, str(entry.get("suite_item_id") or 0))] = item
    # 名称也必须在触发时冻结；否则执行器只收到 critical_names，汇总丢 results 时会绕过。
    if critical_names:
        name_rows = []
        for model, kind in ((m.ApiCase, "api_case"), (m.UiCase, "ui_case")):
            name_rows.extend((kind, row) for row in db.query(model).filter(
                model.project_id == project_id, model.name.in_(critical_names)).all())
        known_names = {row.name for _, row in name_rows}
        for name in sorted(critical_names - known_names):
            missing.append({"ref_type": "name", "case_id": None, "name": name,
                            "version": None, "matched_by": ["critical_name"], "selected": False})
        for kind, row in name_rows:
            matches = [(key, entry) for key, entry in selected.items()
                       if key[0] == kind and key[1] == row.id]
            if not matches:
                entry = _case_entry(row, kind, ["critical_name"])
                entry["selected"] = False
                missing.append(entry)
            for key, entry in matches:
                item = dict(entry)
                item["matched_by"] = sorted(set(item["matched_by"] + ["critical_name"]))
                critical[key] = item
    for (kind, cid, item_id), entry in selected.items():
        matched_tags = sorted(tags.intersection(str(x) for x in entry.get("tags") or []))
        if matched_tags:
            item = dict(entry)
            item["matched_by"] = sorted(set(item["matched_by"] + ["critical_tag:" + x for x in matched_tags]))
            critical[(kind, cid, item_id)] = item
        # 套件关联上的 critical 是既有手工执行语义，CI 同样冻结，但只针对该关联。
        if entry.get("suite_critical"):
            item = dict(entry)
            item["matched_by"] = sorted(set(item["matched_by"] + ["suite_critical"]))
            critical[(kind, cid, item_id)] = item

    required_snapshot = []
    for requested_kind, cid in required:
        matches = [entry for (kind, tid, item_id), entry in selected.items()
                   if tid == cid and (not requested_kind or kind == requested_kind)]
        if not matches:
            row = lookup(requested_kind, cid)
            kind = requested_kind or ("api_case" if isinstance(row, m.ApiCase) else "ui_case" if row else "api_case")
            required_snapshot.append({"ref_type": kind, "case_id": cid,
                                      "name": getattr(row, "name", "") or f"#{cid}",
                                      "version": int(getattr(row, "version", 1) or 1),
                                      "selected": False})
        for entry in matches:
            item = dict(entry)
            item["selected"] = True
            required_snapshot.append(item)
    return list(selected.values()), list(critical.values()) + missing, required_snapshot
