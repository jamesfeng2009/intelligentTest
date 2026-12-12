"""CI 批次编排：同步校验/幂等创建，后台顺序执行目标并统一落库。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import threading
import traceback
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from web import models as m
from web.db import SessionLocal
from web.execution import empty_counts, evaluate_gate, normalize_status, sanitize_error
from web.api_assets import redact_evidence

_ALLOWED_TARGETS = {
    "suite_ids": ("api_suite", m.ApiSuite),
    "case_ids": ("api_case", m.ApiCase),
    "ui_suite_ids": ("ui_suite", m.UiSuite),
    "ui_case_ids": ("ui_case", m.UiCase),
}
_WORKERS: dict[str, threading.Thread] = {}
_WORKERS_LOCK = threading.Lock()
_INSTANCE_ID = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
_HEARTBEAT_SECONDS = 15
_STALE_AFTER_SECONDS = 60
_TERMINAL_RUN_STATUSES = {"passed", "failed", "error", "timeout", "blocked", "cancelled"}
_ACTIVE_RUN_STATUSES = {"queued", "running"}
log = logging.getLogger("ai_test.ci")


class LeaseLost(RuntimeError):
    """批次已被恢复者收口或所有权变更，旧 worker 不得再写任何终态。"""


class CiProtocolError(ValueError):
    def __init__(self, message: str, reason_code: str = "invalid_request", status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.reason_code = reason_code
        self.status_code = status_code


MAX_DB_ID = 2_147_483_647


def strict_id(raw: Any, field: str, *, allow_zero: bool = False) -> int:
    """只接受数据库范围内的整数或十进制整数字符串，拒绝 bool/小数/科学计数。"""
    if isinstance(raw, bool):
        raise CiProtocolError(f"{field} 必须是整数 ID", "invalid_target", 400)
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        value = int(raw.strip())
    else:
        raise CiProtocolError(f"{field} 必须是整数 ID", "invalid_target", 400)
    minimum = 0 if allow_zero else 1
    if value < minimum or value > MAX_DB_ID:
        raise CiProtocolError(f"{field} 超出有效 ID 范围", "invalid_target", 400)
    return value


def canonical_request(payload: dict) -> str:
    """只对影响执行的字段计算指纹；等待/展示选项不破坏幂等。"""
    keys = ("project_id", "suite_ids", "case_ids", "ui_suite_ids", "ui_case_ids",
            "environment_id", "base_url", "auth_id", "variables", "timeout_seconds",
            "gate", "commit", "base_commit", "target_commit", "branch", "repo",
            "pr_number", "pr_url", "trigger_source", "confirm_write_scope", "fail_fast",
            "browser", "trace", "retry", "max_attempts", "retry_backoff_seconds")
    # 所有执行相关字段都参与稳定结构；缺失、null、空串等“未提供”表示不应
    # 因 JSON 键集合不同而产生不同幂等 fingerprint。
    clean = {key: payload.get(key) for key in keys}
    for key in ("suite_ids", "case_ids", "ui_suite_ids", "ui_case_ids"):
        if clean.get(key) is not None and not isinstance(clean[key], list):
            raise CiProtocolError(f"{key} 必须是整数 ID 数组", "invalid_target", 400)
        clean[key] = sorted({strict_id(x, key) for x in (clean.get(key) or [])})
    for key in ("environment_id", "auth_id"):
        clean[key] = (strict_id(clean[key], key, allow_zero=True)
                      if clean.get(key) not in (None, "", 0) else None)
    for key in ("project_id", "pr_number"):
        clean[key] = (strict_id(clean[key], key)
                      if clean.get(key) not in (None, "") else None)
    for key in ("base_url", "commit", "base_commit", "target_commit", "branch",
                "repo", "pr_url", "trigger_source"):
        if clean.get(key) == "":
            clean[key] = None
    raw_timeout = clean.get("timeout_seconds")
    if raw_timeout in (None, ""):
        clean["timeout_seconds"] = None
    else:
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, int) or not 1 <= raw_timeout <= 86400:
            raise CiProtocolError("timeout_seconds 必须是 1..86400 的整数秒",
                                  "invalid_timeout_seconds", 400)
        clean["timeout_seconds"] = raw_timeout
    if clean.get("variables") is None:
        clean["variables"] = {}
    elif not isinstance(clean["variables"], dict):
        raise CiProtocolError("variables 必须是 JSON 对象", "invalid_variables", 400)
    if clean.get("gate") is None:
        clean["gate"] = {}
    for key in ("confirm_write_scope", "fail_fast"):
        if clean.get(key) is None:
            clean[key] = False
    return json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      default=str)


def request_hash(payload: dict) -> str:
    return hashlib.sha256(canonical_request(payload).encode("utf-8")).hexdigest()


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _row_content(row: Any, fields: tuple[str, ...]) -> dict:
    """只把影响真实执行的列纳入指纹；调用方仅持久化哈希，不持久化原值。"""
    return {key: getattr(row, key, None) for key in fields} if row is not None else {}


def _endpoint_content(db: Session, steps: Any) -> list[dict]:
    """收集步骤（含条件/循环嵌套）真实引用的 Endpoint 内容。"""
    ids: set[int] = set()

    def walk(nodes: Any) -> None:
        if isinstance(nodes, list):
            for node in nodes:
                walk(node)
        elif isinstance(nodes, dict):
            if nodes.get("endpoint_id"):
                try:
                    ids.add(int(nodes["endpoint_id"]))
                except (TypeError, ValueError):
                    pass
            for key in ("then", "else", "body", "steps"):
                walk(nodes.get(key))

    walk(steps)
    result = []
    for eid in sorted(ids):
        endpoint = db.get(m.ApiEndpoint, eid)
        result.append({"id": eid, "content": _row_content(endpoint, (
            "project_id", "method", "path", "protocol", "messages", "base_url", "headers",
            "params", "body", "pre_script", "post_script", "assertions", "extractors"))})
    return result


def _walk_execution_nodes(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_execution_nodes(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _walk_execution_nodes(child)


_API_EXECUTION_FIELDS = (
    "version", "content_hash", "environment_id", "endpoint_id", "steps",
    "setup_steps", "teardown_steps", "variables", "pre_script", "post_script",
    "cleanup_policy", "resource_plan",
)


def _api_runtime_refs(db: Session, case: Any, environment_ids: set[int],
                      auth_ids: set[int], endpoint_content: list[dict]) -> None:
    """收集 API 主流程及生命周期步骤的真实环境、鉴权和 endpoint 引用。"""
    if case is None:
        return
    if getattr(case, "environment_id", 0):
        environment_ids.add(int(case.environment_id))
    nodes: list[Any] = [getattr(case, "steps", None), getattr(case, "setup_steps", None),
                        getattr(case, "teardown_steps", None)]
    if getattr(case, "endpoint_id", 0):
        nodes.append({"endpoint_id": case.endpoint_id})
    endpoint_content.extend(_endpoint_content(db, nodes))
    for node in _walk_execution_nodes(nodes):
        if node.get("auth_ref"):
            try:
                auth_ids.add(int(node["auth_ref"]))
            except (TypeError, ValueError):
                # 非法引用由真实执行入口在发请求前拒绝；指纹阶段不吞成 0。
                auth_ids.add(-1)


def _api_setup_ids(case: Any) -> list[int]:
    raw = getattr(case, "api_setup_case_ids", None) or []
    if not isinstance(raw, (list, tuple)):
        raise CiProtocolError("UI 用例的 api_setup_case_ids 必须是数组",
                              "invalid_api_setup_case_ids", 409)
    result = []
    for value in raw:
        try:
            result.append(strict_id(value, "api_setup_case_ids"))
        except CiProtocolError:
            raise CiProtocolError("UI setup 用例 ID 非法，请修复后重新触发",
                                  "invalid_api_setup_case_ids", 409)
    return result


def _collect_ui_setups(db: Session, case: Any, project_id: int,
                       setup_members: list[dict], visited: set[int],
                       environment_ids: set[int], auth_ids: set[int],
                       endpoint_content: list[dict]) -> None:
    """UI setup 会实际调用 API；其完整内容必须进入排队指纹和写扫描。"""
    for setup_id in _api_setup_ids(case):
        if setup_id in visited:
            continue
        visited.add(setup_id)
        setup = db.get(m.ApiCase, setup_id)
        if setup is None or int(setup.project_id or 0) != project_id:
            # 与 ui_orch._run_api_setup 的项目归属校验一致，绝不执行跨项目 setup。
            raise CiProtocolError(f"UI setup API 用例 #{setup_id} 不存在或不属于项目",
                                  "api_setup_not_found", 404)
        _api_runtime_refs(db, setup, environment_ids, auth_ids, endpoint_content)
        content = _row_content(setup, _API_EXECUTION_FIELDS)
        setup_members.append({
            "ref_type": "api_setup", "case_id": setup.id,
            "version": int(setup.version or 1),
            "content_hash": setup.content_hash or "",
            "content_digest": hashlib.sha256(_stable_json(content).encode()).hexdigest(),
        })


def _request_context_content(db: Session, project_id: int, payload: dict | None,
                             environment_ids: set[int] | None = None,
                             auth_ids: set[int] | None = None) -> dict:
    """排队期间环境、认证或全局变量被修改也属于执行内容漂移。

    仅将密文/变量值用于单次 SHA-256 计算，返回结构仍是可序列化的内容摘要，
    最终写库的是整个 payload 的哈希，不保存这些秘密原值。
    """
    payload = payload or {}
    explicit_env = strict_id(payload.get("environment_id"), "environment_id", allow_zero=True) \
        if payload.get("environment_id") not in (None, "") else 0
    auth_id = strict_id(payload.get("auth_id"), "auth_id", allow_zero=True) \
        if payload.get("auth_id") not in (None, "") else 0
    env_ids = {int(x) for x in (environment_ids or set()) if x}
    if explicit_env:
        env_ids.add(explicit_env)
    credential_ids = {int(x) for x in (auth_ids or set()) if x}
    if auth_id:
        credential_ids.add(auth_id)
    envs = [db.get(m.ApiEnvironment, eid) for eid in sorted(env_ids)]
    auths = [db.get(m.ApiAuthCredential, aid) for aid in sorted(credential_ids)]
    env_filter = m.ApiVariablePool.environment_id.in_(sorted(env_ids | {0}))
    variables = db.query(m.ApiVariablePool).filter(
        m.ApiVariablePool.project_id == project_id, env_filter).order_by(m.ApiVariablePool.id).all()
    return {
        "environment_id": explicit_env,
        "environment_ids": sorted(env_ids),
        "base_url": str(payload.get("base_url") or ""),
        # 只参与 SHA-256 计算；触发侧传原始变量，执行侧传解密副本。
        "request_variables": payload.get("variables") or {},
        "environments": [_row_content(env, ("project_id", "is_default", "base_url",
                                            "headers", "variables")) for env in envs],
        "auth": [_row_content(a, ("project_id", "auth_type", "config_encrypted")) for a in auths],
        "variable_pool": [_row_content(x, ("environment_id", "key", "value", "source", "ref_from"))
                          for x in variables],
    }


def target_content(db: Session, target_type: str, target_id: int, row: Any,
                   request_snapshot: dict | None = None) -> tuple[str, list[dict]]:
    """返回完整执行内容指纹与成员版本。

    不只依赖 version/content_hash：旧数据可能 hash 为空或编辑未升版，因此直接
    对 steps/variables/套件关系等真实执行输入做哈希。秘密只参与哈希计算。
    """
    import hashlib
    members: list[dict] = []
    if target_type == "api_case":
        target_fields = ("version", "content_hash", "environment_id", "endpoint_id", "steps",
                         "variables", "pre_script", "post_script")
    elif target_type == "api_suite":
        target_fields = ("version", "content_hash", "environment_id", "variables",
                         "fail_strategy", "execution_mode")
    elif target_type == "ui_case":
        target_fields = ("version", "content_hash", "engine", "browser", "steps", "variables",
                         "requirement_ids", "element_ids", "api_setup_case_ids")
    elif target_type == "ui_suite":
        target_fields = ("version", "content_hash", "case_ids", "variables",
                         "pre_fail_skip", "engine")
    else:
        target_fields = ("version", "content_hash")
    project_id = int(getattr(row, "project_id", 0) or 0)
    environment_ids: set[int] = set()
    auth_ids: set[int] = set()
    visited_api_cases: set[int] = set()
    if getattr(row, "environment_id", 0):
        environment_ids.add(int(row.environment_id))
    default_env = db.query(m.ApiEnvironment).filter_by(
        project_id=project_id, is_default=True).first() if target_type in (
            "api_case", "api_suite") else None
    if default_env is not None:
        environment_ids.add(default_env.id)
    endpoint_content: list[dict] = []
    setup_members: list[dict] = []
    payload: dict[str, Any] = {
        "target": [target_type, target_id, _row_content(row, target_fields)],
    }
    if target_type == "api_suite":
        links = db.query(m.ApiSuiteCase).filter_by(suite_id=target_id).order_by(
            m.ApiSuiteCase.sort_order, m.ApiSuiteCase.id).all()
        for link in links:
            case = db.get(m.ApiCase, link.case_id)
            case_content = _row_content(case, _API_EXECUTION_FIELDS)
            if case is not None:
                _api_runtime_refs(db, case, environment_ids, auth_ids, endpoint_content)
            members.append({"ref_type": "api_case", "case_id": link.case_id,
                            "version": int(getattr(case, "version", 1) or 1) if case else None,
                            "enabled": bool(link.enabled), "sort_order": link.sort_order,
                            "critical": bool(link.critical),
                            # 关联变量可能含密码/token；只保存摘要，不复制原值。
                            "link_variables_digest": hashlib.sha256(
                                _stable_json(link.variables or {}).encode()).hexdigest(),
                            "content_hash": getattr(case, "content_hash", "") if case else "",
                            "content_digest": hashlib.sha256(
                                _stable_json(case_content).encode()).hexdigest()})
    elif target_type == "ui_suite":
        for cid in getattr(row, "case_ids", None) or []:
            case = db.get(m.UiCase, int(cid))
            case_content = _row_content(case, ("version", "content_hash", "engine", "browser",
                                               "steps", "variables", "requirement_ids",
                                               "element_ids", "api_setup_case_ids"))
            members.append({"ref_type": "ui_case", "case_id": int(cid),
                            "version": int(getattr(case, "version", 1) or 1) if case else None,
                            "content_hash": getattr(case, "content_hash", "") if case else "",
                            "content_digest": hashlib.sha256(
                                _stable_json(case_content).encode()).hexdigest()})
            if case is not None:
                _collect_ui_setups(db, case, project_id, setup_members, visited_api_cases,
                                   environment_ids, auth_ids, endpoint_content)
    if target_type == "ui_case":
        _collect_ui_setups(db, row, project_id, setup_members, visited_api_cases,
                           environment_ids, auth_ids, endpoint_content)
    if target_type == "api_case":
        _api_runtime_refs(db, row, environment_ids, auth_ids, endpoint_content)
    if target_type in ("api_case", "ui_case"):
        case_content = _row_content(row, target_fields)
        members.append({"ref_type": target_type, "case_id": target_id,
                        "version": int(getattr(row, "version", 1) or 1),
                        "content_hash": getattr(row, "content_hash", ""),
                        "content_digest": hashlib.sha256(
                            _stable_json(case_content).encode()).hexdigest()})
    deduped_endpoints = {x["id"]: x for x in endpoint_content if x.get("id")}
    payload["members"] = members
    payload["api_setups"] = sorted(setup_members, key=lambda x: x["case_id"])
    payload["endpoints"] = [deduped_endpoints[k] for k in sorted(deduped_endpoints)]
    payload["request_context"] = _request_context_content(
        db, project_id, request_snapshot, environment_ids, auth_ids)
    raw = _stable_json(payload)
    return hashlib.sha256(raw.encode()).hexdigest(), members


_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _walk_api_execution_nodes(value: Any):
    """只遍历会被执行器当作节点/节点 body 的结构，不扫描断言或请求体 JSON。"""
    if isinstance(value, dict):
        yield value
        # IF 的真实分支是 then/else，LOOP 的循环体是 body；children 是执行结果。
        for key in ("then", "else", "body"):
            if isinstance(value.get(key), (list, tuple)):
                yield from _walk_api_execution_nodes(value[key])
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _walk_api_execution_nodes(item)


def _api_case_has_write(db: Session, case: Any) -> bool:
    """与真实 API 执行一致，扫描 main/setup/teardown 及 endpoint 方法。"""
    if case is None:
        return False
    nodes = [getattr(case, "steps", None), getattr(case, "setup_steps", None),
             getattr(case, "teardown_steps", None)]
    if getattr(case, "endpoint_id", 0):
        endpoint = db.get(m.ApiEndpoint, int(case.endpoint_id))
        if endpoint is not None and str(endpoint.method or "").upper() in _WRITE_METHODS:
            return True
    for node in _walk_api_execution_nodes(nodes):
        # 仅 request 节点会发送 method；断言 expected、请求 body 中的同名字段不算。
        if str(node.get("type") or "request") != "request":
            continue
        # 与 test_data_policy 一致：登录/刷新 token 的认证引导是受控例外，
        # 但仅限显式 auth_setup 标记；普通业务 POST 不得搭车。
        if node.get("auth_setup") is True:
            continue
        if str(node.get("method") or "").upper() in _WRITE_METHODS:
            return True
        endpoint_id = node.get("endpoint_id")
        if endpoint_id:
            try:
                endpoint = db.get(m.ApiEndpoint, strict_id(endpoint_id, "endpoint_id"))
            except CiProtocolError:
                # 非法引用会在真实执行前 4xx；不能因无法识别方法而当成只读。
                return True
            if endpoint is not None and str(endpoint.method or "").upper() in _WRITE_METHODS:
                return True
    return False


def _target_has_write(db: Session, target: dict) -> bool:
    row = target["row"]
    kind = target["target_type"]
    if kind == "api_case":
        return _api_case_has_write(db, row)
    if kind == "api_suite":
        links = db.query(m.ApiSuiteCase).filter_by(suite_id=row.id, enabled=True).all()
        return any(_api_case_has_write(db, db.get(m.ApiCase, link.case_id)) for link in links)
    ui_cases = [row] if kind == "ui_case" else [
        db.get(m.UiCase, int(cid)) for cid in (row.case_ids or [])]
    for ui_case in ui_cases:
        if ui_case is None:
            continue
        for setup_id in _api_setup_ids(ui_case):
            if _api_case_has_write(db, db.get(m.ApiCase, setup_id)):
                return True
    return False


def normalize_targets(db: Session, project_id: int, payload: dict) -> list[dict]:
    targets: list[dict] = []
    seen: set[tuple[str, int]] = set()
    # 先于 target_content 的上下文哈希解析，非法 ID 必须是明确 4xx 而不是 ValueError/500。
    for key in ("environment_id", "auth_id"):
        if payload.get(key) not in (None, ""):
            strict_id(payload.get(key), key, allow_zero=True)
    for field, (kind, model) in _ALLOWED_TARGETS.items():
        raw = payload.get(field) or []
        if not isinstance(raw, list) or not raw:
            continue
        if len(raw) > 100:
            raise CiProtocolError("单次最多 100 个目标", "too_many_targets")
        ids = [strict_id(x, field) for x in raw]
        for target_id in ids:
            if (kind, target_id) in seen:
                continue
            row = db.get(model, target_id)
            if row is None or int(getattr(row, "project_id", 0) or 0) != project_id:
                raise CiProtocolError(f"{kind}#{target_id} 不存在或不属于项目",
                                      "target_not_found", 404)
            seen.add((kind, target_id))
            fingerprint, member_versions = target_content(
                db, kind, target_id, row, request_snapshot=payload)
            targets.append({"target_type": kind, "target_id": target_id,
                            "target_name": getattr(row, "name", "")[:200],
                            "asset_version": int(getattr(row, "version", 1) or 1),
                            "content_fingerprint": fingerprint, "member_versions": member_versions,
                            "row": row})
    if not targets:
        raise CiProtocolError("至少选择一个 API/UI 用例或套件", "empty_targets", 400)
    if len(targets) > 100:
        raise CiProtocolError("单次最多 100 个不同目标", "too_many_targets")

    env_id = strict_id(payload.get("environment_id"), "environment_id", allow_zero=True) \
        if payload.get("environment_id") not in (None, "") else 0
    if env_id:
        env = db.get(m.ApiEnvironment, env_id)
        if env is None or env.project_id != project_id:
            raise CiProtocolError("environment_id 不存在或不属于项目", "environment_not_found", 404)
    auth_id = strict_id(payload.get("auth_id"), "auth_id", allow_zero=True) \
        if payload.get("auth_id") not in (None, "") else 0
    if auth_id:
        auth = db.get(m.ApiAuthCredential, auth_id)
        if auth is None or auth.project_id != project_id:
            raise CiProtocolError("auth_id 不存在或不属于项目", "auth_not_found", 404)
    base_url = str(payload.get("base_url") or "").strip()
    if base_url and not base_url.startswith(("http://", "https://")):
        raise CiProtocolError("base_url 仅支持 http/https", "invalid_base_url")

    # 写操作必须显式确认，避免 CI 误对未授权环境执行清理/创建。
    # 套件中禁用的关联不执行；缺失/跨项目关联不能被静默当成只读。
    if payload.get("confirm_write_scope") is not True:
        if any(_target_has_write(db, target) for target in targets):
            raise CiProtocolError("范围包含写接口（含 UI API setup/清理），必须显式 confirm_write_scope=true",
                                  "write_scope_confirmation_required", 409)
    return targets


def _contains_masked_secret(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_contains_masked_secret(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_masked_secret(v) for v in value)
    return value == "********"


def _safe_snapshot(payload: dict) -> dict:
    allowed = ("environment_id", "base_url", "auth_id", "timeout_seconds", "fail_fast",
               "commit", "base_commit", "target_commit", "branch", "repo", "pr_number",
               "pr_url", "trigger_source", "variables", "browser", "trace", "retry",
               "max_attempts", "retry_backoff_seconds")
    snap = {key: payload[key] for key in allowed if key in payload}
    # 变量可能含 secret:// 引用或普通敏感值；统一递归脱敏后持久化。
    return redact_evidence(snap)


def create_ci_run(db: Session, *, project_id: int, payload: dict, token: m.ServiceToken) -> tuple[m.CiRun, bool]:
    key = str(payload.get("idempotency_key") or "").strip()
    if key and len(key) > 128:
        raise CiProtocolError("idempotency_key 最长 128 字符", "invalid_idempotency_key")
    # 即使幂等键已存在，也先验证本次请求；不能让非法变更借 replayed 绕过 4xx。
    from ci.policy import PolicyError, normalize_policy
    try:
        normalize_policy(payload.get("gate"))
    except PolicyError as exc:
        raise CiProtocolError(str(exc), "invalid_gate_policy", 400)
    if payload.get("variables") is not None and not isinstance(payload.get("variables"), dict):
        raise CiProtocolError("variables 必须是 JSON 对象", "invalid_variables", 400)
    fingerprint = request_hash(payload)
    # 目标存在性/项目归属、环境、base_url、写操作确认和 gate 引用也属于请求
    # 合法性；必须先于幂等 replay/conflict 判断，不能让非法变更得到 409。
    targets = normalize_targets(db, project_id, payload)
    from ci.policy import PolicyError, freeze_cases, resolve_policy
    project = db.get(m.Project, project_id)
    try:
        requested_gate = payload.get("gate")
        policy = resolve_policy(db, project, requested_gate)
        selected_cases, critical_cases, required_cases = freeze_cases(
            db, project_id, targets, policy)
    except PolicyError as exc:
        raise CiProtocolError(str(exc), "invalid_gate_policy", 400)
    if key:
        existing = db.query(m.CiIdempotencyKey).filter_by(project_id=project_id,
                                                          idempotency_key=key).first()
        if existing:
            if existing.request_hash != fingerprint:
                raise CiProtocolError("相同 idempotency_key 的请求内容不同",
                                      "idempotency_conflict", 409)
            run = db.get(m.CiRun, existing.ci_run_id)
            if run is None:
                raise CiProtocolError("幂等记录指向的批次不存在", "idempotency_run_missing", 409)
            return run, False

    policy_snapshot = {**policy, "selected_cases": selected_cases,
                       "critical_cases": critical_cases, "required_cases": required_cases,
                       "request_overrides": sorted((requested_gate or {}).keys())
                       if isinstance(requested_gate, dict) else []}
    from web.storage_crypto import encrypt_str
    now = datetime.now()
    try:
        variables_enc = encrypt_str(json.dumps(payload.get("variables") or {},
                                              ensure_ascii=False, default=str))
    except Exception as exc:  # noqa: BLE001  不能静默降级为掩码/明文
        raise CiProtocolError(f"执行变量加密失败: {type(exc).__name__}",
                               "variable_encryption_failed", 500)
    run = m.CiRun(project_id=project_id, status="queued", worker_owner="",
                  heartbeat_at=datetime.now(),
                  trigger_source=str(payload.get("trigger_source") or "ci")[:32],
                  commit=str(payload.get("commit") or payload.get("target_commit") or "")[:128],
                  base_commit=str(payload.get("base_commit") or "")[:128],
                  target_commit=str(payload.get("target_commit") or payload.get("commit") or "")[:128],
                  branch=str(payload.get("branch") or "")[:256],
                  repo=str(payload.get("repo") or "")[:256],
                  pr_number=(strict_id(payload.get("pr_number"), "pr_number")
                             if payload.get("pr_number") not in (None, "") else None),
                  pr_url=str(payload.get("pr_url") or "")[:512],
                  trigger_snapshot=_safe_snapshot(payload),
                  execution_variables_enc=variables_enc, policy_snapshot=policy_snapshot,
                  requested_by=f"service-token:{token.id}", idempotency_key=key,
                  status_url=f"/api/ci/runs/{{id}}", created_at=now)
    db.add(run)
    try:
        db.flush()
        for target in targets:
            db.add(m.CiRunItem(ci_run_id=run.id, project_id=project_id,
                               target_type=target["target_type"], target_id=target["target_id"],
                               target_name=target["target_name"], asset_version=target["asset_version"],
                               content_fingerprint=target["content_fingerprint"],
                               member_versions=target["member_versions"], status="queued"))
        if key:
            db.add(m.CiIdempotencyKey(project_id=project_id, idempotency_key=key,
                                     request_hash=fingerprint, ci_run_id=run.id, token_id=token.id))
        db.add(m.CiAuditLog(project_id=project_id, token_id=token.id, action="ci.trigger",
                            result="accepted", ci_run_id=run.id,
                            detail={"targets": len(targets), "idempotent_replay": False}))
        db.commit()
    except IntegrityError:
        db.rollback()
        if key:
            existing = db.query(m.CiIdempotencyKey).filter_by(project_id=project_id,
                                                              idempotency_key=key).first()
            if existing and existing.request_hash == fingerprint:
                return db.get(m.CiRun, existing.ci_run_id), False
        raise CiProtocolError("幂等键冲突或并发请求正在处理", "idempotency_conflict", 409)
    db.refresh(run)
    schedule_run(run.id)
    return run, True


def schedule_run(ci_run_id: int) -> None:
    db = SessionLocal()
    try:
        run = db.get(m.CiRun, ci_run_id)
        if run is None:
            return
        worker_key = run.run_uid or f"legacy:{ci_run_id}"
        if not run.run_uid:
            run.run_uid = uuid.uuid4().hex
            worker_key = run.run_uid
            db.commit()
    finally:
        db.close()

    def start() -> None:
        with _WORKERS_LOCK:
            old = _WORKERS.get(worker_key)
            if old and old.is_alive():
                return
            thread = threading.Thread(target=_execute_guard, args=(ci_run_id, worker_key),
                                      name=f"ci-run-{ci_run_id}", daemon=True)
            _WORKERS[worker_key] = thread
        thread.start()
    start()


def _heartbeat_loop(ci_run_id: int, stop: threading.Event, owner: str) -> None:
    """长目标执行期间续租，避免其他实例把仍存活的批次误判为失联。"""
    while not stop.wait(_HEARTBEAT_SECONDS):
        db = SessionLocal()
        try:
            db.query(m.CiRun).filter(
                m.CiRun.id == ci_run_id, m.CiRun.worker_owner == owner,
                m.CiRun.status.notin_(_TERMINAL_RUN_STATUSES),
            ).update({m.CiRun.heartbeat_at: datetime.now()}, synchronize_session=False)
            db.commit()
        except Exception:  # noqa: BLE001  下次续租或终态写库仍会暴露真实故障
            db.rollback()
            log.warning("ci heartbeat failed run=%s", ci_run_id, exc_info=True)
        finally:
            db.close()


def _execute_guard(ci_run_id: int, worker_key: str = "") -> None:
    db = SessionLocal()
    owner = f"{_INSTANCE_ID}:{uuid.uuid4().hex[:8]}"
    stop_heartbeat = threading.Event()
    heartbeat = threading.Thread(target=_heartbeat_loop, args=(ci_run_id, stop_heartbeat, owner),
                                 name=f"ci-heartbeat-{ci_run_id}", daemon=True)
    heartbeat.start()
    try:
        execute_ci_run(db, ci_run_id, owner=owner)
    except (LeaseLost, StaleDataError):
        db.rollback()
        log.warning("ci worker stopped after lease/version fence run=%s", ci_run_id)
    except Exception as exc:  # noqa: BLE001  后台异常必须落 error，不能永久 queued/running
        db.rollback()
        run = db.get(m.CiRun, ci_run_id)
        if run is not None and not _lease_alive(db, run, owner):
            log.warning("ci worker exception after lease loss run=%s", ci_run_id)
            run = None
        if run is not None:
            run.status = "error"
            run.error = sanitize_error(f"CI 批次执行异常：{type(exc).__name__}: {exc}")
            run.finished_at = datetime.now()
            run.gate = {"passed": False, "exit_code": 2, "reason_code": "ci_runner_error",
                        "reasons": [run.error]}
            for item in db.query(m.CiRunItem).filter_by(ci_run_id=ci_run_id).all():
                if item.status in ("queued", "running"):
                    item.status = "error"
                    item.error = "批次执行器异常，未完成"
                    item.finished_at = datetime.now()
            db.commit()
        traceback.print_exc()
    finally:
        stop_heartbeat.set()
        db.close()
        with _WORKERS_LOCK:
            _WORKERS.pop(worker_key or f"legacy:{ci_run_id}", None)


def _local_owner_alive(owner: str) -> bool | None:
    """返回本机 owner 进程是否存活；其他主机或无法解析时返回 None。"""
    parts = (owner or "").split(":")
    if len(parts) < 2 or parts[0] != socket.gethostname():
        return None
    try:
        pid = int(parts[1])
    except (TypeError, ValueError):
        return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


def _interrupt_asset_subtree(db: Session, run_ids: set[int], stamp: datetime, reason: str) -> None:
    """把 CI item 关联的未完成 AssetRun 及其套件子 run 一并收口。"""
    pending = set(run_ids)
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if not current or current in seen:
            continue
        seen.add(current)
        asset = db.get(m.AssetRun, current)
        if asset is None:
            continue
        children = db.query(m.AssetRun).filter_by(parent_run_id=current).all()
        pending.update(child.id for child in children)
        if asset.status not in ("pending", "queued", "running"):
            continue
        previous = dict(asset.gate or {})
        asset.status = "error"
        asset.finished_at = stamp
        asset.summary = (asset.summary + "\n" if asset.summary else "") + reason
        asset.error = max(1, int(asset.error or 0))
        asset.total = max(int(asset.total or 0), int(asset.passed or 0) + int(asset.failed or 0) +
                          int(asset.error or 0) + int(asset.timeout or 0) +
                          int(asset.blocked or 0) + int(asset.skipped or 0), 1)
        asset.gate = {**previous, "passed": False, "exit_code": 2,
                      "reason_code": "ci_worker_interrupted",
                      "recovery": {"automatic_replay": False, "at": stamp.isoformat()}}


def recover_interrupted_runs(db: Session, *, now: datetime | None = None,
                             stale_after_seconds: int = _STALE_AFTER_SECONDS,
                             startup: bool = False) -> list[int]:
    """收口没有活跃 worker/近期心跳的 queued/running 批次，绝不自动重放写操作。

    startup=True 时，本进程 _WORKERS 中仍存活的批次跳过；其他 owner 若心跳新鲜
    也跳过，支持 PostgreSQL 多实例。无 owner 的历史记录仅在启动时立即回收，
    周期扫描则等待一个 stale 窗口，兼容旧版本进程。
    """
    now = now or datetime.now()
    recovered: list[int] = []
    runs = db.query(m.CiRun).filter(m.CiRun.status.in_(["queued", "running"])).all()
    for run in runs:
        with _WORKERS_LOCK:
            thread = _WORKERS.get(run.run_uid or f"legacy:{run.id}")
        if thread is not None and thread.is_alive():
            continue
        local_alive = (_local_owner_alive(run.worker_owner)
                       if startup and run.worker_owner else None)
        confirmed_dead = local_alive is False
        fresh = (run.heartbeat_at is not None and
                 now - run.heartbeat_at < timedelta(seconds=stale_after_seconds))
        if fresh and not confirmed_dead:
            # 新触发的 queued 批次可能尚未注册线程；任何新鲜心跳都不能被另一
            # 实例或启动扫描误收口。只有超过 stale 窗口才允许 failover。
            continue
        if startup and run.worker_owner and not confirmed_dead:
            # 其他主机/仍存活/无法确认的 owner 即使心跳暂时不新鲜，也不在启动
            # 瞬间抢占；交给后续周期扫描的 stale 判定。
            continue
        if not run.worker_owner or (startup and run.worker_owner):
            # 无 owner 的 queued 可能是其他进程刚创建、尚未调度，必须等待完整
            # stale 窗口；只有已确认死亡的本机 PID 才可跳过该窗口立即收口。
            if not confirmed_dead:
                reference = run.heartbeat_at or run.started_at or run.created_at
                if reference and now - reference < timedelta(seconds=stale_after_seconds):
                    continue
        stamp = now
        reason = "ci_worker_interrupted: 执行进程重启或失联，结果未知；请用新的幂等键重新触发"
        old_owner = run.worker_owner or ""
        old_status = run.status
        recovery_owner = f"recover:{_INSTANCE_ID}:{uuid.uuid4().hex[:8]}"
        # CAS 是恢复者之间的唯一认领裁决：并发扫描只能有一个 rowcount=1。
        stale_heartbeat = run.heartbeat_at
        claim = db.execute(update(m.CiRun).where(
            m.CiRun.id == run.id, m.CiRun.status == old_status,
            or_(m.CiRun.worker_owner == old_owner,
                (m.CiRun.worker_owner.is_(None)) if not old_owner else False),
            # 防止读取 stale 快照后，worker 恰好提交了新子结果/心跳；
            # 心跳变化则本次恢复 CAS 失败，重新评估其活性。
            m.CiRun.heartbeat_at == stale_heartbeat,
        ).values(worker_owner=recovery_owner, heartbeat_at=stamp))
        if claim.rowcount != 1:
            db.rollback()
            continue
        db.commit()
        run = db.get(m.CiRun, run.id)
        run.status = "error"
        run.error = reason
        run.finished_at = stamp
        run.worker_owner = ""
        run.heartbeat_at = stamp
        items = db.query(m.CiRunItem).filter_by(ci_run_id=run.id).all()
        existing_gate = dict(run.gate or {})
        counts = {key: 0 for key in
                   ("passed", "failed", "error", "timeout", "blocked", "skipped", "total")}
        newly_interrupted = 0
        interrupted_asset_ids: set[int] = set()
        interrupted_task_refs: dict[int, tuple[int, str]] = {}
        interrupted_item_ids: set[int] = set()
        failed_targets = list(existing_gate.get("failed_targets") or [])
        failed_refs = {(x.get("target_type"), x.get("target_id")) for x in failed_targets
                       if isinstance(x, dict)}
        for item in items:
            if item.status in ("queued", "running"):
                interrupted_item_ids.add(item.id)
                if item.run_id:
                    interrupted_asset_ids.add(int(item.run_id))
                item.status = "error"
                item.error = reason
                item.finished_at = stamp
                item.started_at = item.started_at or stamp
                item.result = {**(item.result or {}), "execution_status": "error",
                               "reason_code": "ci_worker_interrupted",
                               "error": reason, "total": 1, "passed": 0, "failed": 0,
                               "error_count": 1, "timeout": 0, "blocked": 0, "skipped": 0}
                newly_interrupted += 1
                if (item.target_type, item.target_id) not in failed_refs:
                    failed_targets.append({"target_type": item.target_type, "target_id": item.target_id,
                                           "name": item.target_name, "run_id": item.run_id,
                                           "status": "error", "error": reason,
                                           "reason_code": "ci_worker_interrupted"})
            result = item.result if isinstance(item.result, dict) else {}
            has_counts = any(key in result for key in
                             ("total", "passed", "failed", "error_count", "timeout", "blocked"))
            if has_counts:
                for key in counts:
                    source_key = "error_count" if key == "error" else key
                    try:
                        counts[key] += max(0, int(result.get(source_key) or 0))
                    except (TypeError, ValueError):
                        pass
            elif item.status in ("failed", "error", "timeout", "blocked"):
                # 单目标异常可能尚未写入 result；error/failed/timeout 至少计一个
                # 未通过执行，blocked（如 fail-fast）沿用原汇总只计 blocked。
                key = item.status if item.status in counts else "error"
                counts[key] += 1
                if key != "blocked":
                    counts["total"] += 1
            if item.status in ("failed", "error", "timeout", "blocked", "cancelled") and not has_counts:
                if (item.target_type, item.target_id) not in failed_refs:
                    failed_targets.append({"target_type": item.target_type, "target_id": item.target_id,
                                           "name": item.target_name, "run_id": item.run_id,
                                           "status": item.status, "error": item.error})
        # item.run_id 是执行返回后才回填；执行前已把 ci_run_id/ci_item_id 写入
        # AssetRun.context，因此必须再按上下文找出运行中创建的首跑/子 run。
        context_runs = db.query(m.AssetRun).filter(
            m.AssetRun.project_id == run.project_id,
            m.AssetRun.status.in_(["pending", "queued", "running"])).all()
        for asset in context_runs:
            ctx = asset.context if isinstance(asset.context, dict) else {}
            if str(ctx.get("ci_run_id") or "") != str(run.id):
                continue
            item_ref = ctx.get("ci_item_id")
            if item_ref:
                # 只收口本次中断 item；没有 item 关联的历史行属于整个批次，全部收口。
                try:
                    if int(item_ref) not in interrupted_item_ids:
                        continue
                except (TypeError, ValueError):
                    continue
            interrupted_asset_ids.add(asset.id)
            if ctx.get("task_id") and ctx.get("task_worker_owner"):
                try:
                    interrupted_task_refs[int(ctx["task_id"])] = (
                        int(ctx.get("task_generation") or 0),
                        str(ctx["task_worker_owner"]))
                except (TypeError, ValueError):
                    continue
        _interrupt_asset_subtree(db, interrupted_asset_ids, stamp, reason)
        for task_id, (generation, task_owner) in interrupted_task_refs.items():
            # 只能收口创建该 AssetRun 的同一 Task 代次/owner；ID 复用、重试或
            # 已被新 worker 接管的 Task 不得被迟到的 CI 恢复误杀。
            db.execute(update(m.Task).where(
                m.Task.id == task_id,
                m.Task.project_id == run.project_id,
                m.Task.run_generation == generation,
                m.Task.worker_owner == task_owner,
                m.Task.status == "running",
            ).values(status="failed", finished_at=stamp, error=reason))
        attempts = db.query(m.CiRunAttempt).filter_by(ci_run_id=run.id, status="running").all()
        for attempt in attempts:
            attempt.status = "error"
            attempt.category = "ci_worker_interrupted"
            attempt.reason = reason
            attempt.finished_at = stamp
        counts["passed_rate"] = round(100.0 * counts["passed"] / counts["total"], 2) if counts["total"] else 0.0
        run.gate = {**existing_gate, "passed": False, "exit_code": 2,
                    "reason_code": "ci_worker_interrupted", "reasons": [reason],
                    "counts": counts, "failed_targets": failed_targets,
                    "recovery": {"interrupted_items": newly_interrupted, "at": stamp.isoformat(),
                                 "automatic_replay": False}}
        db.add(m.CiAuditLog(project_id=run.project_id, token_id=None, action="ci.recover",
                            result="error", ci_run_id=run.id,
                            detail={"reason_code": "ci_worker_interrupted",
                                    "interrupted_items": newly_interrupted}))
        db.commit()
        recovered.append(run.id)
        notify_ci_run(db, run)
    return recovered


def start_recovery_monitor() -> None:
    """启动回收 + 周期失联扫描；线程为 daemon，不阻塞应用启动。"""
    def loop() -> None:
        while True:
            db = SessionLocal()
            try:
                recover_interrupted_runs(db)
            except Exception:  # noqa: BLE001  单次扫描失败不能终止后续回收
                db.rollback()
                log.warning("ci recovery scan failed", exc_info=True)
            finally:
                db.close()
            threading.Event().wait(30)

    threading.Thread(target=loop, name="ci-recovery-monitor", daemon=True).start()


def _lease_alive(db: Session, run: m.CiRun, owner: str) -> bool:
    if not owner:
        return True  # 直接调用 execute_ci_run 的历史测试不走 worker fencing。
    # 只读判断，不 commit：调用方在异常/失租时仍可 rollback 本事务的部分 item 写回。
    return db.query(m.CiRun.id).populate_existing().filter(
        m.CiRun.id == run.id, m.CiRun.worker_owner == owner,
        m.CiRun.status.in_(_ACTIVE_RUN_STATUSES)).first() is not None


def _user_for(token_id: int) -> dict:
    # 后台不持有用户 token；以服务身份进入既有服务层，项目归属在创建时已校验。
    return {"username": f"ci-token-{token_id}", "role": "admin", "_access": "w",
            "service_token_id": token_id, "service_execution": True}


def _execute_item(db: Session, run: m.CiRun, item: m.CiRunItem, token: m.ServiceToken,
                  owner: str = "") -> dict:
    owner = owner or getattr(run, "worker_owner", "")
    from fastapi import HTTPException
    from web.routers import api_core, ui_orch

    payload = dict(run.trigger_snapshot or {})
    if run.execution_variables_enc:
        from web.storage_crypto import decrypt_str
        try:
            payload["variables"] = json.loads(decrypt_str(run.execution_variables_enc))
        except Exception as exc:  # noqa: BLE001
            raise CiProtocolError(f"无法解密执行变量: {type(exc).__name__}",
                                  "execution_variables_decrypt_failed", 409)
    elif _contains_masked_secret(payload.get("variables")):
        raise CiProtocolError("历史运行仅保存了掩码变量，不能用于真实执行；请重新触发",
                              "legacy_execution_variables_unavailable", 409)
    body = {
        "environment_id": payload.get("environment_id") or 0,
        "base_url": payload.get("base_url") or "",
        "auth_id": payload.get("auth_id") or 0,
        "variables": payload.get("variables") or {},
        "timeout_seconds": payload.get("timeout_seconds") or 900,
        "browser": payload.get("browser") or "",
        "trace": payload.get("trace") or "",
        "trigger_type": "ci", "ci_run_id": run.id,
        "ci_item_id": item.id, "ci_attempt": item.attempts or 1,
        "ci_worker_owner": owner,
        "confirm_write_scope": True,
        "min_pass_rate": (run.policy_snapshot or {}).get("min_pass_rate", 100),
        "max_failed": (run.policy_snapshot or {}).get("max_failed", 0),
        "allow_skipped": (run.policy_snapshot or {}).get("allow_skipped", False),
        "critical_case_ids": (run.policy_snapshot or {}).get("critical_case_ids", []),
        "critical_tags": (run.policy_snapshot or {}).get("critical_tags", []),
        "required_case_ids": (run.policy_snapshot or {}).get("required_case_ids", []),
        "critical_names": (run.policy_snapshot or {}).get("critical_names", []),
        "gate_policy": run.policy_snapshot or {},
        # 批次阈值/失败预算只在所有目标汇总后判定；单目标不能用全局通过率提前否决。
        "defer_quality_gate": True,
    }
    # 只把属于当前目标的冻结集合交给执行器；未选中的显式 ID 留给批次判缺失。
    for key, out_key in (("critical_cases", "expected_cases"),
                         ("required_cases", "required_cases")):
        scoped = []
        for case in (run.policy_snapshot or {}).get(key) or []:
            refs = case.get("target_refs") or []
            if any(ref.get("target_type") == item.target_type and
                   int(ref.get("target_id") or 0) == item.target_id for ref in refs):
                scoped.append(case)
        body[out_key] = scoped
    user = _user_for(token.id)
    current_row = db.get(m.ApiSuite if item.target_type == "api_suite" else
                         m.UiSuite if item.target_type == "ui_suite" else
                         m.ApiCase if item.target_type == "api_case" else m.UiCase, item.target_id)
    if current_row is None or int(getattr(current_row, "project_id", 0) or 0) != int(item.project_id):
        # 删除后 SQLite 可能复用自增 ID；同内容/同指纹也不能执行其他项目的替代品。
        item.status = "blocked"
        item.finished_at = datetime.now()
        item.error = "target_project_changed_or_deleted"
        item.result = {"status": "blocked", "execution_status": "blocked", "exit_code": 4,
                       "reason_code": "target_project_changed",
                       "error": "排队目标已删除或 ID 被其他项目复用；请用新 CI 运行重新触发",
                       "total": 0, "passed": 0, "failed": 0, "error": 0,
                       "timeout": 0, "skipped": 0, "blocked": 1, "case_results": []}
        db.commit()
        return item.result
    if item.content_fingerprint and current_row is not None:
        current_fp, _ = target_content(
            db, item.target_type, item.target_id, current_row, request_snapshot=payload)
        if current_fp != item.content_fingerprint:
            item.status = "blocked"
            item.finished_at = datetime.now()
            item.error = "target_content_changed_since_trigger"
            item.result = {"execution_status": "blocked", "exit_code": 4,
                           "reason_code": "target_content_changed",
                           "error": "用例/套件或成员在排队期间发生变化；请用新 CI 运行重新触发",
                           "total": 0, "passed": 0, "failed": 0, "error": 0,
                           "timeout": 0, "skipped": 0, "blocked": 1, "case_results": []}
            db.commit()
            return item.result
    item.attempts = (item.attempts or 0) + 1
    item.started_at = datetime.now()
    item.status = "running"
    db.commit()
    try:
        if item.target_type == "api_suite":
            response = api_core.run_api_suite(item.target_id, body, db=db, user=user)
        elif item.target_type == "api_case":
            response = api_core.run_api_case(item.target_id, body, db=db, user=user)
        elif item.target_type == "ui_case":
            import asyncio
            response = asyncio.run(ui_orch.run_ui_case(item.target_id, body=body, db=db, user=user))
        elif item.target_type == "ui_suite":
            import asyncio
            response = asyncio.run(ui_orch.run_ui_suite(item.target_id, body=body, db=db, user=user))
        else:
            raise CiProtocolError(f"不支持的目标 {item.target_type}", "invalid_target")
        if hasattr(response, "__await__"):
            import asyncio
            response = asyncio.run(response)
        return response
    except HTTPException as exc:
        detail = exc.detail
        if isinstance(detail, dict) and detail.get("run_id"):
            return detail
        raise CiProtocolError(_safe_error(detail), "target_execution_error", exc.status_code)


def _safe_error(detail: Any) -> str:
    if isinstance(detail, dict):
        return sanitize_error(detail.get("message") or detail.get("reason") or detail.get("code") or str(detail))
    return sanitize_error(detail)


def _response_counts(response: dict) -> dict:
    counts = empty_counts()
    for key in counts:
        value = response.get(key)
        if key == "error":
            value = response.get("error_count", value)
        try:
            counts[key] = int(value or 0)
        except (TypeError, ValueError):
            counts[key] = 1 if key == "error" else 0
    counts["total"] = int(response.get("total") or sum(counts[k] for k in ("passed", "failed", "error", "timeout")))
    counts["passed_rate"] = float(response.get("passed_rate") or
                                  (100.0 * counts["passed"] / counts["total"] if counts["total"] else 0.0))
    return counts


def _retry_config(run: m.CiRun, item: m.CiRunItem) -> dict:
    payload = run.trigger_snapshot or {}
    raw = payload.get("retry") if isinstance(payload.get("retry"), dict) else {}
    try:
        attempts = int(payload.get("max_attempts", raw.get("max_attempts", 1)) or 1)
    except (TypeError, ValueError):
        attempts = 1
    return {"max_attempts": min(10, max(1, attempts)),
            "backoff": max(0.0, min(60.0, float(payload.get(
                "retry_backoff_seconds", raw.get("backoff_seconds", 0)) or 0))),
            "ui_infrastructure": raw.get("ui_infrastructure", True) is not False,
            "api": raw.get("api", False) is True}


def _classify_attempt(response: dict, status: str) -> tuple[str, bool]:
    """断言失败永不按基础设施重试；仅显式允许的执行器/浏览器错误可重试。"""
    degraded = bool(response.get("degraded") or response.get("simulated"))
    reason = str(response.get("reason_code") or "")
    gate_reason = str((response.get("gate") or {}).get("reason_code") or "")
    text = " ".join(str(response.get(k) or "") for k in ("error", "message"))
    infrastructure = (status in ("error", "timeout") and
                      (degraded or "UI 执行服务" in text or "ui_service" in text or
                       "browser" in text.lower() or "playwright" in text.lower() or
                       "不可达" in text or "启动" in text or
                       reason in ("executor_error", "ui_service_unavailable") or
                       gate_reason in ("execution_error", "timeout")))
    if status in ("blocked", "failed", "cancelled", "passed"):
        infrastructure = False
    return ("ui_infrastructure" if infrastructure else
            "assertion" if status == "failed" else status), infrastructure


def _execute_with_retries(db: Session, run: m.CiRun, item: m.CiRunItem,
                          token: m.ServiceToken, owner: str = "") -> tuple[dict, list[m.CiRunAttempt]]:
    import time
    config = _retry_config(run, item)
    history: list[m.CiRunAttempt] = []
    last_response: dict = {}
    for attempt_no in range(1, config["max_attempts"] + 1):
        if not _lease_alive(db, run, owner):
            raise LeaseLost(f"CI run {run.id} lost lease before attempt {attempt_no}")
        attempt = m.CiRunAttempt(ci_run_id=run.id, ci_run_item_id=item.id,
                                 attempt=attempt_no, status="running",
                                 started_at=datetime.now())
        db.add(attempt); db.commit()
        try:
            response = _execute_item(db, run, item, token)
        except Exception as exc:
            if isinstance(exc, (LeaseLost, StaleDataError)) or not _lease_alive(db, run, owner):
                db.rollback()
                raise LeaseLost(f"CI run {run.id} lost lease") from exc
            # 保留异常尝试后再交给批次统一落 error；不吞掉编程/协议错误。
            attempt = db.get(m.CiRunAttempt, attempt.id)
            attempt.status = "error"; attempt.category = "exception"
            attempt.reason = sanitize_error(f"{type(exc).__name__}: {exc}")[:2000]
            attempt.finished_at = datetime.now()
            db.commit()
            raise
        if not _lease_alive(db, run, owner):
            db.rollback()
            raise LeaseLost(f"CI run {run.id} lost lease after target execution")
        attempt = db.get(m.CiRunAttempt, attempt.id)
        status = normalize_status(response.get("execution_status") or response.get("status"), "error")
        if response.get("gate", {}).get("passed") is False and status == "passed":
            status = "failed"
        category, retryable = _classify_attempt(response, status)
        attempt.run_id = response.get("run_id") or response.get("id")
        attempt.status = status; attempt.category = category
        attempt.retryable = bool(retryable and attempt_no < config["max_attempts"] and
                                 (item.target_type.startswith("ui_") and config["ui_infrastructure"] or
                                  item.target_type.startswith("api_") and config["api"]))
        attempt.reason = sanitize_error(str(response.get("message") or response.get("error") or ""))[:2000]
        attempt.result = redact_evidence({k: response.get(k) for k in
                                          ("status", "execution_status", "degraded", "simulated",
                                           "error_count", "passed", "failed", "error", "timeout",
                                           "blocked", "skipped", "total", "gate")})
        attempt.finished_at = datetime.now()
        db.commit()
        history.append(attempt)
        last_response = response
        if not attempt.retryable:
            break
        if config["backoff"]:
            time.sleep(config["backoff"])
    return last_response, history


def notify_ci_run(db: Session, run: m.CiRun) -> None:
    """按项目通知规则发送一次 CI 终态；run_id 使用负数 CI 命名空间。"""
    try:
        event = "success" if run.status == "passed" else "failure"
        marker = -1000000 - int(run.id)
        if db.query(m.NotifyRecord).filter(
                m.NotifyRecord.run_id == marker,
                m.NotifyRecord.task_event == f"ci_{event}",
                or_((m.NotifyRecord.run_type == "ci") &
                    (m.NotifyRecord.project_id == run.project_id),
                    m.NotifyRecord.run_type == "")).first():
            return
        rules = db.query(m.NotifyRule).filter(
            m.NotifyRule.enabled.is_(True),
            or_(m.NotifyRule.project_id == 0, m.NotifyRule.project_id == run.project_id)).all()
        gate = run.gate or {}
        text = (f"CI 批次 {run.status} (#{run.id})\n项目：{run.project_id}\n"
                f"commit：{run.target_commit or run.commit or '—'}\n"
                f"门禁：{gate.get('decision') or gate.get('reason_code') or run.status}；"
                f"退出码：{gate.get('exit_code')}\n"
                f"目标：{db.query(m.CiRunItem).filter_by(ci_run_id=run.id).count()}；"
                f"{json.dumps(gate.get('counts') or {}, ensure_ascii=False)}\n"
                f"重试：{json.dumps(gate.get('attempt_summary') or {}, ensure_ascii=False)}\n"
                f"报告：/api/ci/runs/{run.id}/report")
        from web.routers import notify as notify_router
        for rule in rules:
            if rule.project_id and rule.project_id != run.project_id:
                continue
            if event == "success" and not rule.on_success:
                continue
            if event == "failure" and not rule.on_failure:
                continue
            for cid in rule.channel_ids or []:
                ch = db.get(m.NotifyChannel, int(cid))
                if ch is None or not ch.enabled:
                    continue
                if ch.project_id and ch.project_id != run.project_id:
                    continue
                delivered, detail = notify_router.deliver(ch, text)
                db.add(m.NotifyRecord(rule_id=rule.id, channel_id=ch.id,
                                      project_id=run.project_id, run_type="ci", run_id=marker,
                                      task_event=f"ci_{event}", delivered=bool(delivered),
                                      detail=sanitize_error(str(detail))[:800]))
        db.commit()
    except Exception as exc:  # 通知失败不能改变 CI 测试结论。
        db.rollback()
        log.warning("ci notify failed run=%s: %s", run.id, exc)


def execute_ci_run(db: Session, ci_run_id: int, owner: str = "") -> None:
    run = db.get(m.CiRun, ci_run_id)
    if run is None:
        return
    token = db.get(m.ServiceToken, int(run.requested_by.split(":")[-1])) if run.requested_by.startswith("service-token:") else None
    if token is None:
        raise RuntimeError("CI token record missing")
    if owner:
        claimed = db.execute(update(m.CiRun).where(
            m.CiRun.id == ci_run_id, m.CiRun.status.in_(_ACTIVE_RUN_STATUSES),
            or_(m.CiRun.worker_owner == "", m.CiRun.worker_owner.is_(None),
                m.CiRun.worker_owner == owner),
        ).values(status="running", started_at=run.started_at or datetime.now(),
                 worker_owner=owner, heartbeat_at=datetime.now()))
        if claimed.rowcount != 1:
            db.rollback()
            return
        db.commit()
        run = db.get(m.CiRun, ci_run_id)
    else:
        run.status = "running"
        run.started_at = run.started_at or datetime.now()
        run.heartbeat_at = datetime.now()
        db.commit()
    items = db.query(m.CiRunItem).filter_by(ci_run_id=run.id).order_by(m.CiRunItem.id).all()
    aggregate = empty_counts()
    aggregate["total"] = 0
    failed_targets = []
    observed_cases: list[dict] = []
    for item in items:
        if not _lease_alive(db, run, owner):
            raise LeaseLost(f"CI run {run.id} lost lease before item {item.id}")
        execution_failed = False
        attempt_history: list[m.CiRunAttempt] = []
        try:
            response, attempt_history = _execute_with_retries(db, run, item, token, owner=owner)
            if not _lease_alive(db, run, owner):
                raise LeaseLost(f"CI run {run.id} recovered while target {item.id} was executing")
            counts = _response_counts(response)
            ui_suite_index = 0
            for case in list(response.get("cases") or []) + list(response.get("not_run") or []):
                if isinstance(case, dict) and case.get("case_id") is not None:
                    observed = {**case,
                                "ref_type": "ui_case" if item.target_type.startswith("ui_") else "api_case",
                                "target_ref": {"target_type": item.target_type,
                                               "target_id": item.target_id}}
                    if item.target_type == "ui_suite" and observed.get("status") != "skipped":
                        # 与 freeze_cases 的全局关联身份一致，避免跨套件槽位碰撞。
                        observed.setdefault(
                            "suite_item_id",
                            f"ui_suite:{item.target_id}:item:{ui_suite_index}")
                        ui_suite_index += 1
                    observed_cases.append(observed)
            if item.target_type.endswith("_case") and not response.get("cases"):
                observed_cases.append({"case_id": item.target_id, "name": item.target_name,
                                       "status": response.get("execution_status") or response.get("status") or "error",
                                       "ref_type": item.target_type,
                                       "error": response.get("error") or "",
                                       "target_ref": {"target_type": item.target_type,
                                                      "target_id": item.target_id}})
            for key in empty_counts():
                aggregate[key] += counts[key]
            aggregate["total"] += counts["total"]
            status = normalize_status(response.get("execution_status") or response.get("status"), "error")
            if response.get("gate", {}).get("passed") is False and status == "passed":
                status = "failed"
            item.status = status
            item.run_id = response.get("run_id") or response.get("id")
            response_cases = response.get("cases") or (
                [{"case_id": item.target_id, "name": item.target_name,
                  "status": response.get("execution_status") or response.get("status") or "error",
                  "error": response.get("error") or ""}]
                if item.target_type.endswith("_case") else [])
            item.result = redact_evidence({k: response.get(k) for k in
                                           ("status", "execution_status", "gate", "passed", "failed",
                                            "error_count", "degraded", "simulated", "browser",
                                            "error", "timeout", "blocked", "skipped", "total",
                                            "passed_rate", "reason_code", "message")}
                                          | {"cases": response_cases,
                                             "not_run": response.get("not_run") or [],
                                             "attempts": [{"attempt": x.attempt, "run_id": x.run_id,
                                                           "status": x.status, "category": x.category,
                                                           "retryable": x.retryable}
                                                          for x in attempt_history],
                                             "first_attempt": ({"run_id": attempt_history[0].run_id,
                                                                "status": attempt_history[0].status,
                                                                "category": attempt_history[0].category}
                                                               if attempt_history else {})})
            item.error = sanitize_error(response.get("message") or response.get("error") or "")
            if (not item.error or item.error.isdigit()) and status != "passed":
                # 执行器顶层 error 可能只是计数（如 failed=1）；响应通常不含
                # steps，需从已落库 AssetRun 的安全 steps 提取真实失败原因。
                steps = response.get("steps") or []
                if not steps and item.run_id:
                    asset = db.get(m.AssetRun, item.run_id)
                    if asset is not None and isinstance(asset.steps, list):
                        steps = asset.steps
                for step in steps:
                    if isinstance(step, dict) and step.get("status") in (
                            "failed", "error", "timeout", "blocked") and step.get("error"):
                        item.error = sanitize_error(str(step["error"]))[:2000]
                        break
            item.finished_at = datetime.now()
            response_gate = response.get("gate") or {}
            # 普通断言 failed 是否允许由批次 evaluate_gate 按 CI 冻结预算/关键集合
            # 统一裁决；不能把 deferred 的 AssetRun 目标级 gate 当成最终结论。
            # error/timeout/blocked/cancelled 永远不可放行。
            target_gate_failed = (response_gate.get("passed") is False and
                                  status not in ("failed", "passed"))
            if status in ("failed", "error", "timeout", "blocked", "cancelled") or target_gate_failed:
                execution_failed = True
            if status in ("error", "timeout", "blocked", "cancelled") or target_gate_failed:
                failed_targets.append({"target_type": item.target_type, "target_id": item.target_id,
                                        "name": item.target_name, "run_id": item.run_id,
                                        "status": status, "error": item.error,
                                        "reason_code": response_gate.get("reason_code") or status})
        except Exception as exc:  # noqa: BLE001  单目标异常不能抹掉其他目标，但批次必须失败
            if isinstance(exc, (LeaseLost, StaleDataError)) or not _lease_alive(db, run, owner):
                db.rollback()
                log.warning("ci worker stopped after lease/version fence run=%s", run.id)
                return
            execution_failed = True
            db.rollback()
            item = db.get(m.CiRunItem, item.id)
            item.status = "error"
            item.error = sanitize_error(f"{type(exc).__name__}: {exc}")
            item.finished_at = datetime.now()
            item.result = {}
            aggregate["error"] += 1
            aggregate["total"] += 1
            failed_targets.append({"target_type": item.target_type, "target_id": item.target_id,
                                   "name": item.target_name, "status": "error", "error": item.error})
        try:
            db.commit()
        except StaleDataError:
            db.rollback()
            log.warning("ci item commit rejected by version fence run=%s item=%s", run.id, item.id)
            return
        if run.trigger_snapshot.get("fail_fast") and execution_failed:
            for pending in db.query(m.CiRunItem).filter_by(ci_run_id=run.id, status="queued").all():
                pending.status = "blocked"
                pending.error = "fail_fast：前序目标失败，未执行"
                pending.finished_at = datetime.now()
                aggregate["blocked"] += 1
            db.commit()
            break

    aggregate["passed_rate"] = round(100.0 * aggregate["passed"] / aggregate["total"], 2) if aggregate["total"] else 0.0
    summary = {"status": "failed" if failed_targets else "passed", **aggregate,
               "case_results": observed_cases}
    policy = run.policy_snapshot or {}
    gate = evaluate_gate(summary, min_pass_rate=float(policy.get("min_pass_rate", 100)),
                         max_failed=int(policy.get("max_failed", 0)),
                         allow_skipped=bool(policy.get("allow_skipped", False)),
                         critical_names=policy.get("critical_names") or [],
                         expected_cases=policy.get("critical_cases") or [],
                         required_cases=policy.get("required_cases") or [],
                         policy_version=policy.get("version", "ci-gate-v2"),
                         policy_fingerprint=policy.get("fingerprint", ""),
                         policy_revision=int(policy.get("revision") or 0),
                         threshold_source=policy.get("source", "request"))
    gate["counts"] = {key: aggregate[key] for key in
                      ("passed", "failed", "error", "timeout", "skipped", "blocked",
                       "total", "passed_rate")}
    if failed_targets:
        gate["passed"] = False
        # 汇总 gate 已给出 1/2/3/4 时保留其原因；仅当汇总意外为 0 时补目标失败。
        if gate.get("exit_code") == 0:
            gate["exit_code"] = 1
            gate["reason_code"] = "target_failed"
            gate["reasons"] = list(gate.get("reasons") or []) + ["存在未通过目标"]
    # 与 web.execution.evaluate_gate 保持同一严重度：timeout > error > blocked > failed。
    # 目标级异常在计数为 0 时仍必须从空结果 4 调整为明确的目标失败 1。
    gate["passed"] = bool(gate.get("passed")) and not failed_targets and not aggregate["blocked"]
    all_attempts = db.query(m.CiRunAttempt).filter_by(ci_run_id=run.id).order_by(
        m.CiRunAttempt.ci_run_item_id, m.CiRunAttempt.attempt).all()
    gate["attempt_summary"] = {
        "total": len(all_attempts),
        "retried_targets": sum(1 for x in all_attempts if x.attempt == 2),
        "first_attempt_failed": sum(1 for x in all_attempts if x.attempt == 1 and
                                    x.status not in ("passed", "success")),
        "first_attempt_passed": sum(1 for x in all_attempts if x.attempt == 1 and
                                    x.status in ("passed", "success")),
        "recovered_by_retry": sum(1 for x in all_attempts if x.attempt > 1 and
                                  x.status in ("passed", "success")),
        "note": "counts/gate 使用最终尝试；首轮状态单独保留，不得写成首次即通过",
    }
    gate["failed_targets"] = failed_targets
    gate["policy_version"] = policy.get("version", "ci-gate-v2")
    gate["policy_fingerprint"] = policy.get("fingerprint", "")
    gate["policy_revision"] = int(policy.get("revision") or 0)
    final_status = ("timeout" if aggregate["timeout"] else
                    "error" if aggregate["error"] else
                    "blocked" if aggregate["blocked"] or not aggregate["total"] else
                    "passed" if gate.get("passed") and not failed_targets else
                    "failed" if aggregate["failed"] or failed_targets else "blocked")
    if not gate.get("passed") and final_status == "passed":
        final_status = "failed"
    finished_at = datetime.now()
    if owner:
        # 条件 UPDATE 与 item 变更在同一事务提交；若恢复者已抢先终结批次，
        # rowcount=0，rollback 同时撤销本 worker 对 item/attempt 的未提交写回。
        claimed = db.execute(update(m.CiRun).where(
            m.CiRun.id == run.id, m.CiRun.worker_owner == owner,
            m.CiRun.status.in_(_ACTIVE_RUN_STATUSES),
        ).values(status=final_status, gate=gate, finished_at=finished_at,
                 worker_owner="", heartbeat_at=finished_at))
        if claimed.rowcount != 1:
            db.rollback()
            log.warning("ci final fence rejected stale worker run=%s", run.id)
            return
        db.commit()
        run = db.get(m.CiRun, run.id)
    else:
        run.gate = gate
        run.status = final_status
        run.finished_at = finished_at
        db.commit()
    db.add(m.CiAuditLog(project_id=run.project_id, token_id=token.id, action="ci.finish",
                        result=run.status, ci_run_id=run.id,
                        detail={"exit_code": gate.get("exit_code"), "reason_code": gate.get("reason_code")}))
    db.commit()
    notify_ci_run(db, run)


def ci_run_dict(run: m.CiRun, items: list[m.CiRunItem] | None = None) -> dict:
    counts = empty_counts()
    gate = run.gate or {}
    gate_counts = gate.get("counts") if isinstance(gate.get("counts"), dict) else gate
    for key in counts:
        counts[key] = int(gate_counts.get(key) or 0)
    counts["total"] = int(gate_counts.get("total") or 0)
    counts["passed_rate"] = float(gate_counts.get("passed_rate") or 0.0)
    return {
        "ci_run_id": run.id, "id": run.id, "project_id": run.project_id,
        "status": run.status, "gate": gate, "exit_code": gate.get("exit_code"),
        "reason_code": gate.get("reason_code"), "commit": run.commit,
        "base_commit": run.base_commit, "target_commit": run.target_commit,
        "branch": run.branch, "repo": run.repo, "pr_number": run.pr_number,
        "pr_url": run.pr_url, "trigger_source": run.trigger_source,
        "policy_snapshot": run.policy_snapshot or {},
        "status_url": f"/api/ci/runs/{run.id}",
        "junit_url": f"/api/ci/runs/{run.id}/junit",
        "report_url": f"/api/ci/runs/{run.id}/report",
        "error": run.error or "", "created_at": run.created_at.isoformat() if run.created_at else None,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "attempt_summary": gate.get("attempt_summary") or {},
        "targets": [{
            "target_type": x.target_type, "target_id": x.target_id, "name": x.target_name,
            "asset_version": x.asset_version, "status": x.status, "run_id": x.run_id,
            "task_id": x.task_id, "attempts": x.attempts, "error": x.error,
            "result": x.result or {},
        } for x in (items or [])],
        **counts,
    }
