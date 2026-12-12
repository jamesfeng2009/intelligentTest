"""P2-01：确定性业务场景生成、OpenAPI 事实校验与可复现评测。

该模块的默认 generator 是 ``mock-rule-v1``，不是真实 LLM。它使用固定需求
模板和检索证据生成“登录 → 创建 → 查询 → 更新”链路；真实模型适配器可复用
``validate_scenario``，但不能绕过相同的事实与依赖校验。

铁律：
- OpenAPI 是接口/字段事实来源；PRD/历史知识不能创造接口。
- 有路径/响应字段但缺少明确依据的预期只能 unconfirmed，不能高置信度放行。
- issue 未解决的场景只能 draft/needs_confirmation，导入也不能变成 enabled。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from web import api_specs

ROOT = Path(__file__).resolve().parents[1]
DATASET_PATH = ROOT / "eval" / "p2_scenario_dataset.json"
PROMPT_VERSION = "scenario-v1"
MODEL = "mock-rule-v1"
MODEL_KIND = "mock"
BLOCKING_CODES = {
    "hallucination_endpoint", "hallucination_field", "dependency_cycle",
    "dependency_unknown", "dependency_forward", "missing_producer",
    "invalid_step", "knowledge_conflict", "missing_prd", "unconfirmed_expectation",
}
VARIABLE_RE = re.compile(r"\{\{\s*([A-Za-z_][\w.]*)\s*\}\}")


class ScenarioValidationError(ValueError):
    pass


def stable_hash(value: Any) -> str:
    raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_dataset() -> dict:
    return json.loads(DATASET_PATH.read_text(encoding="utf-8"))


def spec_facts(spec: dict) -> dict:
    """提取 method/path、请求字段、路径参数和带 $ref 解析的响应字段。"""
    endpoints = api_specs.normalize_endpoints(spec)
    by_id = {ep["endpoint_id"]: ep for ep in endpoints}
    response_fields: dict[str, set[str]] = {}
    response_fields_by_status: dict[str, dict[str, set[str]]] = {}
    request_fields: dict[str, set[str]] = {}
    schema_cache: dict[int, set[str]] = {}

    def resolve(node: Any) -> dict:
        seen = 0
        while isinstance(node, dict) and "$ref" in node and seen < 12:
            ref = str(node["$ref"])
            if not ref.startswith("#/"):
                return {}
            cur: Any = spec
            for part in ref[2:].split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                if not isinstance(cur, dict) or part not in cur:
                    return {}
                cur = cur[part]
            node = cur
            seen += 1
        return node if isinstance(node, dict) else {}

    def fields(schema: Any, seen_refs: frozenset[str] = frozenset()) -> set[str]:
        if isinstance(schema, dict) and "$ref" in schema:
            ref = str(schema["$ref"])
            if ref in seen_refs:
                return set()
            seen_refs = seen_refs | {ref}
        schema = resolve(schema)
        cache_key = id(schema)
        if cache_key in schema_cache:
            return set(schema_cache[cache_key])
        out = set((schema.get("properties") or {}).keys())
        if schema.get("type") == "array" or "items" in schema:
            out |= {f"$.{x}" for x in fields(schema.get("items") or {}, seen_refs)}
        schema_cache[cache_key] = set(out)
        return out

    for endpoint_id, ep in by_id.items():
        request_fields[endpoint_id] = set((ep.get("request_body") or {}).keys())
        operation = (spec.get("paths") or {}).get(ep["path"], {}).get(ep["method"].lower(), {})
        responses = operation.get("responses") or {}
        all_fields: set[str] = set()
        by_status: dict[str, set[str]] = {}
        for status, response in responses.items():
            response = resolve(response)
            content = response.get("content") or {}
            media = content.get("application/json") or next(iter(content.values()), {})
            media = resolve(media)
            status_fields = fields((media or {}).get("schema") or {})
            by_status[str(status)] = status_fields
            all_fields |= status_fields
        response_fields[endpoint_id] = all_fields
        response_fields_by_status[endpoint_id] = by_status
    return {"endpoints": by_id, "request_fields": request_fields,
            "response_fields": response_fields,
            "response_fields_by_status": response_fields_by_status, "hash": stable_hash(spec)}


def _issue(code: str, message: str, *, node_id: str = "", field: str = "",
           severity: str = "blocking", source_refs: list[str] | None = None) -> dict:
    return {"code": code, "severity": severity, "message": message,
            "node_id": node_id, "field": field, "source_refs": source_refs or []}


def _walk_json_paths(value: Any, prefix: str = "$") -> set[str]:
    """返回请求/响应示例中实际引用的字段路径；数组用 [] 标记。"""
    out: set[str] = set()
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}"
            out.add(path)
            out |= _walk_json_paths(child, path)
    elif isinstance(value, list):
        out |= _walk_json_paths(value[0] if value else {}, f"{prefix}[]")
    return out


def _referenced_variables(value: Any) -> set[str]:
    return set(VARIABLE_RE.findall(json.dumps(value, ensure_ascii=False, default=str)))


def validate_scenario(scenario: dict, facts: dict, retrieval: list[dict] | None = None,
                      *, require_prd: bool = True) -> list[dict]:
    issues: list[dict] = []
    nodes = scenario.get("nodes") or []
    ids = [str(n.get("id") or "") for n in nodes]
    if not nodes or any(not x for x in ids) or len(ids) != len(set(ids)):
        return [_issue("invalid_step", "场景至少需要一个具有唯一 id 的节点")]
    by_id = {str(n["id"]): n for n in nodes}
    endpoint_ids = set(facts["endpoints"])
    producers: dict[str, str] = {}
    external = set(scenario.get("external_variables") or [])
    declared_vars = set((scenario.get("variables") or {}).keys()) | external
    graph: dict[str, set[str]] = {}

    prd_hits = [r for r in (retrieval or []) if r.get("doc_type") == "prd"]
    if require_prd and not prd_hits:
        issues.append(_issue("missing_prd", "没有可追溯的 PRD 命中；不得静默补全业务预期",
                             source_refs=[]))

    for index, node in enumerate(nodes):
        nid = str(node["id"])
        endpoint_id = f"{str(node.get('method') or '').upper()} {node.get('path') or ''}"
        node["endpoint_id"] = endpoint_id
        if endpoint_id not in endpoint_ids:
            issues.append(_issue("hallucination_endpoint", f"接口不存在于所选 OpenAPI：{endpoint_id}",
                                 node_id=nid, field="path"))
        else:
            ep = facts["endpoints"][endpoint_id]
            # 路径参数必须存在于规格；替换后的具体路径在执行前再渲染。
            declared_paths = set((ep.get("params") or {}).get("path") or {})
            actual_path = str(node.get("path") or "")
            placeholders = set(re.findall(r"\{([A-Za-z_][\w]*)\}", actual_path))
            if placeholders - declared_paths:
                issues.append(_issue("hallucination_field",
                                     f"路径参数未在 OpenAPI 声明：{sorted(placeholders - declared_paths)}",
                                     node_id=nid, field="path"))
            body = node.get("body")
            if isinstance(body, dict):
                unknown = set(body) - facts["request_fields"].get(endpoint_id, set())
                if unknown:
                    issues.append(_issue("hallucination_field",
                                         f"请求字段不存在于 OpenAPI：{sorted(unknown)}",
                                         node_id=nid, field="body"))
            for assertion in node.get("assertions") or []:
                target = assertion.get("target")
                path = str(assertion.get("path") or "")
                unknown_field = False
                if target in ("body_json", "jsonpath_equals", "body_json_equals", "jsonpath_null"):
                    leaf = re.sub(r"\[.*?\]", "", path)
                    field = leaf[2:] if leaf.startswith("$.") else leaf
                    root = field.split(".", 1)[0]
                    expected_status = str(next((a.get("expected") for a in node.get("assertions") or []
                                                if a.get("target") == "status_code"), ""))
                    status_fields = facts.get("response_fields_by_status", {}).get(endpoint_id, {})
                    # 有明确预期状态时只查该响应；否则才使用全部已声明响应字段。
                    allowed = status_fields.get(expected_status, facts["response_fields"].get(endpoint_id, set()))
                    # allowed 同时保存扁平字段与数组子字段；对象嵌套按首段校验。
                    if allowed and root and root not in {x.split(".")[0] for x in allowed}:
                        issues.append(_issue("hallucination_field",
                                             f"响应字段不存在于 OpenAPI：{path}",
                                             node_id=nid, field=path))
                        unknown_field = True
                    elif not allowed and target != "body_json":
                        issues.append(_issue("unconfirmed_expectation",
                                             f"规格未声明响应 schema，断言待确认：{path}",
                                             node_id=nid, field=path))
                    elif float(assertion.get("confidence", 1.0)) < 0.75 or assertion.get("unconfirmed"):
                        issues.append(_issue("unconfirmed_expectation",
                                             f"断言缺少充分依据或置信度不足：{path}",
                                             node_id=nid, field=path,
                                             source_refs=assertion.get("source_refs") or []))
                if not unknown_field and not assertion.get("source_refs") and target == "body_json":
                    # 合法的字段存在性/名称/价格断言可由 PRD 或 OpenAPI 支持；
                    # 没有任何来源时不能静默视为高置信度业务预期。
                    if float(assertion.get("confidence", 1.0)) >= 0.75 and not assertion.get("spec_supported"):
                        issues.append(_issue("unconfirmed_expectation",
                                             f"断言没有 PRD/规格来源：{path}",
                                             node_id=nid, field=path))
        for extractor in node.get("extractors") or []:
            name = str(extractor.get("name") or "")
            if not name:
                issues.append(_issue("invalid_step", "提取器缺少变量名", node_id=nid))
                continue
            if name in producers and producers[name] != nid:
                issues.append(_issue("invalid_step", f"变量 {name} 被多个节点重复生产",
                                     node_id=nid, field=name))
            producers[name] = nid
        deps = node.get("depends_on") or []
        if not isinstance(deps, list):
            issues.append(_issue("invalid_step", "depends_on 必须是数组", node_id=nid))
            deps = []
        graph[nid] = {str(x) for x in deps}
        for dep in graph[nid]:
            if dep == nid:
                issues.append(_issue("dependency_cycle", f"节点 {nid} 自依赖", node_id=nid))
            elif dep not in by_id:
                issues.append(_issue("dependency_unknown", f"依赖节点不存在：{dep}", node_id=nid))
            elif ids.index(dep) >= index:
                issues.append(_issue("dependency_forward", f"依赖必须位于当前节点之前：{dep}",
                                     node_id=nid))
        # 变量来源必须是外部输入、前序节点提取或本节点之前的显式变量。
        embedded = json.dumps({k: node.get(k) for k in ("path", "path_params", "body", "params", "headers")},
                              ensure_ascii=False, default=str)
        for variable in _referenced_variables(embedded):
            if variable in declared_vars:
                continue
            producer = producers.get(variable)
            if producer is None:
                issues.append(_issue("missing_producer", f"变量 {variable} 没有来源",
                                     node_id=nid, field=variable))
            elif ids.index(producer) >= index:
                issues.append(_issue("dependency_forward",
                                     f"变量 {variable} 只能引用前序节点提取结果",
                                     node_id=nid, field=variable))

    # 用 DFS 再捕获跨节点环；前向引用不一定构成环。
    color: dict[str, int] = {}

    def visit(nid: str, stack: list[str]) -> None:
        if color.get(nid) == 2:
            return
        if color.get(nid) == 1:
            cycle = " → ".join(stack + [nid])
            issues.append(_issue("dependency_cycle", f"依赖图存在环：{cycle}", node_id=nid))
            return
        color[nid] = 1
        for dep in graph.get(nid, set()):
            if dep in graph:
                visit(dep, stack + [nid])
        color[nid] = 2

    for nid in ids:
        visit(nid, [])

    # 知识冲突：历史文本推荐的 method/path 若不在规格中，必须显式提示，不能照做。
    spec_methods: dict[str, set[str]] = {}
    for ep in facts["endpoints"].values():
        normalized = re.sub(r"\{[^}/]+\}", "{}", ep["path"])
        spec_methods.setdefault(normalized, set()).add(ep["method"])
    for hit in retrieval or []:
        text = str(hit.get("content") or hit.get("parent_content") or "")
        # 只在单个句子/列表项内判断，避免把“GET 详情；PUT 更新”这类正常
        # 多步骤历史用例误判成互相冲突。明确提出规格外方法才产生 issue。
        for clause in re.split(r"[\n；;。]|(?:\s+-\s+)", text):
            for method, path in re.findall(r"\b(GET|POST|PUT|PATCH|DELETE)\s+(/api/[\w/{}-]+)", clause, re.I):
                method = method.upper()
                normalized = re.sub(r"\{[^}/]+\}", "{}", path)
                if normalized in spec_methods and method not in spec_methods[normalized]:
                    actual_path = next(ep["path"] for ep in facts["endpoints"].values()
                                       if re.sub(r"\{[^}/]+\}", "{}", ep["path"]) == normalized)
                    actual_methods = sorted(spec_methods[normalized])
                    issues.append(_issue(
                        "knowledge_conflict",
                        f"历史知识建议 {method} {path}，但 OpenAPI 仅允许 {'/'.join(actual_methods)} {actual_path}",
                        source_refs=[str(hit.get("source") or hit.get("chunk_id") or "")]))
    # 同一知识命中只产生一次冲突；保留具体来源，避免评测重复计数。
    deduped: list[dict] = []
    seen: set[str] = set()
    for issue in issues:
        key = stable_hash(issue)
        if key not in seen:
            seen.add(key)
            deduped.append(issue)
    return deduped


def _base_scenario(dataset: dict) -> dict:
    prd_ref = "dataset:prd:product"
    case_ref = "dataset:cases:product"
    defect_ref = "dataset:defects:price"
    return {
        "requirement_id": dataset.get("requirement_id", "REQ-PRODUCT-001"),
        "name": "登录→创建→查询→更新商品",
        "confidence": 0.96,
        "external_variables": ["username", "password"],
        "variables": {},
        "source_refs": [prd_ref, case_ref],
        "nodes": [
            {"id": "login", "name": "登录并提取 token", "method": "POST",
             "path": "/api/v1/login", "depends_on": [],
             "body": {"username": "{{username}}", "password": "{{password}}"},
             "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200,
                             "spec_supported": True, "source_refs": ["OpenAPI:POST /api/v1/login"]},
                            {"target": "body_json", "path": "$.token", "comparator": "exists",
                             "expected": None, "spec_supported": True,
                             "source_refs": ["OpenAPI:LoginResponse.token"]}],
             "extractors": [{"name": "token", "from": "body", "path": "$.token"}]},
            {"id": "create-product", "name": "创建商品并提取 ID", "method": "POST",
             "path": "/api/v1/products", "depends_on": ["login"],
             "headers": {"Authorization": "Bearer {{token}}"},
             "body": {"name": "p2-created", "price": 19.9},
             "assertions": [{"target": "status_code", "comparator": "equals", "expected": 201,
                             "spec_supported": True, "source_refs": ["OpenAPI:POST /api/v1/products"]},
                            {"target": "body_json", "path": "$.id", "comparator": "type_check",
                             "expected": "integer", "spec_supported": True,
                             "source_refs": ["OpenAPI:Product.id", case_ref]}],
             "extractors": [{"name": "product_id", "from": "body", "path": "$.id"}]},
            {"id": "query-product", "name": "查询刚创建的商品", "method": "GET",
             "path": "/api/v1/products/{product_id}", "depends_on": ["create-product"],
             "path_params": {"product_id": "{{product_id}}"},
             "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200,
                             "spec_supported": True, "source_refs": ["OpenAPI:GET product"]},
                            {"target": "body_json", "path": "$.name", "comparator": "equals",
                             "expected": "p2-created", "spec_supported": True,
                             "source_refs": [prd_ref, case_ref]}],
             "extractors": []},
            {"id": "update-product", "name": "更新商品并复查价格", "method": "PUT",
             "path": "/api/v1/products/{product_id}", "depends_on": ["query-product"],
             "path_params": {"product_id": "{{product_id}}"},
             "body": {"name": "p2-updated", "price": 29.9},
             "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200,
                             "spec_supported": True, "source_refs": ["OpenAPI:PUT product"]},
                            {"target": "body_json", "path": "$.name", "comparator": "equals",
                             "expected": "p2-updated", "spec_supported": True,
                             "source_refs": [prd_ref]},
                            {"target": "body_json", "path": "$.price", "comparator": "equals",
                             "expected": 29.9, "spec_supported": True,
                             "source_refs": [defect_ref]}],
             "extractors": []},
        ],
    }


def _mutate(scenario: dict, mutations: list[dict]) -> None:
    by_id = {n["id"]: n for n in scenario["nodes"]}
    for mutation in mutations:
        node = by_id[mutation["node_id"]]
        if "field" in mutation:
            node[mutation["field"]] = copy.deepcopy(mutation.get("value"))
        if mutation.get("add_assertions"):
            node.setdefault("assertions", []).extend(copy.deepcopy(mutation["add_assertions"]))
        if mutation.get("add_extractors"):
            node.setdefault("extractors", []).extend(copy.deepcopy(mutation["add_extractors"]))


def _retrieval_for_sample(db, project_id: int, sample: dict, dataset: dict) -> list[dict]:
    """直接读取本项目已入库的固定知识，并执行真实项目级检索。

    数据集评测前由 verify 脚本把知识写入 KnowledgeDoc/Chunk；这里同时返回
    检索命中和文档版本。缺失 PRD 通过排除 doc_type 模拟“没有召回”，但不会
    删除其他项目的文档。
    """
    from knowledge.retriever import retrieve

    requirement = sample.get("requirement") or dataset["requirement"]
    excluded = set(sample.get("exclude_doc_types") or [])
    doc_types = [x for x in ("prd", "api", "cases", "defects", "checklist") if x not in excluded]
    hits = retrieve(db, project_id, requirement, top_k=12, doc_types=doc_types)
    # 短数据集在 TF-IDF 下可能因 query 不含某些词而漏召回；评测要求五类来源
    # 均可追溯，因此补入同项目固定文档的父块作为“结构化范围召回”，并明确
    # match_reason=project_doc_type，不伪装成语义相似度命中。
    from web import models as m
    docs = db.query(m.KnowledgeDoc).filter_by(project_id=project_id, status="ready").all()
    doc_map = {d.id: d for d in docs}

    def find_doc(hit: dict):
        doc = doc_map.get(hit.get("doc_id"))
        if doc is None and hit.get("chunk_id"):
            chunk = db.get(m.KnowledgeChunk, int(hit["chunk_id"]))
            if chunk is not None:
                doc = doc_map.get(chunk.doc_id)
        return doc

    def visible(doc) -> bool:
        if doc is None:
            return True  # 非数据集的项目自有知识仍可参与检索。
        if doc.doc_type in excluded or doc.doc_type not in doc_types:
            return False
        sample_scope = (doc.meta or {}).get("dataset_sample") or "*"
        return sample_scope in ("*", sample.get("id"))

    hits = [h for h in hits if visible(find_doc(h))]
    for doc in docs:
        if not visible(doc) or not (doc.meta or {}).get("dataset"):
            continue
        if any(find_doc(h) and find_doc(h).id == doc.id for h in hits):
            continue
        parent = db.query(m.KnowledgeChunk).filter_by(doc_id=doc.id, is_parent=True).first()
        if parent is not None:
            hits.append({"chunk_id": parent.id, "doc_id": doc.id, "content": parent.content,
                         "parent_content": parent.content, "score": 0.0,
                         "source": parent.source, "doc_type": doc.doc_type,
                         "match_reason": "project_doc_type"})
    for hit in hits:
        doc = find_doc(hit)
        if doc is not None:
            hit["doc_id"] = doc.id
            hit["name"] = doc.name
            hit["version"] = (doc.meta or {}).get("version", "")
            hit["source_ref"] = f"knowledge:{doc.id}:{hit.get('chunk_id')}"
    return hits


def generate_sample(db, project_id: int, sample: dict, dataset: dict, facts: dict,
                    *, require_prd: bool = True) -> tuple[dict, list[dict], list[dict]]:
    scenario = _base_scenario(dataset)
    scenario["sample_id"] = sample["id"]
    _mutate(scenario, sample.get("mutations") or [])
    retrieval = _retrieval_for_sample(db, project_id, sample, dataset)
    issues = validate_scenario(scenario, facts, retrieval, require_prd=require_prd)
    # 知识冲突样本的额外知识只用于构造固定反例；同样必须限定当前项目。
    valid = not any(i["severity"] == "blocking" for i in issues)
    scenario["validation"] = {"valid": valid, "issue_codes": sorted({i["code"] for i in issues}),
                              "graph": {"nodes": [n["id"] for n in scenario["nodes"]],
                                        "edges": [{"from": d, "to": n["id"]}
                                                  for n in scenario["nodes"] for d in n.get("depends_on") or []]}}
    scenario["sources"] = [{"doc_type": h.get("doc_type"), "doc_id": h.get("doc_id"),
                            "chunk_id": h.get("chunk_id"), "version": h.get("version", ""),
                            "source": h.get("source", ""), "source_ref": h.get("source_ref", "")}
                           for h in retrieval]
    return scenario, issues, retrieval


def scenario_to_steps(scenario: dict) -> list[dict]:
    if scenario["validation"]["valid"] is not True:
        raise ScenarioValidationError("存在未解决 issue，不能转换为可启用用例")
    steps = []
    for node in scenario["nodes"]:
        path = node["path"]
        # OpenAPI: {product_id}；api_flow: {{product_id}}。路径变量不能同时
        # 作为 query 参数发送，因此 params 只保留 query/header。
        for key in (node.get("path_params") or {}):
            path = path.replace("{" + key + "}", "{{" + key + "}}")
        step = {"type": "request", "name": node["name"], "method": node["method"],
                "path": path, "params": {"query": node.get("query") or {},
                                         "header": node.get("headers") or {}},
                "headers": node.get("headers") or {}, "body": node.get("body"),
                "assertions": copy.deepcopy(node.get("assertions") or []),
                "extractors": copy.deepcopy(node.get("extractors") or []),
                "depends_on": list(node.get("depends_on") or []),
                "scenario_node_id": node["id"], "timeout": 15}
        # 校验器/报告只需要执行字段；来源放在 assertion.source_refs 之外的 scenario source。
        # 保留 confidence/source_refs/spec_supported：它们是重新校验所需的
        # 非敏感来源元数据，api_flow 断言执行器会忽略未知键。
        steps.append(step)
    return steps


def knowledge_snapshot(db, project_id: int) -> tuple[str, list[dict]]:
    from web import models as m
    docs = db.query(m.KnowledgeDoc).filter_by(project_id=project_id).order_by(m.KnowledgeDoc.id).all()
    rows = []
    for doc in docs:
        if not (doc.meta or {}).get("dataset"):
            continue
        chunks = db.query(m.KnowledgeChunk).filter_by(doc_id=doc.id, is_parent=True).order_by(m.KnowledgeChunk.id).all()
        rows.append({"doc_id": doc.id, "name": doc.name, "doc_type": doc.doc_type,
                     "version": (doc.meta or {}).get("version", ""),
                     "chunks": [{"chunk_id": c.id, "content_hash": stable_hash(c.content)} for c in chunks]})
    return stable_hash(rows), rows
