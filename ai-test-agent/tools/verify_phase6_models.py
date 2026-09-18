"""六期数据契约验证脚本。

用临时 SQLite 文件调 init_db()，验证：
1) 3 张新表（ui_scripts / ui_script_runs / ui_storage_states）create_all 建出，
   每张插一行最小合法数据并 query 回来；
2) 重复 init_db() 幂等（第二次不报错、不重复加列）；
3) content_hash 列存在且建了索引（同 hash 去重由业务层做，表层有 index 即可）。
退出码 0 = 全绿。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# 在导入 web.db 之前，把 DATABASE_URL 指向临时 SQLite 文件（engine 在 import 期创建）
_TMP_DIR = tempfile.mkdtemp(prefix="phase6_verify_")
_TMP_DB = Path(_TMP_DIR) / "verify.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB}"

# 保证从项目根导入 web 包
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from sqlalchemy import inspect  # noqa: E402

from web.db import SessionLocal, engine, init_db  # noqa: E402
from web import models as m  # noqa: E402

# 表名 -> (模型类, 最小合法插入字段)
CASES: list[tuple[str, type, dict]] = [
    ("ui_scripts", m.UiScript, {
        "name": "登录流程", "language": "python", "start_url": "https://example.com",
        "raw_content": "def main(): ...", "content_hash": "abc123hash",
    }),
    ("ui_script_runs", m.UiScriptRun, {
        "script_id": 1, "version": 1, "artifacts": {"screenshot": "shots/1.png"},
    }),
    ("ui_storage_states", m.UiStorageState, {
        "name": "logged-in", "filename": "states/1.json", "encrypted_content": "enc::...",
    }),
]

EXPECTED_TABLES = [t for t, _, _ in CASES]


def main() -> int:
    results: list[tuple[str, bool, str]] = []

    # 1) 首次建表 + 迁移
    init_db()

    # 2) 幂等：再跑一次 init_db，不应报错
    try:
        init_db()
        results.append(("重复 init_db() 幂等", True, "第二次执行无异常"))
    except Exception as exc:  # noqa: BLE001
        results.append(("重复 init_db() 幂等", False, f"{type(exc).__name__}: {exc}"))

    # 3) 表是否都已 create
    insp = inspect(engine)
    existing = set(insp.get_table_names())

    missing = [t for t in EXPECTED_TABLES if t not in existing]
    if missing:
        for t in missing:
            results.append((t, False, "create_all 未建出该表"))
    else:
        for t in EXPECTED_TABLES:
            results.append((t, True, "已建表"))

    # 4) content_hash 列存在且有索引
    if "ui_scripts" in existing:
        scols = {c["name"] for c in insp.get_columns("ui_scripts")}
        if "content_hash" not in scols:
            results.append(("ui_scripts.content_hash 列存在", False, "未找到 content_hash 列"))
        else:
            results.append(("ui_scripts.content_hash 列存在", True, "已存在"))
            idxs = {ix["column_names"][0] for ix in insp.get_indexes("ui_scripts") if ix["column_names"]}
            results.append((
                "ui_scripts.content_hash 有索引",
                "content_hash" in idxs,
                f"indexes={sorted(idxs)}",
            ))

    # 5) 插入最小合法数据并 query 回来
    db = SessionLocal()
    try:
        proj = m.Project(name="verify-proj")
        db.add(proj)
        db.flush()
        pid = proj.id

        inserted_ids: dict[str, int] = {}
        for table, model, kwargs in CASES:
            if table not in existing:
                continue
            try:
                # ui_script_runs 无 project_id 外键（script_id 普通索引列）
                row = model(project_id=pid, **kwargs) if "project_id" in model.__table__.columns else model(**kwargs)
                db.add(row)
                db.flush()
                inserted_ids[table] = row.id
                fetched = db.get(model, row.id)
                assert fetched is not None, "query 回查为 None"
                results.append((f"{table} 行读写", True, f"id={fetched.id}"))
            except Exception as exc:  # noqa: BLE001
                results.append((f"{table} 行读写", False, f"{type(exc).__name__}: {exc}"))

        # 6) 回填 ui_script_runs.script_id 为真实插入的 script 行 id（外键语义仅业务层关联）
        try:
            run_row = db.get(m.UiScriptRun, inserted_ids.get("ui_script_runs", 0))
            if run_row is not None and "ui_scripts" in inserted_ids:
                run_row.script_id = inserted_ids["ui_scripts"]
                db.flush()
                back = db.get(m.UiScriptRun, run_row.id)
                ok = back is not None and back.script_id == inserted_ids["ui_scripts"]
                results.append(
                    ("ui_script_runs.script_id 关联回写",
                     bool(ok), f"script_id={getattr(back, 'script_id', None)}"),
                )
        except Exception as exc:  # noqa: BLE001
            results.append(("ui_script_runs.script_id 关联回写", False, f"{type(exc).__name__}: {exc}"))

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
