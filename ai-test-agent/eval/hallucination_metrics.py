"""四期 A1「用例幻觉率」三个可复算纯函数指标。

设计铁律：
- 纯函数、零外部依赖（仅标准库 re/unicodedata），不依赖 DB / 网络 / LLM。
- 输入形状宽松（字符串 / list / dict），输出确定性 dict，可被单测与 CI 复算。
- 三个指标：
  1) cr_consistency      —— CR（同一需求两次生成）核心断言一致率（Jaccard）
  2) assertion_trace_rate—— 断言可溯源率（断言带有效 source_ref 且 KB 命中）
  3) api_reference_reality—— API 用例引用真实 OpenAPI 的比例（path 参数归一）
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable

# 同义词归一表：核心断言里等价的"期望"表述（保守，仅收录无歧义等价词，避免放水）
_SYNONYM_RULES = (
    # 中文"预期/期望"统一到 expected
    (re.compile(r"预期|期望"), " expected "),
    # 独立的 expect / expects（不含 expected）统一到 expected
    (re.compile(r"\bexpect(?:s)?(?!ed)\b"), " expected "),
    # 测试断言语境下 "should X" == "expected X"（仅句首/独立 should）
    (re.compile(r"\bshould\b"), " expected "),
)

# 分句/拆条用的分隔符：换行、中英文分号、项目符号
_CLAUSE_SPLIT = re.compile(r"[\n；;]|[•·▪◦]|^\s*[-*]\s+", re.MULTILINE)

# 动态后缀噪声：括号/方括号里的运行时标记（ts/timestamp/request-id/trace-id/uuid 等）
# 例："expected status 201 (ts=2026-09-18T10:00:00Z)" → "expected status 201"
_DYNAMIC_NOISE = re.compile(
    r"[\(\[]\s*(?:"
    r"ts|timestamp|time|at|when|"
    r"request[-_]?id|x[-_]?request[-_]?id|request|req[-_]?id|req|"
    r"trace[-_]?id|trace|span[-_]?id|span|correlation[-_]?id|"
    r"uuid|run[-_]?id|run|seq|attempt|key|token"
    r")\s*[:=][^\)\]]*[\)\]]",
    re.IGNORECASE,
)
# 独立的 ISO8601 时间戳 / epoch 毫秒 / 随机 hex id（运行时注入，非断言语义）
_ISO_TS = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(?:\.\d+)?)?(?:z|[+-]\d{2}:?\d{2})?\b",
    re.IGNORECASE,
)
_EPOCH_MS = re.compile(r"\b\d{13}\b")
_RUN_HEX = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)


def _strip_dynamic_noise(t: str) -> str:
    """去掉运行时动态后缀（时间戳/请求ID/run id）——这些不是核心断言语义。"""
    t = _DYNAMIC_NOISE.sub(" ", t)
    t = _ISO_TS.sub(" ", t)
    t = _EPOCH_MS.sub(" ", t)
    t = _RUN_HEX.sub(" ", t)
    return t


def _normalize_numbers(t: str) -> str:
    """数值归一：8.0 / 8.00 / 8.0s → 8 / 8 / 8s（整数语义不变）；8.50 → 8.5。

    理由：两次生成可能写成 "timeout 5" 与 "timeout 5.0"，核心断言值相同，
    仅浮点渲染差异。不做单位换算、不做大小比较，避免改变断言语义。
    """
    # 整数浮点渲染：5.0 / 8.00 / 5.0s -> 5 / 8 / 5s（小数位全是 0）
    t = re.sub(r"\b(\d+)\.0+(?=\D|$)", r"\1", t)
    # 非整数去尾随 0：8.50 -> 8.5
    t = re.sub(r"\b(\d+\.\d*[1-9])0+(?=\D|$)", r"\1", t)
    return t

# 已规范化的路径参数段：{id}、{orderId} 等
_PARAM_PLACEHOLDER = re.compile(r"^\{.+\}$")
# 纯数字 id
_DIGIT_ID = re.compile(r"^\d+$")
# Mongo ObjectId / hex 24 位
_HEX24_ID = re.compile(r"^[0-9a-fA-F]{24}$")
# UUID
_UUID_ID = re.compile(
    r"^[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}$"
)

# 断言字典里可能承载"断言文本"的 key（按优先级）
_ASSERTION_TEXT_KEYS = ("assertion", "text", "expr", "value", "expected", "statement", "desc")


def _norm_text(s: str) -> str:
    """Unicode 归一 + 小写 + 折叠空白。"""
    s = unicodedata.normalize("NFKC", s).lower()
    return " ".join(s.split())


def normalize_assertion(s: str) -> str:
    """核心断言规范化：小写、去空白、同义词归一（expected==expect==should==预期）、
    数值归一（8.0→8）、去运行时动态后缀（时间戳/请求ID）。

    口径立场：对齐"核心断言语义"而非放水——只消除同一语义的渲染差异
    （大小写/空白/同义词/浮点渲染/运行时噪声），不做大小比较、不删断言值。
    """
    t = _norm_text(str(s))
    t = _strip_dynamic_noise(t)
    for pat, repl in _SYNONYM_RULES:
        t = pat.sub(repl, t)
    t = _normalize_numbers(t)
    t = " ".join(t.split())
    return t.strip(" .。，,")


def _extract_clauses(gen: Any) -> list[str]:
    """从单次生成结果里抽出核心断言原文（未规范化）。

    支持：str（按换行/分号拆条）、list/tuple（每项一条断言）、
    list[dict]（按 _ASSERTION_TEXT_KEYS 取断言文本）。
    """
    clauses: list[str] = []
    if gen is None:
        return clauses
    if isinstance(gen, str):
        for piece in _CLAUSE_SPLIT.split(gen):
            piece = piece.strip().lstrip("-*•·").strip()
            if piece:
                clauses.append(piece)
        return clauses
    if isinstance(gen, (list, tuple)):
        for item in gen:
            clauses.extend(_extract_clauses(item))
        return clauses
    if isinstance(gen, dict):
        for key in _ASSERTION_TEXT_KEYS:
            val = gen.get(key)
            if isinstance(val, str) and val.strip():
                clauses.append(val)
                break
        return clauses
    # 其它类型退化为字符串
    clauses.append(str(gen))
    return clauses


def cr_consistency(req: Any, gen_a: Any, gen_b: Any) -> dict:
    """同一需求两次生成的核心断言一致率（CR）。

    req 仅作上下文（当前实现不参与计算，保留入参以便将来按需求加权）。
    各自核心断言规范化后算集合 Jaccard 重合率。

    返回 {"n_a","n_b","overlap","cr"}，cr ∈ [0,1]；两边都为空时 cr=1.0。
    """
    a_raw = _extract_clauses(gen_a)
    b_raw = _extract_clauses(gen_b)
    a = {normalize_assertion(c) for c in a_raw if normalize_assertion(c)}
    b = {normalize_assertion(c) for c in b_raw if normalize_assertion(c)}
    overlap = len(a & b)
    union = len(a | b)
    cr = 1.0 if union == 0 else overlap / union
    return {"n_a": len(a), "n_b": len(b), "overlap": overlap, "cr": round(cr, 4)}


def _ref_of(assertion: Any) -> str | None:
    """取出单条断言的 source_ref（无则返回 None）。"""
    if isinstance(assertion, dict):
        for key in ("source_ref", "source", "ref", "kb_ref", "evidence_id"):
            val = assertion.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return None
    # 纯字符串断言：没有 source_ref 字段，视为不可溯源
    return None


def assertion_trace_rate(assertions: Iterable[Any], kb_hits: Iterable[str] | None) -> dict:
    """断言可溯源率。

    - 正常模式（kb_hits 非 None）：断言带 source_ref 且该 ref 在 KB 命中集合中，才算可溯源。
    - 降级模式（kb_hits is None，即检索不可用/无 KB）：有 source_ref 字段即计为可溯源候选，
      结果里 degraded=True，不报错。

    返回 {"total","traced","rate","degraded"}，rate ∈ [0,1]。
    """
    rows = list(assertions or [])
    total = len(rows)
    degraded = kb_hits is None
    hits: set[str] = set(kb_hits) if kb_hits else set()

    traced = 0
    for row in rows:
        ref = _ref_of(row)
        if not ref:
            continue
        if degraded or ref in hits:
            traced += 1

    rate = 1.0 if total == 0 else traced / total
    return {"total": total, "traced": traced, "rate": round(rate, 4), "degraded": degraded}


def _norm_path(path: str) -> str:
    """OpenAPI path 参数归一：/products/123 → /products/{id}。

    规则：去掉 query/fragment；已是 {xxx} 占位符的段保留；纯数字、UUID、24 位 hex
    的段归一为 {id}；其余静态段（products/login）原样保留，避免误归一。
    """
    p = str(path or "").split("?")[0].split("#")[0]
    segs = [s for s in p.split("/")]
    out: list[str] = []
    for seg in segs:
        seg = seg.strip()
        if seg == "":
            out.append(seg)
            continue
        if _PARAM_PLACEHOLDER.match(seg):
            out.append(seg)
        elif _DIGIT_ID.match(seg) or _HEX24_ID.match(seg) or _UUID_ID.match(seg):
            out.append("{id}")
        else:
            out.append(seg)
    return "/".join(out)


def _norm_endpoint(ep: Any) -> tuple[str, str] | None:
    """把一条 endpoint 引用归一为 (METHOD_UPPER, normalized_path)。

    接受 (method, path) 二元组，或 {"method","path"} 字典。
    """
    method: str | None = None
    path: str | None = None
    if isinstance(ep, dict):
        method = ep.get("method") or ep.get("METHOD")
        path = ep.get("path") or ep.get("url") or ep.get("endpoint")
    elif isinstance(ep, (list, tuple)) and len(ep) >= 2:
        method, path = ep[0], ep[1]
    if method is None or path is None:
        return None
    return (str(method).strip().upper(), _norm_path(str(path)))


def api_reference_reality(
    endpoint_refs: Iterable[Any],
    openapi_paths: Iterable[Any],
) -> dict:
    """API 用例 (method, path) 在真实 OpenAPI 集合中存在的比例。

    openapi_paths 为真实接口集合，接受 (method, path) 二元组或 dict，内部同样做参数归一。
    返回 {"total","real","rate","hallucinated"}，rate ∈ [0,1]。
    """
    real_set = {ep for ep in (_norm_endpoint(o) for o in (openapi_paths or [])) if ep}

    checked: list[tuple[str, str]] = []
    real = 0
    hallucinated: list[dict] = []
    for ref in endpoint_refs or []:
        norm = _norm_endpoint(ref)
        if norm is None:
            continue
        checked.append(norm)
        if norm in real_set:
            real += 1
        else:
            hallucinated.append({"method": norm[0], "path": norm[1]})

    total = len(checked)
    rate = 1.0 if total == 0 else real / total
    return {
        "total": total,
        "real": real,
        "rate": round(rate, 4),
        "hallucinated": hallucinated,
    }
