"""缺陷库写回（组织级）—— 把确认的「真 Bug」沉淀为缺陷知识。

四期 4c-C2「用例自愈闭环」的写回端：
- Verifier 六分类中判为「真实Bug-*」的失败，确认后调用本模块写回缺陷库
  （KnowledgeDoc(doc_type="defects") + KnowledgeChunk），供后续 RAG 检索、
  回归去重、缺陷趋势分析。

设计约束（对齐硬约束）：
- SQLite / PG 双兼容：只走传入的 SQLAlchemy Session，不写方言 SQL；
- 纯函数收敛：本模块不持有连接，db 由 web 层注入；
- 静默降级：DB 不可用 / 缺 embedder / 任何异常都不抛，返回带 degraded 提示的 dict，
  绝不让写回失败阻断主流程（自愈闭环的其余环节仍可用）；
- LLM 输出只作文本存储，绝不执行（chunk.content 仅为文本）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any


def _now() -> datetime:
    return datetime.now()


def add_failure_entry(
    db: Any,
    project_id: int,
    run_id: int = 0,
    classification: str = "",
    details: dict | None = None,
    name: str | None = None,
    source: str = "",
    embedder: Any = None,
) -> dict:
    """把一条确认的真 Bug 写回缺陷库（KnowledgeDoc + KnowledgeChunk）。

    参数（前 5 个位置参数对齐 web/routers/rootcause.py 既有调用约定）：
        db:             SQLAlchemy Session（web 层注入；传 None / 坏 session 时静默降级）
        project_id:     归属项目
        run_id:         触发本次缺陷的运行记录 id（可 0）
        classification: 失败分类（如「真实Bug-断言失败」/ 根因分类）
        details:        缺陷正文 dict，常见键：root_cause / fix_suggestion /
                        failure_ref / expected / actual / confirmed_by / case_name
        name:           缺陷条目名（缺省按 classification 自动生成）
        source:         来源标记（如 "selfheal" / "rootcause"）
        embedder:       可选向量化器（.embed([text]) -> [[float]]）；缺省或失败时向量为空，
                        不影响正文落库（向量仅用于检索召回增强，可后补）。

    返回 dict：
        {"ok": bool, "degraded": bool, "doc_id": int|None, "chunk_id": int|None,
         "message": str}
    """
    details = details or {}

    # ---- 组装正文（纯文本，永不执行）----
    case_name = details.get("case_name") or details.get("failure_ref") or ""
    title = (name or f"[缺陷] {classification or '未分类'} {case_name}".strip())[:200]
    body_lines = [
        f"分类: {classification or '未分类'}",
        f"运行: run_id={run_id}",
    ]
    if case_name:
        body_lines.append(f"失败用例: {case_name}")
    for key, label in (("expected", "预期"), ("actual", "实际"),
                       ("root_cause", "根因"), ("fix_suggestion", "修复建议"),
                       ("failure_ref", "失败定位"), ("confirmed_by", "确认人")):
        val = details.get(key)
        if val:
            body_lines.append(f"{label}: {str(val)[:1500]}")
    content = "\n".join(body_lines)

    # ---- 向量化（可选，失败不阻断）----
    vector: list[float] = []
    if embedder is not None:
        try:
            vecs = embedder.embed([content])
            if vecs and isinstance(vecs[0], list):
                vector = [float(x) for x in vecs[0]]
        except Exception:  # noqa: BLE001  embedder 不可用/维度错 → 空向量，正文仍落库
            vector = []

    # ---- 落库（任何异常都静默降级）----
    try:
        if db is None:
            raise ValueError("db session 为 None")
        # 延迟导入：避免 knowledge 包在 import 期强依赖 web.models，保持模块可独立导入
        from web import models as m  # noqa: WPS433

        doc = m.KnowledgeDoc(
            project_id=int(project_id or 0),
            doc_type="defects",
            name=title,
            status="ready",
            chunk_count=1,
            meta={
                "classification": classification,
                "run_id": run_id,
                "source": source or "selfheal",
                "written_at": _now().isoformat(),
                **{k: v for k, v in details.items()
                   if k in ("failure_ref", "confirmed_by", "case_name")},
            },
        )
        db.add(doc)
        db.flush()  # 拿到 doc.id
        chunk = m.KnowledgeChunk(
            doc_id=doc.id,
            seq=0,
            content=content,
            vector=vector,
            source=source or "selfheal",
            doc_type="defects",
        )
        db.add(chunk)
        db.flush()
        return {
            "ok": True, "degraded": False,
            "doc_id": doc.id, "chunk_id": chunk.id,
            "message": f"缺陷已写回缺陷库 doc#{doc.id} chunk#{chunk.id}",
        }
    except Exception as e:  # noqa: BLE001  DB 不可用 / 表缺失 / 外键错 → 静默降级
        try:
            db.rollback()  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            pass
        return {
            "ok": False, "degraded": True,
            "doc_id": None, "chunk_id": None,
            "message": f"缺陷写回降级（未入库）：{type(e).__name__}: {e}",
        }
