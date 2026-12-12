#!/usr/bin/env python3
"""SQLite → PostgreSQL 全量数据迁移（一次性，可重跑并做逐表行数核对）。

用法（在 ai-test-agent 目录下）：
    python3 scripts/migrate_sqlite_to_pg.py
    python3 scripts/migrate_sqlite_to_pg.py --sqlite data/app.db \
        --url postgresql+psycopg://ai_test:ai_test@localhost:5432/ai_test

安全约束：
- 遍历 Base.metadata.sorted_tables 的全部 ORM 表，不再维护容易漏表的硬编码清单；
- 目标表已有数据时不覆盖，但必须与源表行数一致，否则失败，绝不静默丢数据；
- 复制后逐表核对行数并修复所有整型主键序列。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import sqlalchemy as sa  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402

from web import models  # noqa: E402
from web.db import _ensure_pg_cascades, _init_pg_vector, _migrate  # noqa: E402


def _prepare(engine, *, pg: bool) -> None:
    models.Base.metadata.create_all(engine)
    if pg:
        _init_pg_vector(engine)
        _ensure_pg_cascades(engine)
    _migrate(engine)


def _row_count(conn, table: sa.Table) -> int:
    return int(conn.execute(sa.select(sa.func.count()).select_from(table)).scalar() or 0)


def _canonical(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, bool) or value is None or isinstance(value, (str, int)):
        return value
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, dict):
        return {str(k): _canonical(v) for k, v in sorted(value.items(), key=lambda x: str(x[0]))}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    return str(value)


def _table_digest(conn, table: sa.Table) -> str:
    """逐行规范化全部列并排序，防止同 count 的不同内容被误判为已迁移。"""
    digest = hashlib.sha256()
    pks = list(table.primary_key.columns)
    order = pks if pks else list(table.columns)
    rows = conn.execute(sa.select(table).order_by(*order)).mappings()
    for row in rows:
        payload = {key: _canonical(value) for key, value in row.items()}
        digest.update(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":")).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _backfill_pg_vector_entries(pg_engine) -> int:
    """从已迁移的 knowledge_chunks.vector 幂等恢复 pgvector 派生检索表。"""
    with pg_engine.begin() as conn:
        rows = conn.execute(sa.text(
            """
            SELECT kc.id, kc.vector, kc.doc_type, kd.project_id
            FROM knowledge_chunks kc
            JOIN knowledge_docs kd ON kd.id = kc.doc_id
            WHERE kc.is_parent = FALSE
            """
        )).mappings().all()
        count = 0
        for row in rows:
            vector = row["vector"]
            if not vector:
                continue
            conn.execute(sa.text(
                """
                INSERT INTO vector_entries (chunk_id, vector, project_id, doc_type)
                VALUES (:chunk_id, CAST(:vector AS vector), :project_id, :doc_type)
                ON CONFLICT (chunk_id) DO UPDATE SET
                    vector = EXCLUDED.vector,
                    project_id = EXCLUDED.project_id,
                    doc_type = EXCLUDED.doc_type
                """
            ), {"chunk_id": row["id"], "vector": str(vector),
                "project_id": row["project_id"], "doc_type": row["doc_type"] or ""})
            count += 1
    return count


def _check_orphan_foreign_keys(sqlite_engine) -> list[dict]:
    """复制前检查源库所有 ORM 外键，返回可操作的孤儿清单。

    SQLite 默认不强制 FK，历史库常带 project_id=1 但 projects 为空的行；
    直接插入 PG 会得到整批 ForeignKeyViolation，却没有表/ID 上下文。
    """
    orphans: list[dict] = []
    with sqlite_engine.connect() as src:
        inspector = sa.inspect(src)
        table_names = set(inspector.get_table_names())
        for table in models.Base.metadata.sorted_tables:
            if table.name not in table_names:
                continue
            for fk in table.foreign_keys:
                if not fk.parent.name or fk.column is None:
                    continue
                parent = fk.parent
                target_table = fk.column.table
                if target_table.name not in table_names:
                    orphans.append({"table": table.name, "column": parent.name,
                                    "references": f"{target_table.name}.{fk.column.name}",
                                    "count": None, "sample_values": [],
                                    "error": "父表不存在，无法证明引用完整"})
                    continue
                if parent.nullable:
                    condition = parent.is_not(None)
                else:
                    condition = sa.true()
                # correlation: 从子表（含 ORM 表别名）引用父列，避免 EXISTS
                # 被 SQLAlchemy 解析成只查父表自身的布尔条件。
                # 显式别名同时适用于普通 FK 与自引用 FK；直接对原 Table 做
                # correlate 在自引用时可能生成没有 FROM 的 EXISTS。
                child = table.alias("fk_child")
                child_parent = child.c[parent.name]
                exists = sa.exists().where(fk.column == child_parent).correlate(child)
                child_condition = child_parent.is_not(None) if parent.nullable else sa.true()
                stmt = (sa.select(child_parent, sa.func.count()).select_from(child)
                        .where(child_condition).where(~exists)
                        .group_by(child_parent).order_by(child_parent).limit(20))
                try:
                    rows = src.execute(stmt).all()
                    total = src.execute(
                        sa.select(sa.func.count()).select_from(child)
                        .where(child_condition).where(~exists)).scalar() or 0
                except sa.exc.OperationalError as exc:
                    orphans.append({"table": table.name, "column": parent.name,
                                    "references": f"{target_table.name}.{fk.column.name}",
                                    "count": None, "sample_values": [],
                                    "error": f"无法验证引用完整性: {exc.orig}"})
                    continue
                if total:
                    orphans.append({"table": table.name, "column": parent.name,
                                   "references": f"{target_table.name}.{fk.column.name}",
                                   "count": int(total), "sample_values": [str(x[0]) for x in rows]})
    return orphans


def migrate(sqlite_url: str, pg_url: str) -> None:
    if not sqlite_url.startswith("sqlite"):
        sqlite_url = f"sqlite:///{Path(sqlite_url).resolve()}"
    if not pg_url.startswith("postgresql"):
        raise ValueError("目标必须是 PostgreSQL DSN")
    sqlite_engine = create_engine(sqlite_url)
    pg_engine = create_engine(pg_url)
    try:
        # 旧 SQLite 先补齐 ORM 新列；目标先建表/向量表/迁移，再复制。
        _prepare(sqlite_engine, pg=False)
        _prepare(pg_engine, pg=True)
        orphans = _check_orphan_foreign_keys(sqlite_engine)
        if orphans:
            details = json.dumps(orphans, ensure_ascii=False)
            raise RuntimeError(
                "SQLite 源库存在无父记录的外键孤儿，已在写入 PostgreSQL 前中止；"
                "请先补齐父项目/父对象或人工隔离这些行（不会自动猜测归属）: " + details)
        tables = list(models.Base.metadata.sorted_tables)
        total = 0
        with sqlite_engine.connect() as src, pg_engine.begin() as dst:
            for table in tables:
                source_count = _row_count(src, table)
                target_count = _row_count(dst, table)
                if target_count:
                    if target_count != source_count:
                        raise RuntimeError(
                            f"{table.name}: 目标 {target_count} 行但源 {source_count} 行；"
                            "拒绝覆盖或静默跳过，请使用全新目标库或人工核对")
                    source_digest = _table_digest(src, table)
                    target_digest = _table_digest(dst, table)
                    if source_digest != target_digest:
                        raise RuntimeError(
                            f"{table.name}: 源/目标均为 {target_count} 行但内容指纹不同；"
                            "拒绝把已有目标数据当作已迁移，请使用全新目标库或人工处理")
                    print(f"[skip] {table.name}: {target_count} 行，内容指纹一致")
                    continue
                if not source_count:
                    print(f"[ok ] {table.name}: 0 行")
                    continue
                rows = [dict(row._mapping) for row in src.execute(sa.select(table)).all()]
                # 分批，避免大 JSON/文本表一次性占满内存和 PG 参数上限。
                for start in range(0, len(rows), 100):
                    dst.execute(table.insert(), rows[start:start + 100])
                actual = _row_count(dst, table)
                if actual != source_count:
                    raise RuntimeError(f"{table.name}: 复制后 {actual}/{source_count} 行，迁移失败")
                total += len(rows)
                print(f"[ok ] {table.name}: {len(rows)} 行")

            # 所有单列整型主键的 sequence 都要推进，否则后续新建行会主键冲突。
            for table in tables:
                pks = list(table.primary_key.columns)
                if len(pks) != 1 or not isinstance(pks[0].type, sa.Integer):
                    continue
                pk = pks[0]
                maximum = dst.execute(sa.select(sa.func.max(pk))).scalar()
                if maximum is None:
                    continue
                dst.execute(text("SELECT setval(pg_get_serial_sequence(:t, :c), :v)"),
                            {"t": table.name, "c": pk.name, "v": int(maximum)})

        # 独立事务再次逐表核对行数和全部字段内容，包含空表和 skip 表。
        with sqlite_engine.connect() as src, pg_engine.connect() as dst:
            mismatches = []
            for table in tables:
                sc = _row_count(src, table)
                tc = _row_count(dst, table)
                if sc != tc or _table_digest(src, table) != _table_digest(dst, table):
                    mismatches.append((table.name, sc, tc))
            if mismatches:
                raise RuntimeError(f"迁移后行数/内容不一致: {mismatches}")
        vector_count = _backfill_pg_vector_entries(pg_engine)
        print(f"pgvector 派生检索表 vector_entries 已按 knowledge_chunks.vector 回填/校准 {vector_count} 条。")
        print(f"完成：本次复制 {total} 行；{len(tables)} 张 ORM 表逐表行数与内容指纹核对一致。")
    finally:
        pg_engine.dispose()
        sqlite_engine.dispose()


def main() -> None:
    ap = argparse.ArgumentParser(description="SQLite → PostgreSQL 全量数据迁移")
    ap.add_argument("--sqlite", default=str(Path(__file__).resolve().parent.parent / "data" / "app.db"),
                    help="SQLite 源库路径")
    ap.add_argument("--url", default=os.environ.get("DATABASE_URL", ""),
                    help="PostgreSQL 目标 DSN（默认读 DATABASE_URL）")
    args = ap.parse_args()
    if not args.url:
        ap.error("请通过 --url 或环境变量 DATABASE_URL 指定 PostgreSQL 目标库")
    if not Path(args.sqlite).exists():
        ap.error(f"SQLite 源库不存在：{args.sqlite}")
    migrate(args.sqlite, args.url)


if __name__ == "__main__":
    main()
