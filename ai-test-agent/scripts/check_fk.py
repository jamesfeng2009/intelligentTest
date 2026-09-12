#!/usr/bin/env python3
"""验证级联外键与删除链路。"""
import os

from sqlalchemy import create_engine, text

e = create_engine(os.environ["DATABASE_URL"])
with e.connect() as c:
    fks = c.execute(text("""
        SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint
        WHERE contype = 'f' AND conname LIKE 'fk_%' ORDER BY conname
    """)).all()
    print(f"级联外键（{len(fks)} 个）:")
    for f in fks:
        print(f"  {f[0]} => {f[1]}")

    # 全表外键数量（含未迁移的）
    all_fk = c.execute(text("""
        SELECT COUNT(*) FROM pg_constraint WHERE contype = 'f'
        AND conrelid IN (SELECT oid FROM pg_class WHERE relnamespace = 'public'::regnamespace)
    """)).scalar()
    print(f"\npublic schema 外键总数: {all_fk}")

    # 是否还有 NO ACTION 的外键
    no_action = c.execute(text("""
        SELECT conname, confdeltype FROM pg_constraint
        WHERE contype = 'f' AND confdeltype = 'n'
        AND conrelid IN (SELECT oid FROM pg_class WHERE relnamespace = 'public'::regnamespace)
    """)).all()
    print(f"仍为 NO ACTION 的外键: {len(no_action)}")
    for n in no_action:
        print(f"  {n[0]}")
e.dispose()
