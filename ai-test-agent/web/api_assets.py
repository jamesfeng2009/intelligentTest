"""API 资产对象级校验、鉴权注入、版本哈希与运行辅助。"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from . import models as m
from .storage_crypto import decrypt_str, encrypt_str


SYSTEM_ACTOR = {"username": "system", "role": "admin"}


def can_access_project(db: Session, project: m.Project, user: dict | None = None,
                       write: bool | None = None) -> bool:
    user = user or SYSTEM_ACTOR
    if write is None:
        write = user.get("_access") == "w"
    if user.get("role") == "admin":
        return True
    username = str(user.get("username") or "")
    if not username:
        return False
    member = db.query(m.ProjectMember).filter_by(project_id=project.id, username=username).first()
    if member is None:
        # 无 owner 的历史项目也属于受保护对象；迁移会把它们归属 admin。
        return False
    if not write:
        return True
    if user.get("role") == "viewer":
        return False
    return member.member_role in ("owner", "editor")


def require_project(db: Session, project_id: int, *, write: bool | None = None,
                    user: dict | None = None) -> m.Project:
    project = db.get(m.Project, int(project_id or 0))
    if project is None:
        raise HTTPException(404, "项目不存在")
    if not can_access_project(db, project, user=user, write=write):
        raise HTTPException(404, "项目不存在或无权访问")
    return project


def get_project(db: Session, project_id: int, *, write: bool | None = None,
                user: dict | None = None) -> m.Project:
    return require_project(db, project_id, write=write, user=user)


def bind_task_context(db: Session, project_id: int, context: dict | None,
                      task_id: int | None = None) -> dict:
    """执行关联 Task 必须同项目，并固化恢复时的执行代次/owner。"""
    safe = dict(context or {})
    raw_task_id = task_id if task_id is not None else safe.get("task_id")
    if not raw_task_id:
        return safe
    try:
        numeric_id = int(raw_task_id)
    except (TypeError, ValueError):
        raise HTTPException(422, "task_id 非法")
    task = db.get(m.Task, numeric_id)
    if task is None or task.project_id != int(project_id):
        raise HTTPException(404, "关联任务不存在或不属于当前项目")
    safe["task_id"] = numeric_id
    safe["task_generation"] = int(task.run_generation or 0)
    safe["task_worker_owner"] = task.worker_owner or ""
    return safe


def accessible_project_ids(db: Session, user: dict) -> list[int]:
    rows = db.query(m.Project.id, m.Project.owner_id).all()
    if user.get("role") == "admin":
        return [pid for pid, _ in rows]
    member_ids = {row.project_id for row in db.query(m.ProjectMember).filter_by(
        username=user.get("username", "")).all()}
    return [pid for pid, _owner_id in rows if pid in member_ids]


def get_owned(db: Session, model: type, object_id: int, project_id: int | None = None,
              label: str = "对象", *, write: bool | None = None, user: dict | None = None):
    obj = db.get(model, int(object_id or 0))
    if obj is None:
        raise HTTPException(404, f"{label}不存在")
    pid = int(getattr(obj, "project_id", 0) or 0)
    if project_id is not None and pid != int(project_id):
        # 不泄露其他项目对象是否存在。
        raise HTTPException(404, f"{label}不存在")
    if pid:
        require_project(db, pid, write=write, user=user)
    return obj


def validate_environment(db: Session, project_id: int, environment_id: int,
                         user: dict | None = None) -> m.ApiEnvironment | None:
    if not environment_id:
        return None
    return get_owned(db, m.ApiEnvironment, environment_id, project_id, "环境", user=user)


def validate_endpoint(db: Session, project_id: int, endpoint_id: int,
                      user: dict | None = None) -> m.ApiEndpoint | None:
    if not endpoint_id:
        return None
    return get_owned(db, m.ApiEndpoint, endpoint_id, project_id, "接口", user=user)


def validate_auth(db: Session, project_id: int, auth_id: int,
                  user: dict | None = None) -> m.ApiAuthCredential | None:
    if not auth_id:
        return None
    return get_owned(db, m.ApiAuthCredential, auth_id, project_id, "鉴权配置", user=user)


def auth_dict(obj: m.ApiAuthCredential) -> dict:
    return {
        "id": obj.id, "project_id": obj.project_id, "name": obj.name,
        "auth_type": obj.auth_type, "configured": bool(obj.config_encrypted),
        "secret_mask": "********" if obj.config_encrypted else "",
        "created_at": str(obj.created_at), "updated_at": str(obj.updated_at),
    }


def save_auth(db: Session, obj: m.ApiAuthCredential, body: dict) -> None:
    auth_type = str(body.get("auth_type") or obj.auth_type or "none")
    if auth_type not in ("none", "bearer", "api_key", "login_token"):
        raise HTTPException(400, "不支持的鉴权类型")
    obj.auth_type = auth_type
    secret = body.get("secret")
    config = body.get("config") if isinstance(body.get("config"), dict) else {}
    if secret:
        config = {**config, "token": secret}
    if body.get("password"):
        config = {**config, "password": body["password"]}
    # 更新时未提供新密钥则保留旧密文；切到 none 才清空。
    if config:
        allowed = {k: v for k, v in config.items() if k in (
            "token", "header_name", "prefix", "username", "password", "login_path",
            "token_field", "username_field", "password_field", "method", "timeout", "force_login")}
        obj.config_encrypted = encrypt_str(json.dumps(allowed, ensure_ascii=False))
    elif auth_type == "none":
        obj.config_encrypted = ""


def decrypt_auth(obj: m.ApiAuthCredential | None) -> dict:
    if obj is None or not obj.config_encrypted:
        return {}
    try:
        data = json.loads(decrypt_str(obj.config_encrypted))
        return data if isinstance(data, dict) else {}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(409, f"鉴权配置无法解密，请重新保存: {type(exc).__name__}") from exc


def auth_headers(auth: m.ApiAuthCredential | None, variables: dict | None = None) -> dict:
    config = decrypt_auth(auth)
    if not config:
        return {}
    if auth.auth_type == "login_token":
        # 登录换 token 由执行路由完成；此处仅支持已通过运行变量注入的 token。
        token = str((variables or {}).get("token") or config.get("token") or "")
        if not token:
            return {}
        return {"Authorization": f"{config.get('prefix') or 'Bearer'} {token}"}
    if auth.auth_type == "bearer":
        return {"Authorization": f"{config.get('prefix') or 'Bearer'} {config.get('token', '')}"}
    if auth.auth_type == "api_key":
        return {str(config.get("header_name") or "X-API-Key"): str(config.get("token", ""))}
    return {}


def resolve_auth_headers(auth: m.ApiAuthCredential, base_url: str = "",
                         variables: dict | None = None) -> dict:
    """返回 headers；login_token 使用独立登录请求换 token，失败不匿名放行。"""
    import requests
    config = decrypt_auth(auth)
    if auth.auth_type != "login_token":
        return {"headers": auth_headers(auth, variables)}
    token = str((variables or {}).get("token") or "")
    if token and not config.get("force_login"):
        return {"headers": {"Authorization": f"{config.get('prefix') or 'Bearer'} {token}"},
                "variables": {"token": token}}
    login_path = str(config.get("login_path") or "").strip()
    username = str(config.get("username") or "")
    password = str(config.get("password") or "")
    if not login_path:
        return {"error": "login_token 缺少 login_path，或运行变量未提供 token"}
    try:
        url = login_path if login_path.startswith("http") else base_url.rstrip("/") + "/" + login_path.lstrip("/")
        method = str(config.get("method") or "POST").upper()
        payload = {str(config.get("username_field") or "username"): username,
                   str(config.get("password_field") or "password"): password}
        resp = requests.request(method, url, json=payload, timeout=float(config.get("timeout") or 10))
        if resp.status_code >= 400:
            return {"error": f"登录接口返回 HTTP {resp.status_code}"}
        data = resp.json()
        token = data.get(str(config.get("token_field") or "token"))
        if not token and isinstance(data.get("data"), dict):
            token = data["data"].get(str(config.get("token_field") or "token"))
        if not token:
            return {"error": "登录响应缺少 token 字段"}
        return {"headers": {"Authorization": f"{config.get('prefix') or 'Bearer'} {token}"},
                "variables": {"token": str(token)}}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"登录换 token 失败: {type(exc).__name__}: {exc}"}


def content_hash(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def case_content(case: m.ApiCase) -> dict:
    return {
        "name": case.name, "description": case.description, "endpoint_id": case.endpoint_id,
        "environment_id": case.environment_id, "steps": case.steps or [],
        "setup_steps": getattr(case, "setup_steps", None) or [],
        "teardown_steps": getattr(case, "teardown_steps", None) or [],
        "cleanup_policy": getattr(case, "cleanup_policy", None) or {},
        "required_variables": getattr(case, "required_variables", None) or [],
        "resource_plan": getattr(case, "resource_plan", None) or {},
        "variables": case.variables or {}, "pre_script": case.pre_script or "",
        "post_script": case.post_script or "", "tags": case.tags or [],
    }


def json_equal(left: Any, right: Any) -> bool:
    """JSON 结构相等；严格区分 bool 与 0/1，避免 Python 1 == True 漏检。"""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return set(left) == set(right) and all(json_equal(left[k], right[k]) for k in left)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(json_equal(a, b) for a, b in zip(left, right))
    if type(left) is not type(right) and isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    return left == right


MAX_DB_ID = 2_147_483_647


def parse_int(value: Any, field: str, *, minimum: int = 0, maximum: int = MAX_DB_ID) -> int:
    """严格解析 JSON/表单整数 ID；bool、1.0、1e0、超大值都不接受。

    不能用 int(1.9) 后既校验又把原始 1.9 落库：SQLite/PG 会各自舍入，
    造成“校验 A、写入 B”。数据库 ID 统一限制在当前所有整型主键范围内。
    """
    if isinstance(value, bool):
        raise HTTPException(400, f"{field} 必须是整数")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if not text or (text.startswith("+") and not text[1:].isdigit()) or \
                (text.startswith("-") and not text[1:].isdigit()) or \
                (not text.startswith(("+", "-")) and not text.isdigit()):
            raise HTTPException(400, f"{field} 必须是整数")
        try:
            number = int(text, 10)
        except ValueError as exc:
            raise HTTPException(400, f"{field} 必须是整数") from exc
    else:
        raise HTTPException(400, f"{field} 必须是整数")
    if number < minimum or number > maximum:
        raise HTTPException(400, f"{field} 超出有效范围")
    return number


def body_int(body: dict, field: str, default: int = 0, *, minimum: int = 0) -> int:
    """读取请求体整数；None/空串使用默认值，但 bool/list/float 不被 `or` 吞掉。"""
    raw = body.get(field, default)
    if raw in (None, ""):
        raw = default
    return parse_int(raw, field, minimum=minimum)


def assert_expected_version(case: m.ApiCase, expected: Any) -> None:
    if expected in (None, ""):
        return
    try:
        expected_int = parse_int(expected, "version", minimum=1)
    except HTTPException as exc:
        raise HTTPException(400, "version 必须是整数") from exc
    if expected_int != int(case.version or 1):
        raise HTTPException(409, f"用例已被修改（当前 version={case.version}），请刷新后重试")


def sanitize_variables(variables: dict | None, secret_keys: set[str] | None = None) -> dict:
    def walk(value):
        if isinstance(value, dict):
            out = {}
            for key, item in value.items():
                sensitive = ((str(key).lower() in secret_keys) if secret_keys
                             else is_secret_key(str(key)))
                out[key] = ("********" if sensitive and item not in (None, "", [], {})
                            else walk(item) if isinstance(item, (dict, list)) else item)
            return out
        if isinstance(value, list):
            return [walk(item) for item in value]
        return value

    return walk(variables or {})


def contains_mask(value: Any) -> bool:
    if value == "********":
        return True
    if isinstance(value, dict):
        return any(contains_mask(v) for v in value.values())
    if isinstance(value, list):
        return any(contains_mask(v) for v in value)
    return False


def reject_unresolved_masks(value: Any, field: str) -> None:
    if contains_mask(value):
        raise HTTPException(400, f"{field} 含未解析的脱敏占位符，请重新输入敏感值或刷新后重试")


def is_secret_key(key: str) -> bool:
    """按词段识别凭证，避免 nonsecret/secretary 等普通变量被误判。"""
    import re
    camel_split = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(key))
    normalized = re.sub(r"[^a-z0-9]+", "_", camel_split.lower()).strip("_")
    parts = set(normalized.split("_"))
    if parts & {"password", "passwd", "token", "secret", "authorization", "credential",
                "cookie", "session", "sessionid", "jsessionid", "phpsessid", "xsrf"}:
        return True
    return normalized in {"apikey", "accesskey", "secretkey", "clientsecret", "privatekey"} or any(
        marker in normalized for marker in ("api_key", "access_key", "secret_key", "access_token"))


def freeze_variables(variables: dict | None, source: str, source_id: int) -> dict:
    """非敏感值原样冻结；敏感值只保存服务端引用，不保存明文或掩码。"""
    out = {}
    for key, value in (variables or {}).items():
        if is_secret_key(str(key)) and value not in (None, ""):
            out[key] = f"secret://{source}/{int(source_id)}/{key}"
        else:
            out[key] = value
    return out


def resolve_variable_refs(db, project_id: int, variables: dict) -> dict:
    """解析 freeze_variables 生成的引用；引用失效时返回明确错误而非使用占位符。"""
    resolved = dict(variables or {})
    for key, value in list(resolved.items()):
        if not isinstance(value, str) or not value.startswith("secret://"):
            continue
        parts = value.split("/")
        if len(parts) != 5 or parts[0] != "secret:" or parts[2] not in ("environment", "pool"):
            raise ValueError(f"变量 {key} 的 secret 引用无效")
        source, raw_source_id, ref_key = parts[2], parts[3], parts[4]
        if not raw_source_id.isdigit() or not 1 <= int(raw_source_id) <= 2_147_483_647:
            raise ValueError(f"变量 {key} 的 secret 引用无效")
        source_id = int(raw_source_id)
        if source == "environment":
            row = db.get(m.ApiEnvironment, source_id)
            if row is None or (project_id and row.project_id != project_id):
                raise ValueError(f"变量 {key} 引用的环境不存在")
            current = (row.variables or {}).get(ref_key)
        else:
            row = db.get(m.ApiVariablePool, source_id)
            if row is None or (project_id and row.project_id != project_id):
                raise ValueError(f"变量 {key} 引用的变量池不存在")
            current = row.value
        if current in (None, ""):
            raise ValueError(f"变量 {key} 的 secret 引用已失效，请更新环境后重试")
        resolved[key] = current
    return resolved


_SAFE_SECRET_KEYS = {"name", "from", "used_default", "target", "path", "comparator", "type"}
_TEXT_EVIDENCE_KEYS = {
    "url", "error", "message", "summary", "request", "logs", "expected", "actual",
    "error_message", "reason", "stack", "locator_value", "body", "response", "text",
    "output", "content",
}


def _scrub_text(value: str, secrets: set[str]) -> str:
    """清洗自由文本中的已知秘密及常见凭证形态，不能只依赖字段名。"""
    import re
    from urllib.parse import quote, quote_plus

    for secret in sorted(secrets, key=len, reverse=True):
        if not secret:
            continue
        for candidate in {secret, quote(secret, safe=""), quote_plus(secret)}:
            if not candidate:
                continue
            if len(candidate) < 4:
                # 短凭证只在明显分隔的 token 边界替换，避免把普通单词中的
                # 两个字符全部打成星号；URL 路径段 /use/7q 仍可命中。
                pattern = rf"(?<![A-Za-z0-9]){re.escape(candidate)}(?![A-Za-z0-9])"
                value = re.sub(pattern, "********", value)
            else:
                value = value.replace(candidate, "********")
    value = re.sub(r"(?i)(token|access_token|password|secret|api_key)=([^&\s\"']+)",
                   r"\1=********", value)
    value = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1********", value)
    # 自由日志/异常中的 Cookie 头不能依赖“是否已收集到提取值”。
    value = re.sub(r"(?i)((?:set-cookie|cookie)\s*:\s*)([^\r\n\"']+)",
                   lambda m: m.group(1) + _redact_cookie_header_text(m.group(2)), value)
    return value


def _redact_cookie_header_text(text: str) -> str:
    """遮盖 Cookie/Set-Cookie 中每个 name=value，保留 Path/HttpOnly 等属性。"""
    parts = text.split(";")
    attrs = {"path", "domain", "expires", "max-age", "samesite", "priority",
             "httponly", "secure", "partitioned"}
    out = []
    for index, part in enumerate(parts):
        name, sep, value = part.partition("=")
        if sep and (index == 0 or name.strip().lower() not in attrs):
            out.append(f"{name}=********")
        else:
            out.append(part)
    return ";".join(out)


def collect_secret_values(value: Any, _key: str = "", sensitive: bool = False) -> set[str]:
    """从变量、敏感输入、Header、提取结果中收集原值，供日志/错误文本统一清洗。"""
    found: set[str] = set()
    if isinstance(value, dict):
        named_secret = is_secret_key(str(value.get("name") or ""))
        target_text = json.dumps(value.get("target") or {}).lower()
        sensitive_target = any(w in target_text for w in ("password", "passwd", "token", "secret"))
        params = value.get("params") if isinstance(value.get("params"), dict) else {}
        if is_secret_key(str(params.get("name") or "")):
            named_secret = True
        # 步骤名含 token/password 只说明直接输入值敏感，不能把整个步骤的
        # status_code/expected/source_refs 都当成秘密；值相等断言例外。
        value_equals = str(value.get("type") or "") == "value_equals"
        # 提取器可把登录凭证改名为 ticket/value 等任意名称；所有实际提取值
        # 都按潜在凭证收集，不能仅依赖变量名或 target 名。
        extracted_values = value.get("extracted")
        if isinstance(extracted_values, list):
            for ext in extracted_values:
                if (isinstance(ext, dict) and
                        str(ext.get("from") or "") not in ("status_code", "response_time") and
                        ext.get("value") not in (None, "", [], {})):
                    found.add(str(ext["value"]))
        for key, item in value.items():
            key_text = str(key)
            child_sensitive = sensitive or key_text in ("extracted", "extractions")
            secret_key = is_secret_key(key_text) and key_text not in _SAFE_SECRET_KEYS
            direct_sensitive_value = (
                key_text == "value" and (named_secret or sensitive_target)
                or key_text == "params" and sensitive_target and isinstance(item, dict)
                and item.get("value") not in (None, ""))
            if direct_sensitive_value and isinstance(item, (str, int, float, dict)):
                if isinstance(item, dict):
                    found.update(collect_secret_values(item, "params", True))
                else:
                    found.add(str(item))
            elif key_text == "value" and key_text == "extracted" and isinstance(item, (str, int, float)):
                found.add(str(item))
            elif secret_key:
                if isinstance(item, (dict, list)):
                    found.update(collect_secret_values(item, key_text, True))
                elif item not in (None, ""):
                    found.add(str(item))
            elif value_equals and key_text in ("expected", "actual") and isinstance(item, (str, int, float)):
                found.add(str(item))
            elif isinstance(item, (dict, list)):
                found.update(collect_secret_values(item, key_text, child_sensitive))
        return found
    if isinstance(value, list):
        for item in value:
            found.update(collect_secret_values(item, _key, sensitive))
    elif sensitive and isinstance(value, (str, int, float)) and _key not in _SAFE_SECRET_KEYS:
        found.add(str(value))
    return {x for x in found if x and x != "********"}


def _scalar_leaves(value: Any, prefix: str = "") -> dict[str, Any]:
    """按路径展开嵌套变量，用于发现脚本对 dict/list 的原地修改。"""
    leaves: dict[str, Any] = {}
    if isinstance(value, dict):
        for key, item in value.items():
            leaves.update(_scalar_leaves(item, f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            leaves.update(_scalar_leaves(item, f"{prefix}[{index}]"))
    elif value is not None and not isinstance(value, bool):
        leaves[prefix] = value
    return leaves


def collect_execution_secrets(evidence: dict, initial_variables: dict | None = None) -> set[str]:
    """收集执行证据及运行期生成的潜在凭证。

    未变化的普通变量不加入 secret 集合，避免把所有诊断值都掩码；敏感名称、
    所有提取值以及执行后新增/变化的标量叶子必须纳入，因为脚本可将凭证改成
    任意名称并写入 URL、日志或断言。initial_variables 必须是执行前深拷贝。
    """
    found = collect_secret_values(evidence or {})
    found.update(str(x) for x in (evidence or {}).get("_runtime_touched") or []
                 if isinstance(x, (str, int, float)) and not isinstance(x, bool))
    variables = (evidence or {}).get("variables")
    if isinstance(variables, dict):
        found.update(collect_secret_values(variables))
        before = _scalar_leaves(initial_variables if isinstance(initial_variables, dict) else {})
        after = _scalar_leaves(variables)
        for path, value in after.items():
            if path in before and before.get(path) == value:
                continue
            if value not in (None, "") and not path.endswith(tuple(f".{x}" for x in _SAFE_SECRET_KEYS)):
                found.add(str(value))
    return {x for x in found if x and x != "********"}


# 这些区域是自由数据，不是 case_id/version/counts 等协议结构；若其中的数值
# 与新提取凭证相同，可以按已知 secret 掩码，而不会破坏 CI 关联和门禁。
_FREE_FORM_KEYS = {
    "variables", "body", "json", "text", "actual", "expected", "value",
    "output", "content", "logs", "extracted", "params", "form",
}

# 这些字段决定报告归并、退出码和 CI 关联，即使其字符串值恰好等于某个提取值，
# 也绝不能改写。自由请求/响应体（free_form=True）内的同名字段不在此列。
_STRUCTURAL_KEYS = {
    "status", "execution_status", "state", "type", "decision", "reason_code",
    "category", "ref_type", "target_type", "case_id", "target_id", "suite_id",
    "item_id", "task_id", "run_id", "ci_run_id", "project_id", "version",
    "asset_version", "parent_run_id", "schedule_run_id", "token_id", "attempts",
}


def _redact_set_cookie(value: Any) -> Any:
    """Set-Cookie 只保留名称与非敏感属性，绝不回显 cookie 值。"""
    import re
    if isinstance(value, list):
        return [_redact_set_cookie(x) for x in value]
    text = str(value or "")
    first, sep, attrs = text.partition(";")
    name, eq, _ = first.partition("=")
    if not eq:
        return "********"
    return f"{name}=********" + (sep + attrs if sep else "")


def _redact_value(value: Any, _key: str, secrets: set[str],
                  free_form: bool = False) -> Any:
    if isinstance(value, dict):
        out = {}
        named_secret = is_secret_key(str(value.get("name") or ""))
        sensitive_target = any(word in json.dumps(value.get("target") or {}).lower()
                               for word in ("password", "passwd", "token", "secret"))
        sensitive_params = value.get("params") if isinstance(value.get("params"), dict) else {}
        if is_secret_key(str(sensitive_params.get("name") or "")):
            named_secret = True
        value_equals = str(value.get("type") or "") == "value_equals"
        for key, item in value.items():
            if (named_secret or (sensitive_target and key in ("value", "params"))) and key == "value":
                out[key] = "********" if item not in (None, "") else item
            elif is_secret_key(str(key)) or (key == "headers" and isinstance(item, dict)):
                if key in _SAFE_SECRET_KEYS:
                    out[key] = item
                elif key == "headers" and isinstance(item, dict):
                    out[key] = {
                        k: (_redact_cookie_header_text(str(v))
                            if str(k).lower() in ("cookie", "set-cookie") and v not in (None, "")
                            else "********" if is_secret_key(str(k)) else v)
                        for k, v in item.items()}
                elif key in ("before", "after") and isinstance(item, dict):
                    out[key] = _redact_value(item, str(key), secrets)
                else:
                    out[key] = "********" if item not in (None, "", [], {}) else item
            elif sensitive_target and key == "params" and isinstance(item, dict):
                out[key] = {k: ("********" if k == "value" and v not in (None, "") else v)
                            for k, v in item.items()}
            elif value_equals and key in ("expected", "actual"):
                out[key] = "********" if item not in (None, "", [], {}) else item
            else:
                child_free = free_form or str(key) in _FREE_FORM_KEYS
                out[key] = _redact_value(item, str(key), secrets, child_free)
        return out
    if isinstance(value, list):
        return [_redact_value(item, _key, secrets, free_form) for item in value]
    if isinstance(value, str):
        if not free_form and str(_key) in _STRUCTURAL_KEYS:
            return value
        # URL/error 等文本仍需替换秘密子串；协议枚举/ID 已在上面保护。
        return _scrub_text(value, secrets)
    if (free_form and value is not None and not isinstance(value, (dict, list, bool))
            and str(value) in secrets):
        return "********"
    return value


def redact_evidence(value: Any, _key: str = "", *, secrets: set[str] | None = None) -> Any:
    """递归脱敏执行证据；保留变量名和是否提取成功，不回显密钥值及日志副本。"""
    known = {x for x in (secrets or ()) if x and x != "********"}
    if secrets is None:
        known = collect_secret_values(value)
    return _redact_value(value, _key, known)


def extraction_summary(steps: list[dict]) -> dict:
    """只返回提取是否成功，不返回 token/password 等敏感变量值。"""
    summary = {}
    for step in steps or []:
        for ext in step.get("extracted") or []:
            name = str(ext.get("name") or "")
            if name:
                summary[name] = {"extracted": not ext.get("used_default") and ext.get("value") not in (None, ""),
                                 "used_default": bool(ext.get("used_default"))}
    return summary


def restore_masked_secrets(old, new, path: str = "root"):
    """按步骤身份/结构恢复显示掩码，而不是按数组下标猜测。

    列表重排后，先用显式 id/name 匹配旧步骤；否则用“移除所有掩码值后的
    结构指纹”匹配。无法唯一确定且仍提交掩码时直接 409，要求重新输入密钥，
    防止把字面量 ******** 落库或把 A 步骤密钥串到 B 步骤。
    """
    mask = "********"

    def has_mask(value):
        if value == mask:
            return True
        if isinstance(value, dict):
            return any(has_mask(v) for v in value.values())
        if isinstance(value, list):
            return any(has_mask(v) for v in value)
        return False

    def scrub(value):
        if value == mask:
            return "<mask>"
        if isinstance(value, dict):
            return {k: scrub(v) for k, v in value.items() if k not in ("updated_at", "created_at")}
        if isinstance(value, list):
            return [scrub(v) for v in value]
        return value

    def identity(value):
        if not isinstance(value, dict):
            return None
        for key in ("id", "step_id", "name"):
            if value.get(key) not in (None, ""):
                return (key, str(value[key]))
        return None

    if isinstance(new, dict):
        if not isinstance(old, dict):
            return new
        merged = dict(new)
        for key, value in list(merged.items()):
            if value == mask and key in old:
                merged[key] = old[key]
            elif isinstance(value, (dict, list)):
                merged[key] = restore_masked_secrets(
                    old.get(key) if isinstance(old, dict) else None, value, f"{path}.{key}")
        return merged
    if isinstance(new, list):
        old_list = old if isinstance(old, list) else []
        used: set[int] = set()
        by_identity = {}
        for index, item in enumerate(old_list):
            ident = identity(item)
            if ident is not None:
                by_identity.setdefault(ident, []).append(index)
        result = []
        for index, item in enumerate(new):
            candidate = None
            ident = identity(item)
            identity_choices = ([i for i in by_identity.get(ident, []) if i not in used]
                                 if ident else [])
            if len(identity_choices) == 1:
                candidate = identity_choices[0]
            else:
                # 即使 name/id 重复，也可用 method/path/assertions 的去掩码结构区分；
                # 只有结构同样无法唯一确定且包含待恢复密钥时才要求重新输入。
                pool = identity_choices or [i for i in range(len(old_list)) if i not in used]
                matches = [i for i in pool
                           if scrub(redact_evidence(old_list[i])) == scrub(item)]
                if len(matches) == 1:
                    candidate = matches[0]
                elif index < len(old_list) and index in pool and \
                        scrub(redact_evidence(old_list[index])) == scrub(item):
                    candidate = index
                elif has_mask(item):
                    raise HTTPException(409, f"{path}[{index}] 无法唯一匹配原步骤，密钥未保存；请重新输入")
            if candidate is None and index < len(old_list):
                candidate = index
            if candidate is not None:
                used.add(candidate)
                result.append(restore_masked_secrets(old_list[candidate], item, f"{path}[{index}]"))
            else:
                result.append(item)
        return result
    return new


def validate_suite_items(db: Session, suite: m.ApiSuite, *, require_enabled: bool = True) -> list[m.ApiSuiteCase]:
    links = (db.query(m.ApiSuiteCase).filter_by(suite_id=suite.id)
             .order_by(m.ApiSuiteCase.sort_order, m.ApiSuiteCase.id).all())
    if not links:
        raise HTTPException(409, "套件没有用例，已阻断")
    cases = []
    for link in links:
        case = db.get(m.ApiCase, link.case_id)
        if case is None or case.project_id != suite.project_id:
            raise HTTPException(409, f"套件引用的用例 {link.case_id} 不存在或跨项目，请先修复")
        if not link.enabled:
            if require_enabled:
                raise HTTPException(409, f"用例 {case.name} 在套件中已停用；请移除或启用后再运行")
            continue
        if case.status != "enabled":
            raise HTTPException(409, f"用例 {case.name} 未启用（当前 {case.status}），不能进入回归")
        cases.append((link, case))
    if not cases:
        raise HTTPException(409, "套件没有可执行的启用用例，已阻断")
    return cases
