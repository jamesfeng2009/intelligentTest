"""P2-02：测试数据写操作、清理授权、变量预检与审计。

安全边界：
- production 永远禁止自动 setup 写和 cleanup；不能通过请求参数覆盖。
- cleanup 必须同时满足项目开关、环境授权、用例/步骤白名单和本次确认。
- 只允许精确资源路径（路径中必须有资源 ID 或 ``{{id}}``），禁止集合/批量删除。
- 拒绝发生在 HTTP sender 之前；本模块不打印 Cookie、Authorization 或变量值。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException
from sqlalchemy.orm import Session

from web import models as m

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
DANGEROUS_PATH = re.compile(r"(?:/batch(?:-delete|-remove)?|/bulk|/all|/truncate|/drop|/reset)(?:/|$)", re.I)
VARIABLE_RE = re.compile(r"\{\{\s*([A-Za-z_][\w.]*)\s*\}\}")
DATA_FACTORY_RE = re.compile(r"\$\{[^}]+\}")


@dataclass
class PolicyDecision:
    allowed: bool
    code: str = ""
    reason: str = ""

    def as_dict(self) -> dict:
        return {"allowed": self.allowed, "code": self.code, "reason": self.reason}


def environment_kind(env_row: m.ApiEnvironment | None, override_base_url: str = "") -> str:
    if env_row is not None:
        kind = str(getattr(env_row, "environment_type", "") or "test").lower()
        if kind in ("production", "prod"):
            return "production"
        if kind in ("test", "staging", "development", "dev", "local"):
            return kind
    base = override_base_url or (env_row.base_url if env_row is not None else "") or ""
    host = (urlsplit(base).hostname or "").lower()
    # 未显式分类时，只有本机/保留测试域名可视为测试；其他主机按 unknown，
    # 不允许自动 cleanup。普通只读请求不受此限制。
    if host in ("127.0.0.1", "localhost", "::1", "testserver") or host.endswith(".test"):
        return "test" if env_row is None else (getattr(env_row, "environment_type", "") or "test")
    return "unknown"


def _template_path(step: dict) -> str:
    path = str(step.get("path") or "")
    if path.startswith("http"):
        path = urlsplit(path).path
    return path.split("?", 1)[0]


def normalize_pattern(pattern: str) -> str:
    value = str(pattern or "").strip()
    if not value:
        return ""
    if value.startswith("http"):
        value = urlsplit(value).path
    if not value.startswith("/"):
        value = "/" + value
    return value.rstrip("/") or "/"


def path_matches(pattern: str, path: str) -> bool:
    """白名单匹配；``{id}``/``{{id}}``/``*`` 只匹配一个非斜杠路径段。"""
    pattern = normalize_pattern(pattern)
    actual = _template_path({"path": path})
    if not pattern:
        return False
    pat = re.sub(r"\{\{?[A-Za-z_][\w.]*\}?\}", "*", pattern)
    pat = re.escape(pat).replace(r"\*", "[^/]+")
    return re.fullmatch(pat, actual.rstrip("/") or "/") is not None


def _has_resource_id(step: dict) -> bool:
    path = _template_path(step)
    if re.search(r"\{\{?[A-Za-z_][\w.]*\}?\}", path):
        return True
    # 最后一段必须是数字/UUID/非集合 key；至少不能停在 /products、/users 等集合。
    last = path.rstrip("/").rsplit("/", 1)[-1]
    return bool(last and last.lower() not in {
        "products", "users", "orders", "items", "resources", "assets", "cases", "tasks",
        "batch", "bulk", "all", "delete", "cleanup", "reset", "truncate",
    })


def authorize_write(*, environment_type: str, confirmed_write_scope: bool,
                    operation: str = "write", lifecycle_case: bool = True) -> PolicyDecision:
    if environment_type == "production":
        return PolicyDecision(False, "production_write_forbidden",
                             f"生产环境禁止自动{operation}；请在受控变更流程外手工执行")
    if operation == "cleanup":
        return PolicyDecision(True)
    if lifecycle_case and not confirmed_write_scope:
        return PolicyDecision(False, "write_scope_confirmation_required",
                             f"{operation} 包含写请求，必须显式确认 write_scope")
    return PolicyDecision(True)


def authorize_cleanup(db: Session, *, project: m.Project, env_row: m.ApiEnvironment | None,
                      environment_type: str, step: dict, confirmed: bool,
                      resource: dict | None = None) -> PolicyDecision:
    if environment_type == "production":
        return PolicyDecision(False, "production_cleanup_forbidden", "生产环境禁止自动清理")
    if environment_type not in ("test", "development", "dev", "local", "staging"):
        return PolicyDecision(False, "environment_not_authorized",
                             f"环境类型 {environment_type or 'unknown'} 未授权自动清理")
    if not bool((getattr(project, "test_data_policy", None) or {}).get("cleanup_enabled")):
        return PolicyDecision(False, "project_cleanup_disabled", "项目未启用测试数据自动清理")
    if env_row is None or not bool(getattr(env_row, "cleanup_allowed", False)):
        return PolicyDecision(False, "environment_cleanup_disabled", "环境未授权 cleanup_allowed")
    if not confirmed:
        return PolicyDecision(False, "cleanup_confirmation_required",
                             "本次运行未确认 allow_cleanup/confirm_write_scope")
    meta = step.get("cleanup") if isinstance(step.get("cleanup"), dict) else {}
    if not meta and not step.get("resource"):
        return PolicyDecision(False, "cleanup_metadata_required", "清理步骤缺少 cleanup/resource 元数据")
    if meta.get("enabled") is False or step.get("enabled") is False:
        return PolicyDecision(False, "cleanup_step_disabled", "清理步骤已停用")
    method = str(step.get("method") or "GET").upper()
    if method not in ("DELETE", "POST", "PUT", "PATCH"):
        return PolicyDecision(False, "cleanup_method_not_allowed", f"不允许 {method} 作为清理操作")
    if method == "DELETE" and step.get("allow_non_resource_delete") is not True and not _has_resource_id(step):
        return PolicyDecision(False, "bulk_delete_forbidden", "禁止集合/批量删除；必须绑定单个资源 ID")
    path = _template_path(step)
    if DANGEROUS_PATH.search(path):
        return PolicyDecision(False, "dangerous_cleanup_path", "危险批量/重置路径禁止自动执行")
    allowed_methods = {str(x).upper() for x in (getattr(env_row, "cleanup_methods", None) or ["DELETE"])}
    if method not in allowed_methods:
        return PolicyDecision(False, "cleanup_method_not_allowed",
                             f"环境白名单不允许 {method}；仅允许 {sorted(allowed_methods)}")
    # 环境白名单是授权上限；步骤 allowed_paths 只能声明更具体的资源路径，
    # 不能自行增加环境未授予的路径。
    patterns = list(getattr(env_row, "cleanup_path_whitelist", None) or [])
    if not any(path_matches(pattern, path) for pattern in patterns):
        return PolicyDecision(False, "cleanup_path_not_whitelisted",
                             f"清理路径 {path} 不在环境白名单")
    step_patterns = list(meta.get("allowed_paths") or [])
    if step_patterns and not any(path_matches(pattern, path) for pattern in step_patterns):
        return PolicyDecision(False, "cleanup_path_not_whitelisted",
                             f"清理路径 {path} 不在步骤声明范围内")
    resource = resource or step.get("resource") or {}
    if resource.get("project_id") not in (None, project.id):
        return PolicyDecision(False, "cross_project_resource", "资源 project_id 与当前项目不一致")
    if resource.get("environment_id") not in (None, getattr(env_row, "id", 0)):
        return PolicyDecision(False, "cross_environment_resource", "资源不属于当前环境")
    if resource.get("kind") and meta.get("resource_kind") and resource["kind"] != meta["resource_kind"]:
        return PolicyDecision(False, "resource_kind_mismatch", "资源类型与清理步骤不匹配")
    path_vars = re.findall(r"\{\{\s*([A-Za-z_][\w.]*)\s*\}\}", _template_path(step))
    declared_id_var = ((step.get("resource_plan") or {}).get("id_variable") or
                       (step.get("resource") or {}).get("id_variable"))
    if not step.get("resource_id") and not (step.get("params") or {}).get("path") \
            and not resource.get("id") and not path_vars:
        return PolicyDecision(False, "resource_id_missing", "清理步骤未绑定资源 ID")
    if declared_id_var and path_vars and declared_id_var not in path_vars:
        return PolicyDecision(False, "resource_id_mismatch", "清理路径未绑定 resource_plan.id_variable")
    return PolicyDecision(True)


def make_cookie_sender(base_sender=None):
    """单用例 Cookie Jar；只在内存保存，不写入 evidence/变量快照。"""
    from agents.api_flow import default_sender
    from http.cookies import SimpleCookie
    from urllib.parse import urlsplit

    base_sender = base_sender or default_sender
    jars: dict[str, dict[str, str]] = {}

    def sender(req: dict):
        host = (urlsplit(req.get("url") or "").hostname or "").lower()
        jar = jars.setdefault(host, {})
        headers = dict(req.get("headers") or {})
        has_cookie = any(k.lower() == "cookie" for k in headers)
        if jar and not has_cookie:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
        wrapped = {**req, "headers": headers}
        resp = base_sender(wrapped)
        raw_headers = resp.get("headers") or {}
        for key, value in raw_headers.items():
            if key.lower() != "set-cookie":
                continue
            # requests 的合并 header 可能包含多个 cookie；SimpleCookie 能解析常见格式。
            cookie = SimpleCookie()
            try:
                cookie.load(str(value))
            except Exception:
                continue
            for name, morsel in cookie.items():
                if morsel.value == "" or morsel["max-age"] == "0":
                    jar.pop(name, None)
                else:
                    jar[name] = morsel.value
        return resp

    sender.cookie_names = lambda host="": sorted(jars.get(host, {}))
    return sender


def make_sender(base_sender, *, phase: str, db: Session, project: m.Project,
                env_row: m.ApiEnvironment | None, environment_type: str,
                confirmed_write: bool, case_id: int, actor: str,
                audit: list[dict], allow_write: bool = True, lifecycle_case: bool = True):
    """在最终 HTTP 请求发出前执行写/清理策略，并收集无秘密审计。"""
    from agents.api_flow import RequestPolicyBlocked, default_sender

    base_sender = base_sender or default_sender

    def sender(req: dict):
        method = str(req.get("method") or "GET").upper()
        url = str(req.get("url") or "")
        path = urlsplit(url).path
        policy_step = req.get("_policy_step") or {}
        auth_setup = phase == "setup" and bool(policy_step.get("auth_setup"))
        audit_seq = None
        if phase == "teardown":
            # 每个真正进入 sender 的请求按顺序对应一个审计行；后续 complete
            # 用该序号关联执行记录，不能用含 {{id}} 的模板匹配已渲染 URL。
            audit_seq = sum(1 for x in audit if "_audit_seq" in x)
        if method in WRITE_METHODS:
            decision = authorize_write(environment_type=environment_type,
                                       confirmed_write_scope=confirmed_write or auth_setup,
                                       operation="cleanup" if phase == "teardown" else "write",
                                       lifecycle_case=lifecycle_case and not auth_setup)
            if not decision.allowed:
                if phase == "teardown":
                    step = {"method": method, "path": path}
                    row = cleanup_audit_record(
                        project_id=project.id, case_id=case_id, actor=actor,
                        environment_id=getattr(env_row, "id", 0), step=step, decision=decision,
                        resource={}, result="rejected")
                    row["_audit_seq"] = audit_seq
                    audit.append(row)
                raise RequestPolicyBlocked(decision.code, decision.reason)
        if phase == "teardown":
            # 节点定义通过 req 内部受控字段传入；build_request 不发送该字段。
            step = {**(req.get("_policy_step") or {"method": method, "path": path}),
                    "rendered_path": path}
            decision = authorize_cleanup(
                db, project=project, env_row=env_row, environment_type=environment_type,
                step=step, confirmed=confirmed_write,
                resource=step.get("resource") or {})
            resource = {**(step.get("resource") or {})}
            if decision.allowed:
                # 资源 ID 可能同时是被保护的提取值：审计只存不可逆摘要，
                # 不保存渲染后的真实 ID/完整 URL；删除结果由目标系统验证。
                segments = path.rstrip("/").rsplit("/", 1)
                if len(segments) == 2 and segments[1]:
                    digest = hashlib.sha256(segments[1].encode("utf-8")).hexdigest()[:16]
                    resource["id"] = "sha256:" + digest
                    resource["ref"] = "sha256:" + digest
            row = cleanup_audit_record(
                project_id=project.id, case_id=case_id, actor=actor,
                environment_id=getattr(env_row, "id", 0), step=step, decision=decision,
                resource=resource, result="attempted" if decision.allowed else "rejected")
            row["_audit_seq"] = audit_seq
            audit.append(row)
            if not decision.allowed:
                raise RequestPolicyBlocked(decision.code, decision.reason)
        elif phase in ("setup", "main") and method in WRITE_METHODS and not allow_write:
            decision = PolicyDecision(False, "write_not_allowed", "当前阶段禁止写请求")
            raise RequestPolicyBlocked(decision.code, decision.reason)
        return base_sender(req)

    return sender


def complete_audit_results(audit: list[dict], evidence: dict) -> list[dict]:
    """按清理步骤顺序绑定真实状态；授权拒绝记录保留 rejected/reason。"""
    cleanup_steps = [s for s in ((evidence.get("cleanup") or {}).get("steps") or [])
                     if s.get("type") == "request"]
    result_rows = []
    for row in audit:
        seq = row.pop("_audit_seq", None)
        matched = cleanup_steps[seq] if isinstance(seq, int) and seq < len(cleanup_steps) else None
        if row["decision"] == "rejected":
            row["result"] = "rejected"
            if matched is not None and matched.get("reason_code"):
                row["reason_code"] = matched["reason_code"]
        elif matched is not None:
            row["result"] = str(matched.get("status") or "unknown")
            if matched.get("category"):
                row["reason_code"] = matched["category"]
        result_rows.append(row)
    return result_rows


def cleanup_audit_record(*, project_id: int, case_id: int, actor: str,
                         environment_id: int, step: dict, decision: PolicyDecision,
                         resource: dict | None = None, result: str = "",
                         detail: str = "") -> dict:
    """生成不含秘密的审计记录；保存 AssetRun 时绑定真实 run_id。"""
    resource = resource or step.get("resource") or {}
    return {
        "project_id": project_id, "case_id": case_id, "run_id": 0,
        "actor": actor or "", "environment_id": int(resource.get("environment_id") or environment_id or 0),
        "resource_kind": str(resource.get("kind") or ""),
        "resource_ref": str(resource.get("ref") or resource.get("id") or step.get("resource_id") or ""),
        "rendered_path": "",  # 不持久化真实资源 ID；保留列供未来非敏感路径审计。
        "method": str(step.get("method") or ""), "path_template": _template_path(step)[:512],
        "decision": "allowed" if decision.allowed else "rejected",
        "reason_code": decision.code or result, "result": result,
        "detail": str(detail or decision.reason or "")[:1000],
    }


def _extractor_names(step: dict) -> set[str]:
    names = set()
    for item in step.get("extractors") or []:
        if isinstance(item, dict) and item.get("name"):
            names.add(str(item["name"]))
    return names


def find_missing_variables(case: dict, initial_variables: dict[str, Any]) -> list[dict]:
    """静态检查 setup→main→teardown 的未定义模板变量。

    只检查显式 P2 资源/清理用例；普通旧用例不启用，避免改变兼容语义。
    前序 extractor 视为生产者；脚本 set_variable 无法可靠静态枚举时，可在
    步骤声明 ``produces_variables``，否则脚本步骤之后的同名引用可能被误报。
    """
    required = bool(case.get("required_variables") or case.get("setup_steps") or
                    case.get("teardown_steps") or any(s.get("cleanup") for s in case.get("steps") or []))
    if not required:
        return []
    available = set(initial_variables or {})
    missing: list[dict] = []
    # 即使 required_variables 暂未被模板引用，也属于运行前置契约，不能等到
    # 请求阶段才因空凭证/错误资源 ID 产生副作用。
    for name in case.get("required_variables") or []:
        root = str(name or "").split(".", 1)[0]
        if root and root not in available:
            missing.append({"phase": "preflight", "index": -1,
                            "step": "required_variables", "variable": root,
                            "reason": f"缺少必需变量 {root}"})
    phases = [("setup", case.get("setup_steps") or []),
              ("main", case.get("steps") or []),
              ("teardown", case.get("teardown_steps") or [])]
    for phase, steps in phases:
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            embedded = json.dumps({k: step.get(k) for k in
                                   ("path", "path_params", "params", "headers", "body", "assertions")},
                                  ensure_ascii=False, default=str)
            for name in sorted(set(VARIABLE_RE.findall(embedded))):
                root = name.split(".", 1)[0]
                if root not in available:
                    missing.append({"phase": phase, "index": index,
                                    "step": step.get("name") or f"{phase}[{index}]",
                                    "variable": root,
                                    "reason": f"步骤 {step.get('name') or index} 引用了未提供变量 {root}"})
            available |= _extractor_names(step)
            available |= {str(x) for x in (step.get("produces_variables") or [])}
    return missing


def blocked_evidence(missing: list[dict]) -> dict:
    first = missing[0]
    message = first["reason"] if first else "变量预检失败"
    steps = [{"name": "variable_preflight", "type": "preflight", "status": "blocked",
              "category": "missing_variable", "error": message,
              "missing_variables": missing}]
    return {"status": "blocked", "total": 0, "passed": 0, "failed": 0, "error": 0,
            "timeout": 0, "skipped": 0, "blocked": 1, "passed_rate": 0.0,
            "steps": steps, "variables": {}, "preflight": {"ok": False, "missing": missing},
            "error_count": 0, "error_message": message, "summary": message}
