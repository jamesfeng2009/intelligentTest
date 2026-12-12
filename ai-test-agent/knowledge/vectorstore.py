"""向量存储抽象层（P2）：统一检索入口，支持多后端，缺依赖自动降级。

- DbVectorStore（默认）：子块向量存 SQLite JSON 列（现状，零依赖）
- ChromaVectorStore（可选）：本地 Chroma 持久化（真向量库，pip install chromadb）
- PgVectorStore（生产可选）：pgvector，需 DATABASE_URL 指向 PostgreSQL

设计：向量索引只存 chunk_id + vector + 元数据；DB 行始终是内容权威源
（父块全文 / 来源 / 文档归属仍从 DB 回查）。切换后端后可用 rebuild_index 回填。
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import text


@dataclass
class VectorHit:
    chunk_id: int
    score: float


class VectorStore(Protocol):
    name: str

    def query(self, vector: list[float], top_k: int, project_id: int,
              doc_types: list[str] | None = None) -> list[VectorHit]: ...

    def upsert(self, chunk_id: int, vector: list[float], metadata: dict) -> None: ...

    def rebuild(self, db) -> None: ...


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(x * x for x in b)) or 1.0
    return dot / (na * nb)


class DbVectorStore:
    """默认后端：子块向量存 KnowledgeChunk.vector（JSON 列），内存余弦检索。"""

    name = "db"

    def __init__(self, db) -> None:
        self._db = db

    def query(self, vector: list[float], top_k: int, project_id: int,
              doc_types: list[str] | None = None) -> list[VectorHit]:
        from sqlalchemy import select

        from web.models import KnowledgeChunk, KnowledgeDoc

        stmt = select(KnowledgeChunk.id, KnowledgeChunk.vector).join(
            KnowledgeDoc, KnowledgeDoc.id == KnowledgeChunk.doc_id
        ).where(
            KnowledgeDoc.project_id == project_id,
            KnowledgeChunk.is_parent.is_(False),
        )
        if doc_types:
            stmt = stmt.where(KnowledgeChunk.doc_type.in_(doc_types))
        scored = []
        for cid, vec in self._db.execute(stmt).all():
            score = _cosine(vector, vec or [])
            if score > 0.05:
                scored.append(VectorHit(cid, score))
        scored.sort(key=lambda h: h.score, reverse=True)
        return scored[:top_k]

    def upsert(self, chunk_id: int, vector: list[float], metadata: dict) -> None:
        from web.models import KnowledgeChunk

        row = self._db.get(KnowledgeChunk, chunk_id)
        if row:
            row.vector = vector
            self._db.commit()

    def rebuild(self, db) -> None:
        pass  # 默认后端即 DB 自身，无需重建


class ChromaVectorStore:
    """Chroma 后端：本地持久化（data/chroma）。元数据过滤对齐项目/文档类型。"""

    name = "chroma"

    def __init__(self, db, persist_dir: str | None = None) -> None:
        import chromadb

        self._client = chromadb.PersistentClient(path=persist_dir or self._default_dir())
        self._collection = self._client.get_or_create_collection(
            "knowledge_chunks", metadata={"hnsw:space": "cosine"},
        )

    @staticmethod
    def _default_dir() -> str:
        from pathlib import Path

        env = os.environ.get("AI_TEST_VECTOR_STORE_DIR")
        if env:
            return env
        return str(Path(__file__).parent.parent / "data" / "chroma")

    def query(self, vector: list[float], top_k: int, project_id: int,
              doc_types: list[str] | None = None) -> list[VectorHit]:
        # 兼容性说明：部分 chromadb 版本对多键 where / $in / $and 支持不稳定，
        # 这里取回 metadatas 后统一客户端过滤 project_id 与 doc_type，行为与 db 后端一致。
        try:
            res = self._collection.query(
                query_embeddings=[vector], n_results=top_k * 4,
                include=["distances", "metadatas"],
            )
        except Exception:  # noqa: BLE001 集合为空/过滤无命中
            return []
        ids = res.get("ids", [[]])[0]
        dists = res.get("distances", [[]])[0]
        metas = res.get("metadatas", [[]])[0]
        out = []
        for cid, d, meta in zip(ids, dists, metas):
            if int((meta or {}).get("project_id", -1)) != project_id:
                continue
            if doc_types and (meta or {}).get("doc_type") not in doc_types:
                continue
            try:
                out.append(VectorHit(int(cid), round(1.0 - float(d), 4)))
            except (TypeError, ValueError):
                continue
            if len(out) >= top_k:
                break
        return out

    def upsert(self, chunk_id: int, vector: list[float], metadata: dict) -> None:
        meta = {k: v for k, v in metadata.items() if v is not None}
        self._collection.upsert(ids=[str(chunk_id)], embeddings=[vector], metadatas=[meta])

    def rebuild(self, db) -> None:
        """从 DB 回填全量子块向量（切换后端后调用一次）。

        用当前固化词表重新计算向量，与 PgVectorStore.rebuild 口径一致。
        """
        from knowledge.chunking import tokenize
        from knowledge.embeddings import TfidfEmbedder, create_embedder
        from sqlalchemy import select

        from web.models import KnowledgeChunk, KnowledgeDoc

        rows = db.execute(
            select(KnowledgeChunk.id, KnowledgeChunk.content, KnowledgeChunk.doc_type,
                   KnowledgeDoc.project_id)
            .join(KnowledgeDoc, KnowledgeDoc.id == KnowledgeChunk.doc_id)
            .where(KnowledgeChunk.is_parent.is_(False))
        ).all()
        embedder = create_embedder()
        if isinstance(embedder, TfidfEmbedder) and not embedder._fitted and rows:
            embedder.fit([tokenize(r[1]) for r in rows])
        vectors = embedder.embed([r[1] for r in rows]) if rows else []
        ids, vecs, metas = [], [], []
        for (cid, _content, dtype, pid), vec in zip(rows, vectors):
            if vec:
                ids.append(str(cid)); vecs.append(vec)
                metas.append({"project_id": pid, "doc_type": dtype or ""})
        if ids:
            self._collection.upsert(ids=ids, embeddings=vecs, metadatas=metas)


class PgVectorStore:
    """pgvector 后端（生产）：需 DATABASE_URL 指向 PostgreSQL 且启用 pgvector 扩展。

    向量索引表 vector_entries 由 web/db.init_db 自动创建
    （chunk_id bigint PK, vector vector, project_id int, doc_type text）；
    维度不固定，兼容本地 TF-IDF（词表随语料变化）与真实 embedding 模型。
    余弦相似度 = 1 - (vector <=> query)，检索与 Chroma/db 后端保持同一 0.05 阈值口径。
    """

    name = "pgvector"

    def __init__(self, db) -> None:
        self._db = db
        if not _is_postgres(db):
            raise RuntimeError("PgVectorStore 仅支持 PostgreSQL 连接（当前非 PG）")
        db.execute(text("SELECT 1"))  # 触发连接校验，失败即抛错（上层捕获降级）

    def query(self, vector: list[float], top_k: int, project_id: int,
              doc_types: list[str] | None = None) -> list[VectorHit]:
        if not vector or not any(vector):
            return []  # 零向量（查询词与词表无交集）无检索意义，与 db 后端行为一致
        # 注意：PG 浮点比较中 NaN 恒大于一切数，必须用 <= 1 显式排除零向量产生的 NaN 分数
        stmt = text(
            """
            SELECT chunk_id, 1 - (vector <=> CAST(:q AS vector)) AS score
            FROM vector_entries
            WHERE project_id = :project_id
              AND vector_dims(vector) = vector_dims(CAST(:q AS vector))
              AND 1 - (vector <=> CAST(:q AS vector)) > 0.05
              AND 1 - (vector <=> CAST(:q AS vector)) <= 1
            """
        )
        params: dict = {"q": str(vector), "project_id": project_id}
        if doc_types:
            stmt = text(
                """
                SELECT chunk_id, 1 - (vector <=> CAST(:q AS vector)) AS score
                FROM vector_entries
                WHERE project_id = :project_id
                  AND doc_type = ANY(:doc_types)
                  AND vector_dims(vector) = vector_dims(CAST(:q AS vector))
                  AND 1 - (vector <=> CAST(:q AS vector)) > 0.05
                  AND 1 - (vector <=> CAST(:q AS vector)) <= 1
                """
            )
            params["doc_types"] = list(doc_types)
        rows = self._db.execute(stmt, params).all()
        hits = [VectorHit(int(r[0]), round(float(r[1]), 4)) for r in rows if math.isfinite(float(r[1]))]
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:top_k]

    def upsert(self, chunk_id: int, vector: list[float], metadata: dict) -> None:
        self._db.execute(
            text(
                """
                INSERT INTO vector_entries (chunk_id, vector, project_id, doc_type)
                VALUES (:chunk_id, CAST(:v AS vector), :project_id, :doc_type)
                ON CONFLICT (chunk_id) DO UPDATE SET
                    vector = EXCLUDED.vector,
                    project_id = EXCLUDED.project_id,
                    doc_type = EXCLUDED.doc_type
                """
            ),
            {"chunk_id": chunk_id, "v": str(vector),
             "project_id": int(metadata.get("project_id", 0)),
             "doc_type": str(metadata.get("doc_type", "") or "")},
        )
        self._db.commit()

    def rebuild(self, db) -> None:
        """从 DB 回填全量子块向量（切换后端后调用一次，幂等）。

        用当前固化词表重新计算向量（而非复制 DB 中历史向量），
        保证 vector_entries 维度与检索路径一致（TF-IDF 词表可复算）。
        """
        from knowledge.chunking import tokenize
        from knowledge.embeddings import TfidfEmbedder, create_embedder
        from sqlalchemy import select

        from web.models import KnowledgeChunk, KnowledgeDoc

        rows = db.execute(
            select(KnowledgeChunk.id, KnowledgeChunk.content, KnowledgeChunk.doc_type,
                   KnowledgeDoc.project_id)
            .join(KnowledgeDoc, KnowledgeDoc.id == KnowledgeChunk.doc_id)
            .where(KnowledgeChunk.is_parent.is_(False))
        ).all()
        embedder = create_embedder()
        if isinstance(embedder, TfidfEmbedder) and not embedder._fitted and rows:
            embedder.fit([tokenize(r[1]) for r in rows])
        vectors = embedder.embed([r[1] for r in rows]) if rows else []
        db.execute(text("DELETE FROM vector_entries"))
        for (cid, _content, dtype, pid), vec in zip(rows, vectors):
            if vec:
                self.upsert(cid, vec, {"project_id": pid, "doc_type": dtype or ""})
        db.commit()


def _is_postgres(db) -> bool:
    """按 SQLAlchemy 方言判断当前数据库是否为 PostgreSQL。"""
    try:
        return db.get_bind().dialect.name == "postgresql"
    except Exception:  # noqa: BLE001 连接未建立等异常一律按非 PG 处理
        return False


def create_vectorstore(db) -> VectorStore:
    """按 AI_TEST_VECTOR_STORE 选型（auto|db|chroma|pgvector），缺依赖自动降级 db。

    auto：PostgreSQL 连接优先 pgvector（真实向量库）；否则尝试 chroma，再降级 db。
    """
    choice = os.environ.get("AI_TEST_VECTOR_STORE", "auto").lower()
    if choice in ("pgvector",) or (choice == "auto" and _is_postgres(db)):
        try:
            return PgVectorStore(db)
        except Exception as e:  # noqa: BLE001
            print(f"[vectorstore] pgvector 不可用，降级 db：{e}")
    if choice in ("chroma", "auto"):
        try:
            return ChromaVectorStore(db)
        except Exception as e:  # noqa: BLE001
            if choice == "chroma":
                print(f"[vectorstore] chroma 不可用，降级 db：{e}")
    return DbVectorStore(db)
