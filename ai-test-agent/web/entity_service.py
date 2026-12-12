"""B1 业务实体 + 断言血缘：纯服务层（DB 收敛在 web 层，Agent 不直接碰 DB）。

职责：
- 业务实体 CRUD / 从知识文档 LLM 抽取（无 key 走确定性兜底，结果默认 draft）
- 复核：通过→published、拒绝→deprecated；低置信自动隔离为「待确认」
- Context Bundle：只有 published 实体进用例生成上下文，且每条带来源片段；
  待确认实体在 prompt 中标注「勿当事实，仅作探索」
- 断言血缘：写入 / 实体反查受影响用例 / 实体改版批量置 pending_review

检索链路（向量/词法/精排）逐级降级，任一不可用不阻断生成。
"""
from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy.orm import Session

from .models import (
    AssertionLineage,
    BusinessEntity,
    CaseRevision,
    KnowledgeChunk,
    KnowledgeDoc,
    Project,
    TestCase,
)

# 低置信阈值（与 agents/generation_guard.LOW_CONFIDENCE 一致）
LOW_CONFIDENCE = 0.6

# 抽取兜底词表（无 LLM key / mock 时按词表在文档中命中）
_FALLBACK_TERMS = ["订单", "商品", "用户", "购物车", "支付", "库存", "优惠券", "登录", "地址", "库存"]


# ---------------- CRUD ----------------
def list_entities(db: Session, project_id: int, status: str | None = None) -> list[BusinessEntity]:
    q = db.query(BusinessEntity).filter_by(project_id=project_id).order_by(BusinessEntity.id.desc())
    if status:
        q = q.filter_by(status=status)
    return q.all()


def get_entity(db: Session, entity_id: int) -> BusinessEntity | None:
    return db.get(BusinessEntity, entity_id)


def create_entity(db: Session, project_id: int, name: str, etype: str = "entity",
                  relations: list | None = None, confidence: float = 1.0,
                  source_doc_id: int = 0, source_chunk_id: int = 0,
                  status: str = "draft") -> BusinessEntity:
    ent = BusinessEntity(
        project_id=project_id, name=name, etype=etype,
        relations=relations or [], confidence=float(confidence),
        status=status, source_doc_id=source_doc_id, source_chunk_id=source_chunk_id,
    )
    db.add(ent)
    db.commit()
    db.refresh(ent)
    return ent


# ---------------- 从知识文档抽取实体（LLM + mock 兜底） ----------------
def extract_entities_from_doc(db: Session, project_id: int, doc_id: int,
                              llm: Any = None) -> list[BusinessEntity]:
    """从知识文档切片用 LLM 抽取业务实体与关系；无 key / mock 走确定性兜底。

    结果一律默认 draft；confidence<0.6 的低置信实体仍为 draft，但由 Context Bundle
    标为「待确认」隔离，不进用例事实。
    """
    doc = db.get(KnowledgeDoc, doc_id)
    if doc is None or doc.project_id != project_id:
        raise ValueError("知识文档不存在或不属于该项目")

    chunks = db.query(KnowledgeChunk).filter_by(doc_id=doc_id).filter(
        KnowledgeChunk.is_parent.is_(False)).order_by(KnowledgeChunk.seq).all()
    text = "\n".join(c.content for c in chunks)[:6000]
    if not text.strip():
        return []

    extracted = _llm_extract(llm, doc.name, text) if llm is not None else _fallback_extract(text, chunks)

    entities: list[BusinessEntity] = []
    seen: set[str] = set()
    for item in extracted:
        name = str(item.get("name", "")).strip()
        if not name or name in seen:
            continue
        seen.add(name)
        conf = float(item.get("confidence", 0.9) or 0.9)
        chunk_id = int(item.get("chunk_id", 0) or 0)
        ent = BusinessEntity(
            project_id=project_id, name=name,
            etype=str(item.get("etype", "entity")),
            relations=list(item.get("relations", []) or []),
            confidence=conf, status="draft",
            source_doc_id=doc_id, source_chunk_id=chunk_id,
        )
        db.add(ent)
        entities.append(ent)
    db.commit()
    return entities


