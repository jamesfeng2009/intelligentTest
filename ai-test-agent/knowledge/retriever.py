"""向量检索 + RAG（T41/T42）。

- vector_store：基于 knowledge_chunks 表的余弦召回（TF-IDF 向量直接落库，可复算）
- retriever：按 doc_type 过滤 + top_k 召回，返回带来源引用的分片
- rag_build_context：把召回内容组装为 LLM 上下文（供用例生成等 Agent 注入）
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from .chunking import tokenize


def retrieve(db: Session, project_id: int, question: str, top_k: int = 3,
             doc_types: list[str] | None = None, embedder=None) -> list[dict]:
    """召回（P2）：query 向量 → vectorstore（可插拔后端）命中子块 → 回 DB 取子块 + 父块全文。

    返回 [{chunk_id, content, parent_content, score, source, doc_type}]：
    - content：命中的子块内容
    - parent_content：所属父块全文（父子拆分下优先作为 LLM 上下文）
    """
    from knowledge.chunking import tokenize
    from knowledge.embeddings import TfidfEmbedder, create_embedder
    from knowledge.vectorstore import create_vectorstore
    from sqlalchemy import select

    from web.models import KnowledgeChunk, KnowledgeDoc

    embedder = embedder or create_embedder()
    if isinstance(embedder, TfidfEmbedder) and not embedder._fitted:
        # 词表尚未建立（知识库还没有入库文档）→ 无可检索内容；词表仅在入库时固化
        return []

    qvec = embedder.embed([question])[0]
    store = create_vectorstore(db)
    hits = store.query(qvec, top_k=top_k * 2, project_id=project_id, doc_types=doc_types)
    if not hits:
        return []
    hit_map = {h.chunk_id: h.score for h in hits}
    rows = db.execute(
        select(KnowledgeChunk.id, KnowledgeChunk.content, KnowledgeChunk.source,
               KnowledgeChunk.doc_type, KnowledgeChunk.parent_id)
        .where(KnowledgeChunk.id.in_(list(hit_map.keys())))
    ).all()
    parent_ids = {r[4] for r in rows if r[4] and r[4] > 0}
    parent_map: dict[int, str] = {}
    if parent_ids:
        for p in db.query(KnowledgeChunk.id, KnowledgeChunk.content).filter(KnowledgeChunk.id.in_(parent_ids)).all():
            parent_map[p[0]] = p[1]
    scored = []
    for cid, content, source, dtype, pid in rows:
        score = hit_map[cid]
        if score <= 0.05:      # 相关度阈值统一过滤（db/chroma 后端一致）
            continue
        scored.append({"chunk_id": cid, "content": content,
                       "parent_content": parent_map.get(pid or 0, ""),
                       "score": round(score, 4),
                       "source": source or dtype, "doc_type": dtype})
    _apply_feedback_rerank(db, scored)
    return scored[:top_k]


# P1-4：反馈加权常数。余弦分本身在 [0,1]，负反馈每次 -2、正反馈每次 +1，
# 量级足以在合并排序阶段翻转相邻结果（词法/向量后端均在 retriever 出口统一重排，不依赖向量库特性）。
NEG_WEIGHT = 2.0
POS_WEIGHT = 1.0


def _apply_feedback_rerank(db: Session, scored: list[dict]) -> None:
    """按 KnowledgeFeedback 全局计数重排（SQLite/PG 兼容）。

    对每个命中 chunk：adjusted = 原始余弦分 - 2*踩数 + 1*赞数，再按 adjusted 降序。
    直接原地修改 scored 的 score 字段并排序；无反馈时等价于原排序。
    """
    if not scored:
        return
    from sqlalchemy import func, select

    from web.models import KnowledgeFeedback

    chunk_ids = [s["chunk_id"] for s in scored]
    rows = db.execute(
        select(KnowledgeFeedback.chunk_id, KnowledgeFeedback.vote, func.count())
        .where(KnowledgeFeedback.chunk_id.in_(chunk_ids))
        .group_by(KnowledgeFeedback.chunk_id, KnowledgeFeedback.vote)
    ).all()
    pos: dict[int, int] = {}
    neg: dict[int, int] = {}
    for cid, vote, cnt in rows:
        if vote < 0:
            neg[int(cid)] = neg.get(int(cid), 0) + int(cnt)
        else:
            pos[int(cid)] = pos.get(int(cid), 0) + int(cnt)
    for s in scored:
        cid = s["chunk_id"]
        s["score"] = round(s["score"] - NEG_WEIGHT * neg.get(cid, 0) + POS_WEIGHT * pos.get(cid, 0), 4)
    scored.sort(key=lambda x: x["score"], reverse=True)


def build_rag_context(retrieved: list[dict]) -> str:
    """把召回分片组装成可注入的上下文文本（父子结构下优先父块全文，来源可追溯）。"""
    if not retrieved:
        return ""
    lines = ["【知识库召回（按相关度排序，来源可追溯）】"]
    for i, r in enumerate(retrieved, 1):
        lines.append(f"[{i}] 来源：{r.get('doc_type')}/{r.get('source')}（相关度 {r.get('score', 0):.3f}）")
        body = (r.get("parent_content") or r["content"]).strip()
        lines.append(body[:600])
    return "\n".join(lines)


# 延迟导入避免循环依赖
from web.models import KnowledgeChunk, KnowledgeDoc  # noqa: E402
