"""五期数据契约验证脚本。

用临时 SQLite 文件调 init_db()，验证：
1) 9 张新表 create_all 能建出，且每张插一行最小合法数据并 query 回来；
2) 既有 api_endpoints 表新增 protocol 列，缺省插入后默认值为 "http"；
3) 重复 init_db() 幂等（第二次不报错、不重复加列）。
退出码 0 = 全绿。
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

# 在导入 web.db 之前，把 DATABASE_URL 指向临时 SQLite 文件（engine 在 import 期创建）
_TMP_DIR = tempfile.mkdtemp(prefix="phase5_verify_")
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
    ("data_factory_funcs", m.DataFactoryFunc, {"name": "gen_phone", "category": "contact", "signature": "gen_phone()"}),
    ("data_factory_history", m.DataFactoryHistory, {"func_name": "gen_phone"}),
    ("knowledge_feedback", m.KnowledgeFeedback, {"chunk_id": 1, "query": "登录怎么测"}),
    ("app_devices", m.AppDevice, {"serial": "emulator-5554", "platform": "android"}),
    ("app_cases", m.AppCase, {"name": "启动登录", "steps": [{"action": "launch"}]}),
    ("app_runs", m.AppRun, {"app_case_id": 1}),
    ("refresh_tokens", m.RefreshToken, {
        "user_id": "u1", "token_hash": "abc123hash", "expires_at": datetime.now() + timedelta(days=7),
    }),
    ("review_comments", m.ReviewComment, {"case_id": 1, "author": "qa1", "content": "这里要补异常断言"}),
    ("system_settings", m.SystemSetting, {"key": "ai.model", "value": "gpt-4o", "category": "ai"}),
]

EXPECTED_TABLES = [t for t, _, _ in CASES]


def main() -> int:
    results: list[tuple[str, bool, str]] = []

    # 1) 首次建表 + 迁移
    init_db()

    # 2) 幂等：再跑一次 init_db，不应报错（重复建表/重复加列均需被现有逻辑吞掉）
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

    # 4) 插入最小合法数据并 query 回来
    db = SessionLocal()
    try:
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

        # 5) ApiEndpoint：确认 protocol 列存在，且缺省插入后默认 http
        ecols = {c["name"] for c in insp.get_columns("api_endpoints")}
        if "protocol" not in ecols:
            results.append(("api_endpoints.protocol 列存在", False, "未找到 protocol 列"))
        else:
            results.append(("api_endpoints.protocol 列存在", True, "已存在"))
            ep = m.ApiEndpoint(project_id=pid, name="login", method="POST", path="/api/login")
            db.add(ep)
            db.flush()
            got = db.get(m.ApiEndpoint, ep.id)
            if got is not None and got.protocol == "http":
                results.append(("api_endpoints.protocol 默认值=http", True, f"protocol={got.protocol}"))
            else:
                results.append(("api_endpoints.protocol 默认值=http", False, f"protocol={getattr(got, 'protocol', None)!r}"))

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