def _llm_extract(llm: Any, doc_name: str, text: str) -> list[dict]:
    """调 LLM 抽取；任何异常（含 mock 路由不命中）都回退确定性兜底，绝不阻断。"""
    system = (
        "你是业务建模专家。从产品文档中抽取核心业务实体及其关系。"
        "只输出 JSON：{\"entities\":[{\"name\":\"实体名\",\"etype\":\"entity\",\"relations\":[{\"to\":\"另一实体\",\"rel\":\"关系\"}],\"confidence\":0.0~1.0}]}。"
    )
    user = f"文档：{doc_name}\n内容：\n{text}"
    try:
        raw = llm.chat_json(system, user)
        items = raw.get("entities", []) if isinstance(raw, dict) else raw
        if isinstance(items, list) and items:
            return items
    except Exception:  # noqa: BLE001
        pass
    return _fallback_extract(text, [])


def _fallback_extract(text: str, chunks: list) -> list[dict]:
    """确定性兜底：按词表在文本中命中实体（无 LLM 时可复现）。"""
    items: list[dict] = []
    chunk_index = 0
    for term in _FALLBACK_TERMS:
        if term in text:
            # 找到首个命中切片作为来源
            cid = 0
            for c in chunks:
                if term in c.content:
                    cid = c.id
                    break
            items.append({
                "name": term, "etype": "entity",
                "relations": [], "confidence": 0.55 if len(term) <= 2 else 0.8,
                "chunk_id": cid,
            })
    # 去重（_FALLBACK_TERMS 含重复「库存」）
    seen: set[str] = set()
    out = []
    for it in items:
        if it["name"] in seen:
            continue
        seen.add(it["name"])
        out.append(it)
    return out


# ---------------- 复核 ----------------
def review_entity(db: Session, entity_id: int, decision: str) -> BusinessEntity:
    """decision: approve→published；reject→deprecated。其余值报错。"""
    ent = db.get(BusinessEntity, entity_id)
    if ent is None:
        raise ValueError("实体不存在")
    if decision == "approve":
        ent.status = "published"
    elif decision == "reject":
        ent.status = "deprecated"
    else:
        raise ValueError("decision 必须是 approve 或 reject")
    db.commit()
    db.refresh(ent)
    return ent


# ---------------- Context Bundle（只有 published 进事实；待确认仅探索） ----------------
def build_context_bundle(db: Session, project_id: int, requirement: str = "") -> dict:
    """组装用例生成上下文：published 实体带来源片段；draft/低置信实体标为待确认。

    检索链路逐级降级：向量检索失败 → 词法扫描 → 仅实体列表；任一不可用不阻断。
    """
    published = db.query(BusinessEntity).filter_by(project_id=project_id, status="published").all()
    pending = db.query(BusinessEntity).filter_by(project_id=project_id, status="draft").all()

    def _with_source(ent: BusinessEntity) -> dict:
        fragment = ""
        if ent.source_chunk_id:
            chunk = db.get(KnowledgeChunk, ent.source_chunk_id)
            if chunk is not None:
                # 历史/ID 复用数据也不能按全局 chunk 主键跨项目水合。
                owned = db.query(KnowledgeDoc.id).filter_by(
                    id=chunk.doc_id, project_id=project_id).first()
                if owned is not None:
                    fragment = chunk.content[:300]
        return {
            "id": ent.id, "name": ent.name, "etype": ent.etype,
            "relations": ent.relations, "confidence": ent.confidence,
            "source_chunk_id": ent.source_chunk_id, "source_fragment": fragment,
        }

    pub_items = [_with_source(e) for e in published]
    # 待确认：低置信 draft 自动隔离，仅作探索，不当事实
    pend_items = [_with_source(e) for e in pending if e.confidence < LOW_CONFIDENCE]
    # 高置信 draft 仍在复核队列，不进探索区（保守）

    # 检索降级：尝试把 requirement 相关知识片段也召回进来（失败不阻断）
    retrieved: list[dict] = []
    try:
        from knowledge.retriever import retrieve
        retrieved = retrieve(db, project_id, requirement or "", top_k=3) or []
    except Exception:  # noqa: BLE001
        retrieved = []

    return {
        "published_entities": pub_items,
        "pending_entities": pend_items,
        "retrieved_chunks": retrieved,
        "degraded": not retrieved,
    }


