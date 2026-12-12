"""知识库 RAG 路由（T40-T43 + P1-1/P1-4）：上传解析分片 / 列表 / 检索 / RAG 生成 / 召回评估 / 反馈。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy.orm import Session

from .. import api_assets
from ..db import get_session
from ..models import KnowledgeChunk, KnowledgeDoc, KnowledgeFeedback
from ..schemas import KnowledgeDocOut, KnowledgeFeedbackIn, KnowledgeUploadIn, RagQueryIn
from .auth import require_role

router = APIRouter()


def _project(db: Session, project_id: int, user: dict, *, write: bool = False):
    """知识对象与其他资产使用同一套项目级授权，不能只凭全局角色跨项目读写。"""
    from ..api_assets import require_project
    return require_project(db, int(project_id or 0), write=write, user=user)


def _doc(db: Session, doc_id: int, user: dict, *, write: bool = False) -> KnowledgeDoc:
    doc = db.get(KnowledgeDoc, int(doc_id or 0))
    if doc is None:
        raise HTTPException(404, "知识文档不存在")
    _project(db, doc.project_id, user, write=write)
    return doc


def _chunk_project_id(db: Session, chunk_id: int) -> int:
    chunk = db.get(KnowledgeChunk, int(chunk_id or 0))
    if chunk is None:
        raise HTTPException(404, f"chunk_id={chunk_id} 不存在")
    doc = db.get(KnowledgeDoc, chunk.doc_id)
    if doc is None:
        raise HTTPException(404, "知识文档不存在")
    return int(doc.project_id)


def ingest_text(db: Session, project_id: int, doc_type: str, name: str, content: str) -> KnowledgeDoc:
    """把纯文本内容分片并入库（父块全文 + 子块向量索引）。

    供字符串上传与 PDF/Word 文件抽取后复用同一入库链路。
    content 应为已抽取/解码的纯文本；调用方负责校验非空与 doc_type 合法性。
    """
    from knowledge.chunking import split_document_structured, tokenize
    from knowledge.embeddings import TfidfEmbedder, create_embedder
    from knowledge.vectorstore import create_vectorstore

    doc = KnowledgeDoc(project_id=project_id, doc_type=doc_type, name=name, status="processing")
    db.add(doc)
    db.flush()

    # P1：父子拆分 —— 父块存全文（is_parent=True，不建向量），子块建向量并指向父块
    parents = split_document_structured(content, doc_type)
    child_texts = [c["content"] for p in parents for c in p["children"]]
    embedder = create_embedder()
    if isinstance(embedder, TfidfEmbedder):
        all_rows = db.query(KnowledgeChunk.content).filter(KnowledgeChunk.is_parent.is_(False)).all()
        embedder.fit([tokenize(c[0]) for c in all_rows] + [tokenize(c) for c in child_texts])
        vectors = embedder.embed(child_texts)
    else:
        vectors = embedder.embed(child_texts)

    n_child = 0
    store = create_vectorstore(db) if vectors else None
    for pi, p in enumerate(parents):
        parent = KnowledgeChunk(doc_id=doc.id, seq=pi, content=p["parent_content"],
                               vector=[], is_parent=True,
                               source=f"{name}#父{pi + 1}", doc_type=doc_type)
        db.add(parent)
        db.flush()
        for c in p["children"]:
            vec = vectors[n_child]
            n_child += 1
            child = KnowledgeChunk(doc_id=doc.id, seq=c["seq"], content=c["content"], vector=vec,
                                   parent_id=parent.id,
                                   source=f"{name}#{c['seq'] + 1}", doc_type=doc_type)
            db.add(child)
            if store is not None and store.name != "db":
                db.flush()
                store.upsert(child.id, vec, {"project_id": project_id, "doc_type": doc_type})
    doc.status = "ready"
    doc.chunk_count = n_child
    db.commit()
    db.refresh(doc)
    return doc


@router.post("/knowledge/upload", response_model=KnowledgeDocOut, status_code=201)
def upload_doc(body: KnowledgeUploadIn, db: Session = Depends(get_session),
               user: dict = Depends(require_role("knowledge", "w"))):
    from knowledge.chunking import DOC_TYPES

    if body.doc_type not in DOC_TYPES:
        raise HTTPException(422, f"doc_type 必须是 {list(DOC_TYPES)}")
    if not (body.content or "").strip():
        raise HTTPException(422, "content 不能为空")
    _project(db, body.project_id, user, write=True)
    return ingest_text(db, body.project_id, body.doc_type, body.name, body.content)


@router.post("/knowledge/upload-file", response_model=KnowledgeDocOut, status_code=201)
async def upload_doc_file(
    project_id: int = Form(...),
    doc_type: str = Form(...),
    name: str = Form(""),
    file: UploadFile = File(...),
    db: Session = Depends(get_session),
    user: dict = Depends(require_role("knowledge", "w")),
):
    """P1-1：上传 .md/.txt/.pdf/.docx 文件，抽取文本→分片→入库。

    文件损坏/扫描件/空内容一律 422，不静默空入库。
    """
    from knowledge.chunking import DOC_TYPES
    from knowledge.extract import DocumentExtractError, extract_text

    if doc_type not in DOC_TYPES:
        raise HTTPException(422, f"doc_type 必须是 {list(DOC_TYPES)}")
    _project(db, project_id, user, write=True)
    filename = name or file.filename or "upload"
    data = await file.read()
    try:
        content = extract_text(filename, data)
    except DocumentExtractError as e:
        raise HTTPException(422, str(e))
    return ingest_text(db, project_id, doc_type, filename, content)


@router.get("/knowledge", response_model=list[KnowledgeDocOut])
def list_docs(project_id: int | None = None, db: Session = Depends(get_session),
              user: dict = Depends(require_role("knowledge", "r"))):
    from ..api_assets import accessible_project_ids
    q = db.query(KnowledgeDoc).order_by(KnowledgeDoc.id.desc())
    if project_id is not None:
        _project(db, project_id, user)
        q = q.filter_by(project_id=project_id)
    elif user.get("role") != "admin":
        allowed = accessible_project_ids(db, user)
        q = q.filter(KnowledgeDoc.project_id.in_(allowed or [-1]))
    return q.all()


@router.get("/knowledge/{doc_id}/chunks")
def doc_chunks(doc_id: int, db: Session = Depends(get_session),
               user: dict = Depends(require_role("knowledge", "r"))):
    doc = _doc(db, doc_id, user)
    rows = db.query(KnowledgeChunk).filter_by(doc_id=doc.id).order_by(KnowledgeChunk.seq).all()
    return [{"seq": r.seq, "content": r.content[:500], "source": r.source} for r in rows]


@router.post("/knowledge/retrieve")
def retrieve(body: RagQueryIn, db: Session = Depends(get_session),
             user: dict = Depends(require_role("knowledge", "r"))):
    from knowledge.retriever import retrieve

    _project(db, body.project_id, user)
    return retrieve(db, body.project_id, body.question, top_k=body.top_k, doc_types=body.doc_types)


@router.post("/knowledge/rag")
def rag_generate(body: RagQueryIn, db: Session = Depends(get_session),
                 user: dict = Depends(require_role("knowledge", "r"))):
    from core.llm import create_llm
    from knowledge.rag import rag_generate

    _project(db, body.project_id, user)
    llm = create_llm()
    return rag_generate(db, body.project_id, body.question, llm.chat_text,
                        doc_types=body.doc_types, top_k=body.top_k)


@router.post("/knowledge/feedback", status_code=201)
def submit_feedback(body: KnowledgeFeedbackIn, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("knowledge", "w"))):
    """P1-4：检索结果点踩/点赞。vote=1 赞 / -1 踩。

    retriever 在合并排序阶段据此对该 chunk 全局加权：负反馈降权、正反馈加权。
    """
    if body.vote not in (1, -1):
        raise HTTPException(422, "vote 必须是 1（赞）或 -1（踩）")
    _project(db, _chunk_project_id(db, body.chunk_id), user, write=True)
    row = KnowledgeFeedback(
        chunk_id=body.chunk_id,
        query=(body.query or "")[:512],
        user_id=(body.user_id or str(user.get("sub") or user.get("username") or ""))[:64],
        vote=body.vote,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"id": row.id, "chunk_id": row.chunk_id, "vote": row.vote}


@router.post("/knowledge/eval-recall")
def eval_recall(body: dict, db: Session = Depends(get_session),
                user: dict = Depends(require_role("knowledge", "w"))):
    """召回质量评估：body = {project_id, gold: {query: {gold_ids:[], answer:''}}}。"""
    from knowledge.eval_recall import evaluate_recall
    from knowledge.retriever import retrieve

    project_id = api_assets.parse_int(body.get("project_id"), "project_id")
    _project(db, project_id, user, write=True)
    gold = body.get("gold", {})
    k = api_assets.parse_int(body.get("k", 3), "k", minimum=1, maximum=100)

    def _retrieve(query: str, kk: int):
        return retrieve(db, project_id, query, top_k=kk)

    return evaluate_recall(gold, _retrieve, k=k)
