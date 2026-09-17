"""四期「智能层」数据契约验证脚本。

用临时 SQLite 文件调 init_db()，验证 7 张新表：
1) create_all 能建出全部表；2) 每张表插入一行最小合法数据并 query 回来。
退出码 0 = 全绿。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# 在导入 web.db 之前，把 DATABASE_URL 指向临时 SQLite 文件（engine 在 import 期创建）
_TMP_DIR = tempfile.mkdtemp(prefix="phase4_verify_")
_TMP_DB = Path(_TMP_DIR) / "verify.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB}"

# 保证从项目根导入 web 包
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from sqlalchemy import inspect  # noqa: E402

from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m  # noqa: E402

# 表名 -> (模型类, 最小合法插入字段)
CASES: list[tuple[str, type, dict]] = [
    ("chat_sessions", m.ChatSession, {"user_id": "u1", "title": "智能层会话"}),
    ("chat_memories", m.ChatMemory, {"user_id": "u1", "topic": "登录流程", "content": "用户偏好英文断言"}),
    ("mcp_servers", m.McpServer, {"name": "filesystem"}),
    ("pending_actions", m.PendingAction, {"user_id": "u1", "tool_name": "run_api_case"}),
    ("business_entities", m.BusinessEntity, {"name": "订单", "etype": "entity"}),
    ("assertion_lineage", m.AssertionLineage, {"case_id": 1, "assertion_ref": "body.code==0"}),
    ("case_revisions", m.CaseRevision, {"case_id": 1, "kind": "assertion_change"}),
]

EXPECTED_TABLES = [t for t, _, _ in CASES]


def main() -> int:
    init_db()

    # 1) 表是否都已 create
    from web.db import engine
    insp = inspect(engine)
    existing = set(insp.get_table_names())

    results: list[tuple[str, bool, str]] = []

    missing = [t for t in EXPECTED_TABLES if t not in existing]
    if missing:
        for t in missing:
            results.append((t, False, "create_all 未建出该表"))
    else:
        for t in EXPECTED_TABLES:
            results.append((t, True, "已建表"))

    # 2) 插入最小合法数据并 query 回来
    db = SessionLocal()
    try:
        # 先建一个项目，满足 project_id 外键引用（SQLite 默认不开 FK，这里为真实性兜底）
        proj = m.Project(name="verify-proj")
        db.add(proj)
        db.flush()
        pid = proj.id

        for table, model, kwargs in CASES:
            if table not in existing:
                continue
            try:
                row = model(project_id=pid, **kwargs) if "project_id" in model.__table__.columns else model(**kwargs)
                db.add(row)
                db.flush()
                fetched = db.get(model, row.id)
                assert fetched is not None, "query 回查为 None"
                results.append((f"{table} 行读写", True, f"id={fetched.id}"))
            except Exception as exc:  # noqa: BLE001
                results.append((f"{table} 行读写", False, f"{type(exc).__name__}: {exc}"))
        db.commit()
    finally:
        db.close()

    print("=" * 60)
    all_ok = True
    for label, ok, detail in results:
        mark = "✅" if ok else "❌"
        print(f"{mark} {label}  -> {detail}")
        if not ok:
            all_ok = False
    print("=" * 60)
    print(f"临时库: {_TMP_DB}")
    print("结果: " + ("全绿 ✅" if all_ok else "存在失败 ❌"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