def context_prompt_supplement(bundle: dict) -> str:
    """把 Context Bundle 渲染成注入生成 prompt 的文本。"""
    lines: list[str] = []
    pub = bundle.get("published_entities") or []
    if pub:
        lines.append("【已确认业务实体（可作为事实）】")
        for e in pub:
            frag = f" 来源：{e['source_fragment'][:80]}" if e.get("source_fragment") else ""
            rel = ""
            if e.get("relations"):
                rel = "；关系：" + ", ".join(
                    f"{r.get('rel','关联')}{r.get('to','')}" for r in e["relations"][:3] if isinstance(r, dict))
            lines.append(f"- {e['name']}（{e['etype']}，置信 {e['confidence']:.2f}）{rel}{frag}")
    pend = bundle.get("pending_entities") or []
    if pend:
        lines.append("【待确认实体——勿当事实，仅作探索】")
        for e in pend:
            lines.append(f"- {e['name']}（置信 {e['confidence']:.2f}，未复核，禁止当作既定业务事实）")
    if not lines:
        return ""
    return "\n".join(lines)


# ---------------- 断言血缘 ----------------
def write_lineage(db: Session, project_id: int, case_id: int, case_type: str,
                  assertions: list[dict]) -> list[AssertionLineage]:
    """把每条预期/断言写入血缘。assertions = [{ref, confidence, source_ref, entity_id, chunk_id}]。"""
    rows: list[AssertionLineage] = []
    for a in assertions:
        row = AssertionLineage(
            project_id=project_id, case_id=case_id, case_type=case_type,
            assertion_ref=str(a.get("ref", ""))[:256],
            entity_id=int(a.get("entity_id", 0) or 0),
            chunk_id=int(a.get("chunk_id", 0) or 0),
            confidence=float(a.get("confidence", 1.0) or 1.0),
            source_ref=str(a.get("source_ref", "") or "")[:256],
            status="active",
        )
        db.add(row)
        rows.append(row)
    db.commit()
    return rows


def lineage_for_entity(db: Session, entity_id: int) -> list[AssertionLineage]:
    """实体详情一键反查受影响用例（血缘）。"""
    return db.query(AssertionLineage).filter_by(entity_id=entity_id).order_by(AssertionLineage.id.desc()).all()


def touch_entity(db: Session, entity_id: int, reason: str = "实体改版") -> int:
    """实体改版：把所有引用该实体的 active 血缘批量置 pending_review，并落一条修订记录。

    返回受影响条数（平移白盒调用链影响面思路）。
    """
    ent = db.get(BusinessEntity, entity_id)
    if ent is None:
        raise ValueError("实体不存在")
    affected = db.query(AssertionLineage).filter_by(entity_id=entity_id, status="active").all()
    for row in affected:
        row.status = "pending_review"
        case_row = db.get(TestCase, row.case_id)
        rev = CaseRevision(
            project_id=int(case_row.project_id or ent.project_id or 0) if case_row else int(ent.project_id or 0),
            case_id=row.case_id, case_type=row.case_type,
            kind="entity_changed",
            before={"assertion_ref": row.assertion_ref, "status": "active"},
            after={"entity": ent.name, "status": "pending_review"},
            reason=f"{reason}：实体「{ent.name}」变更，需复核断言 {row.assertion_ref}",
            proposed_by="llm", status="draft",
        )
        db.add(rev)
    db.commit()
    return len(affected)


def entity_to_dict(ent: BusinessEntity) -> dict:
    return {
        "id": ent.id, "project_id": ent.project_id, "name": ent.name, "etype": ent.etype,
        "relations": ent.relations, "confidence": ent.confidence, "status": ent.status,
        "source_doc_id": ent.source_doc_id, "source_chunk_id": ent.source_chunk_id,
        "created_at": _iso(ent.created_at), "updated_at": _iso(ent.updated_at),
    }


def lineage_to_dict(row: AssertionLineage) -> dict:
    return {
        "id": row.id, "project_id": row.project_id, "case_id": row.case_id,
        "case_type": row.case_type, "assertion_ref": row.assertion_ref,
        "entity_id": row.entity_id, "chunk_id": row.chunk_id,
        "confidence": row.confidence, "source_ref": row.source_ref, "status": row.status,
    }


def _iso(dt) -> str:
    return dt.isoformat() if dt else ""
