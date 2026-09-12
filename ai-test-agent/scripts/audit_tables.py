#!/usr/bin/env python3
"""表设计审计：外键、索引、级联、向量表孤儿风险检查。"""
import os

from sqlalchemy import create_engine, text

e = create_engine(os.environ["DATABASE_URL"])
with e.connect() as c:
    print("=== 外键约束 ===")
    fks = c.execute(text("""
        SELECT tc.table_name, kcu.column_name, ccu.table_name AS ref_table
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu ON tc.constraint_name = kcu.constraint_name
        JOIN information_schema.constraint_column_usage ccu ON tc.constraint_name = ccu.constraint_name
        WHERE tc.constraint_type = 'FOREIGN KEY' AND tc.table_schema = 'public'
        ORDER BY tc.table_name, kcu.column_name
    """)).all()
    for f in fks:
        print(f"  {f[0]}.{f[1]} -> {f[2]}")
    if not fks:
        print("  （无）")

    print("\n=== 二级索引（非主键） ===")
    idxs = c.execute(text("""
        SELECT tablename, indexdef FROM pg_indexes
        WHERE schemaname = 'public' AND indexname NOT LIKE '%_pkey'
        ORDER BY tablename
    """)).all()
    for i in idxs:
        print(f"  {i[0]}: {i[1].split('ON ')[1][:80]}")
    print(f"  共 {len(idxs)} 个")

    print("\n=== vector_entries 关联完整性 ===")
    orphans = c.execute(text("""
        SELECT COUNT(*) FROM vector_entries ve
        LEFT JOIN knowledge_chunks kc ON kc.id = ve.chunk_id
        WHERE kc.id IS NULL
    """)).scalar()
    print(f"  孤儿向量行（chunk 已不存在）: {orphans}")

    print("\n=== 重复/缺失检查：knowledge_chunks 无向量的子块 ===")
    missing = c.execute(text("""
        SELECT COUNT(*) FROM knowledge_chunks kc
        LEFT JOIN vector_entries ve ON ve.chunk_id = kc.id
        WHERE kc.is_parent = false AND ve.chunk_id IS NULL
    """)).scalar()
    print(f"  子块未建向量索引: {missing}")
e.dispose()
