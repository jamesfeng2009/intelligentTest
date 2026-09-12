#!/usr/bin/env python3
"""SQLite → PostgreSQL 数据迁移脚本（一次性，幂等可重跑）。

用法（在 ai-test-agent 目录下）：
    python3 scripts/migrate_sqlite_to_pg.py                     # 默认 SQLite=data/app.db，目标读 DATABASE_URL
    python3 scripts/migrate_sqlite_to_pg.py --sqlite data/app.db --url postgresql+psycopg://ai_test:ai_test@localhost:5432/ai_test

说明：
- 复用 web.models 的 ORM 模型读写，JSON/Boolean/DateTime 等列类型由 SQLAlchemy 自动转换，不丢数据。
- 按外键依赖顺序复制（users → projects → ... → trigger_rules），保留原主键 id。
- 目标表已有数据时跳过（幂等）；复制完成后修复 PG 序列，避免后续插入主键冲突。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine, func, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from web import models  # noqa: E402

# 外键依赖顺序：父表在前，子表在后（与 models.py 定义一致）
MIGRATION_ORDER = [
    models.User,
    models.Project,
    models.Repository,
    models.KnowledgeDoc,
    models.Task,
    models.Report,
    models.KnowledgeChunk,
    models.EvalSample,
    models.ReviewTask,
    models.TraceEntry,
    models.MetricSnapshot,
    models.AgentConfig,
    models.TriggerRule,
]


def migrate(sqlite_url: str, pg_url: str) -> None:
    if not sqlite_url.startswith("sqlite"):
        sqlite_url = f"sqlite:///{Path(sqlite_url).resolve()}"
    sqlite_engine = create_engine(sqlite_url)
    pg_engine = create_engine(pg_url)
    # 目标库先建表（含 vector_entries 与 pgvector 扩展），保证结构一致
    from web.db import _init_pg_vector

    with Session(pg_engine) as pg_session:
        _init_pg_vector(pg_engine)
        models.Base.metadata.create_all(pg_engine)
        pg_session.commit()

    total = 0
    with Session(sqlite_engine) as src, Session(pg_engine) as dst:
        for model in MIGRATION_ORDER:
            table = model.__tablename__
            if dst.query(model).count() > 0:
                print(f"[skip] {table}: 目标库已有数据")
                continue
            rows = src.query(model).all()
            if not rows:
                print(f"[ok ] {table}: 0 行")
                continue
            for r in rows:
                data = {c.name: getattr(r, c.name) for c in model.__table__.columns}
                dst.add(model(**data))
            dst.commit()
            total += len(rows)
            print(f"[ok ] {table}: {len(rows)} 行")
        # 修复序列：复制显式 id 后，后续自增从当前最大值继续
        for model in MIGRATION_ORDER:
            table = model.__tablename__
            pk = next(c for c in model.__table__.primary_key.columns)
            if pk is None:
                continue
            max_id = dst.query(func.max(pk)).scalar() or 1
            dst.execute(text(
                "SELECT setval(pg_get_serial_sequence(:t, :c), :v)"
            ), {"t": table, "c": pk.name, "v": max_id})
        dst.commit()
    print(f"完成：共迁移 {total} 行数据。")
    pg_engine.dispose()
    sqlite_engine.dispose()


def main() -> None:
    ap = argparse.ArgumentParser(description="SQLite → PostgreSQL 数据迁移")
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
