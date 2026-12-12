"""OpenAPI 规范化、安全拉取与 AI 用例到 api_flow 的确定性转换。"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import socket
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import yaml

MAX_SPEC_BYTES = 5 * 1024 * 1024
_HTTP_METHODS = {"get", "post", "put", "delete", "patch", "head", "options"}


class SpecValidationError(ValueError):
    pass


class SpecFetchError(ValueError):
    pass


def content_hash(document: dict | str) -> str:
    raw = document if isinstance(document, str) else json.dumps(document, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_spec(raw: str | bytes | dict) -> tuple[dict, list[str]]:
    warnings: list[str] = []
    if isinstance(raw, dict):
        doc = raw
    else:
        if isinstance(raw, bytes):
            if len(raw) > MAX_SPEC_BYTES:
                raise SpecValidationError(f"规格超过 {MAX_SPEC_BYTES // 1024 // 1024}MB 限制")
            raw = raw.decode("utf-8", errors="replace")
        if len(raw.encode("utf-8")) > MAX_SPEC_BYTES:
            raise SpecValidationError(f"规格超过 {MAX_SPEC_BYTES // 1024 // 1024}MB 限制")
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError:
            try:
                doc = yaml.safe_load(raw)
            except yaml.YAMLError as exc:
                raise SpecValidationError(f"OpenAPI JSON/YAML 解析失败: {exc}") from exc
    if not isinstance(doc, dict):
        raise SpecValidationError("OpenAPI 根节点必须是对象")
    paths = doc.get("paths")
    if not isinstance(paths, dict) or not paths:
        raise SpecValidationError("OpenAPI 缺少非空 paths")
    version = str(doc.get("openapi") or doc.get("swagger") or "")
    if not version:
        warnings.append("未识别 openapi/swagger 版本，将按通用结构解析")
    if not any(isinstance(v, dict) and any(m in _HTTP_METHODS for m in v) for v in paths.values()):
        raise SpecValidationError("paths 中没有可识别的 HTTP 接口")
    return doc, warnings


def _resolve_ref(doc: dict, value: Any) -> Any:
    seen = 0
    while isinstance(value, dict) and "$ref" in value and seen < 8:
        ref = str(value["$ref"])
        if not ref.startswith("#/"):
            break
        node: Any = doc
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(node, dict) or part not in node:
                return {}
            node = node[part]
        value = node
        seen += 1
    return value


def _schema_example(schema: dict | None) -> Any:
    if not isinstance(schema, dict):
        return {}
    schema = _resolve_ref({}, schema) if "$ref" in schema else schema
    if "example" in schema:
        return schema["example"]
    if "default" in schema:
        return schema["default"]
    if "enum" in schema and schema["enum"]:
        return schema["enum"][0]
    if schema.get("type") == "object" or "properties" in schema:
        out = {}
        required = set(schema.get("required") or [])
        for key, prop in (schema.get("properties") or {}).items():
            if key in required or len(out) < 4:
                out[key] = _schema_example(prop)
        return out
    if schema.get("type") == "array":
        return [_schema_example(schema.get("items") or {})]
    if schema.get("type") == "integer":
        return 1
    if schema.get("type") == "number":
        return 1.0
    if schema.get("type") == "boolean":
        return True
    return "test"


def normalize_endpoints(doc: dict, selected_ids: list[str] | None = None) -> list[dict]:
    """返回稳定的 endpoint_id/method/path/params，供 Agent 与资产绑定。"""
    selected = set(selected_ids or [])
    global_params = doc.get("parameters") or {}
    out: list[dict] = []
    base_path = str(doc.get("basePath") or "").rstrip("/") if str(doc.get("swagger") or "").startswith("2.") else ""
    for raw_path, item in (doc.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        path = base_path + raw_path if base_path and not raw_path.startswith(base_path + "/") and raw_path != base_path else raw_path
        common = item.get("parameters") or []
        for method, operation in item.items():
            if method.lower() not in _HTTP_METHODS or not isinstance(operation, dict):
                continue
            endpoint_id = f"{method.upper()} {path}"
            if selected and endpoint_id not in selected and f"{method.upper()} {path}" not in selected:
                continue
            params: dict[str, Any] = {"path": {}, "query": {}, "header": {}, "body": {}}
            body: Any = {}
            parameters = list(common) + list(operation.get("parameters") or [])
            for param in parameters:
                param = _resolve_ref(doc, param)
                if not isinstance(param, dict):
                    continue
                name = param.get("name")
                location = param.get("in")
                if location == "body" and name:
                    schema = _resolve_ref(doc, param.get("schema") or {})
                    if param.get("example") is not None:
                        body = param["example"]
                    else:
                        body = _schema_example(schema)
                    continue
                if not name or location not in ("path", "query", "header"):
                    continue
                schema = _resolve_ref(doc, param.get("schema") or {})
                params[location][name] = param.get("example", _schema_example(schema))
            request_body = _resolve_ref(doc, operation.get("requestBody") or {})
            content = request_body.get("content") if isinstance(request_body, dict) else None
            if isinstance(content, dict):
                media = content.get("application/json") or content.get("application/*+json") or next(iter(content.values()), {})
                media = _resolve_ref(doc, media) if isinstance(media, dict) else {}
                schema = _resolve_ref(doc, media.get("schema") or {})
                body = media["example"] if "example" in media else _schema_example(schema)
            out.append({
                "endpoint_id": endpoint_id,
                "method": method.upper(),
                "path": path,
                "summary": operation.get("summary") or operation.get("operationId") or "",
                "tags": operation.get("tags") or [],
                "params": params,
                "request_body": body,
                "security": operation.get("security", doc.get("security", [])),
            })
    return out


def ensure_public_http_url(url: str) -> None:
    """阻止 file/gopher、内网 IP、localhost 和云元数据地址。"""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise SpecFetchError("OpenAPI URL 仅支持 http/https")
    host = parsed.hostname.lower()
    if host in ("localhost", "localhost.localdomain", "metadata.google.internal"):
        raise SpecFetchError("不允许拉取本机或云元数据地址")
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise SpecFetchError(f"无法解析 OpenAPI URL 主机: {host}") from exc
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if address.is_private or address.is_loopback or address.is_link_local or address.is_reserved or address.is_multicast:
            raise SpecFetchError("不允许从内网、本机或保留地址拉取 OpenAPI")


def fetch_spec(url: str, opener=None) -> tuple[dict, str]:
    """拉取并解析规格；opener 仅用于测试注入，生产默认 requests.get。

    opener 签名与 requests.get 兼容；SSRF DNS/IP 校验和大小限制始终执行。
    """
    import requests

    get = opener or requests.get
    current = url
    for _ in range(4):
        ensure_public_http_url(current)
        try:
            resp = get(current, timeout=10, allow_redirects=False, stream=True,
                       headers={"Accept": "application/json, application/yaml, text/yaml"})
        except Exception as exc:  # opener 测试异常也统一为可读抓取错误
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise SpecFetchError(f"OpenAPI URL 请求失败: {type(exc).__name__}") from exc
        if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
            from urllib.parse import urljoin
            current = urljoin(current, resp.headers["Location"])
            resp.close()
            continue
        if resp.status_code != 200:
            raise SpecFetchError(f"OpenAPI URL 返回 HTTP {resp.status_code}")
        length = int(resp.headers.get("Content-Length") or 0)
        if length > MAX_SPEC_BYTES:
            raise SpecFetchError("OpenAPI 响应超过 5MB 限制")
        chunks = []
        size = 0
        for chunk in resp.iter_content(65536):
            size += len(chunk)
            if size > MAX_SPEC_BYTES:
                raise SpecFetchError("OpenAPI 响应超过 5MB 限制")
            chunks.append(chunk)
        raw = b"".join(chunks)
        doc, _ = parse_spec(raw)
        return doc, current
    raise SpecFetchError("OpenAPI URL 重定向次数过多")


def _path_values(path: str, case: dict, endpoint: dict) -> tuple[str, dict, list[str]]:
    params = dict((endpoint.get("params") or {}).get("path") or {})
    raw_path_params = case.get("path_params") if isinstance(case.get("path_params"), dict) else {}
    raw_all_params = case.get("params") if isinstance(case.get("params"), dict) else {}
    ai_params = {**raw_all_params, **raw_path_params}
    for key in params:
        if key in ai_params:
            params[key] = ai_params[key]
    warnings: list[str] = []
    for key in list(params):
        # 路径标识不能用 OpenAPI 示例/猜测值冒充真实业务数据；由前置步骤/运行变量提供。
        if key not in ai_params:
            params[key] = "{{" + key + "}}"
            warnings.append(f"路径参数 {key} 需要前置提取或运行变量")
        path = path.replace("{" + key + "}", str(params[key]))
    return path, params, warnings


def convert_ai_case(case: dict, endpoint: dict, *, environment_id: int = 0,
                    auth_ref: int = 0, name: str | None = None) -> dict:
    """把 AI 用例转换为单 request + 断言/提取的 api_flow 用例。"""
    method = str(case.get("method") or endpoint["method"]).upper()
    if method != str(endpoint["method"]).upper():
        raise ValueError(f"AI method {method} 与 endpoint {endpoint['method']} 不匹配")
    path, path_params, path_warnings = _path_values(endpoint["path"], case, endpoint)
    ep_params = endpoint.get("params") or {}
    ai_params = case.get("params") if isinstance(case.get("params"), dict) else {}
    query = dict(ep_params.get("query") or {})
    query.update(case.get("query") or {})
    for key in query:
        if key in ai_params and key not in path_params:
            query[key] = ai_params[key]
    headers = dict(ep_params.get("header") or {})
    headers.update(case.get("headers") or {})
    body = case.get("body")
    if body is None:
        body = case.get("json")
    if body is None and method in ("POST", "PUT", "PATCH"):
        body = case.get("data")
    if body is None and method in ("POST", "PUT", "PATCH"):
        if isinstance(case.get("params"), dict):
            # AI 常用 params 表达请求体；空 dict 是“缺字段/空体”的明确负向意图，
            # 不得再回填 OpenAPI 的完整有效示例。
            path_keys = set((ep_params.get("path") or {}).keys()) | set(path_params)
            query_keys = set(query.keys())
            header_keys = set(headers.keys())
            body = {key: value for key, value in ai_params.items()
                    if key not in path_keys and key not in query_keys and key not in header_keys}
        else:
            body = endpoint.get("request_body") or {}
    if body is None:
        body = {}
    expected = case.get("expect_status") or case.get("expected_status") or 200
    try:
        expected = int(expected)
    except (TypeError, ValueError):
        expected = 200
    assertions = [{"target": "status_code", "comparator": "equals", "expected": expected}]
    for field in case.get("expect_fields") or []:
        if not isinstance(field, str) or not re.fullmatch(r"[A-Za-z0-9_.\[\]-]+", field):
            continue
        path_expr = "$." + field.lstrip("$.")
        assertions.append({"target": "body_json", "path": path_expr, "comparator": "exists"})
    extractors = list(case.get("extractors") or [])
    # 仅登录/令牌接口按明确字段提取；不会对所有响应猜测 token。
    if any(k in path.lower() for k in ("login", "auth/token", "signin")):
        token_field = case.get("token_field") or "token"
        extractors.append({"name": "token", "from": "body", "path": "$." + str(token_field).lstrip("$.")})
    request = {
        "id": f"req-{method.lower()}",
        "name": name or case.get("name") or f"{method} {path}",
        "type": "request",
        "method": method,
        "path": path,
        "headers": headers,
        "params": query,
        "body": body,
        "assertions": assertions,
        "extractors": extractors,
        "auth_ref": auth_ref,
        "timeout": case.get("timeout") or 15,
    }
    return {
        "name": name or case.get("name") or f"{method} {path}",
        "description": case.get("description") or case.get("scenario") or "",
        "endpoint_id": 0,  # 数据库数字 ID 由调用方绑定；spec endpoint key 存入 source。
        "environment_id": environment_id,
        "steps": [request],
        "variables": dict(case.get("variables") or {}),
        "status": "draft",
        "tags": [case.get("category") or "normal", "ai-generated"],
        "conversion": {
            "endpoint_key": f"{method} {endpoint['path']}",
            "path_params": path_params,
            "warnings": path_warnings,
            "requires_variables": [key for key, value in path_params.items() if "{{" in str(value)],
        },
    }


def spec_to_endpoint_rows(doc: dict, project_id: int) -> list[dict]:
    rows = []
    for ep in normalize_endpoints(doc):
        rows.append({
            "project_id": project_id,
            "name": ep.get("summary") or ep["endpoint_id"],
            "method": ep["method"],
            "path": ep["path"],
            "headers": (ep.get("params") or {}).get("header") or {},
            "query_params": (ep.get("params") or {}).get("query") or {},
            "request_body": ep.get("request_body") or {},
            "tags": ep.get("tags") or [],
            "source": "openapi",
        })
    return rows
