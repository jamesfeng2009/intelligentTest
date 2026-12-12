"""数据库与会话管理。

开发默认 SQLite（零依赖、开箱即演示）；生产通过 DATABASE_URL 切换到 PostgreSQL。
对齐任务清单 T37：用户/项目/仓库/任务/报告/指标等模型。
"""
from __future__ import annotations

import fcntl
import os
import threading
from contextlib import contextmanager
from pathlib import Path

import sqlalchemy as sa

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

_DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "app.db"


class Base(DeclarativeBase):
    pass


def _database_url() -> str:
    """优先读 DATABASE_URL（如 postgresql+psycopg://user:pwd@localhost:5432/ai_test），否则 SQLite。"""
    url = os.environ.get("DATABASE_URL")
    if url:
        return url
    _DEFAULT_DB.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{_DEFAULT_DB}"


engine = create_engine(
    _database_url(),
    echo=False,
    pool_pre_ping=True,
    connect_args={"check_same_thread": False} if _database_url().startswith("sqlite") else {},
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


_INIT_LOCK = threading.RLock()


@contextmanager
def _migration_lock():
    """跨进程串行化 create_all/补列/建唯一索引，避免并发启动 DDL 竞争。"""
    if engine.dialect.name == "postgresql":
        conn = engine.connect()
        try:
            conn.execute(sa.text("SELECT pg_advisory_lock(734287619)"))
            yield
        finally:
            try:
                conn.execute(sa.text("SELECT pg_advisory_unlock(734287619)"))
            finally:
                conn.close()
        return
    db_path = str(engine.url).removeprefix("sqlite:///")
    if db_path and db_path != ":memory:":
        lock_path = Path(db_path + ".migrate.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        return
    yield


def init_db() -> None:
    from . import models  # noqa: F401  确保模型注册

    with _INIT_LOCK, _migration_lock():
        Base.metadata.create_all(engine)
        _init_pg_vector(engine)
        _ensure_pg_cascades(engine)
        _migrate(engine)


# (表, 旧约束名, 新约束名, 列, 引用表, 删除行为)
_PG_CASCADE_FKS = [
    ("repositories", "repositories_project_id_fkey", "fk_repositories_project", "project_id", "projects", "CASCADE"),
    ("tasks", "tasks_project_id_fkey", "fk_tasks_project", "project_id", "projects", "CASCADE"),
    ("tasks", "tasks_repo_id_fkey", "fk_tasks_repo", "repo_id", "repositories", "SET NULL"),
    ("reports", "reports_task_id_fkey", "fk_reports_task", "task_id", "tasks", "CASCADE"),
    ("knowledge_docs", "knowledge_docs_project_id_fkey", "fk_knowledge_docs_project", "project_id", "projects", "CASCADE"),
    ("knowledge_chunks", "knowledge_chunks_doc_id_fkey", "fk_knowledge_chunks_doc", "doc_id", "knowledge_docs", "CASCADE"),
    ("review_tasks", "review_tasks_task_id_fkey", "fk_review_tasks_task", "task_id", "tasks", "CASCADE"),
    ("review_tasks", "review_tasks_sample_id_fkey", "fk_review_tasks_sample", "sample_id", "eval_samples", "CASCADE"),
    ("metric_snapshots", "metric_snapshots_project_id_fkey", "fk_metric_snapshots_project", "project_id", "projects", "CASCADE"),
    ("trigger_rules", "trigger_rules_repo_id_fkey", "fk_trigger_rules_repo", "repo_id", "repositories", "CASCADE"),
]


def _ensure_pg_cascades(engine) -> None:
    """存量库迁移：为历史外键补齐 ON DELETE 行为（新库 create_all 已按 models.py 生成）。

    修复删除链路：删项目/仓库/任务/知识文档时，依赖它们的子表行自动级联清理
    （或 SET NULL，如任务引用仓库被删时保留任务）。幂等，可重复执行。
    """
    import sqlalchemy as sa

    if engine.url.get_backend_name() != "postgresql":
        return
    with engine.begin() as conn:
        for table, old_name, new_name, col, ref, action in _PG_CASCADE_FKS:
            conn.execute(sa.text(f"""
                DO $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{new_name}') THEN
                        ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {old_name};
                        ALTER TABLE {table} ADD CONSTRAINT {new_name}
                            FOREIGN KEY ({col}) REFERENCES {ref}(id) ON DELETE {action};
                    END IF;
                END $$;
            """))


def _init_pg_vector(engine) -> None:
    """PostgreSQL 生产模式：启用 pgvector 扩展并创建向量索引表 vector_entries。

    向量索引只存 chunk_id + vector + 元数据；DB 行（knowledge_chunks）始终是内容权威源，
    父块全文 / 来源 / 文档归属仍从 DB 回查（与 PgVectorStore 实现对齐）。
    chunk_id 外键 ON DELETE CASCADE：删除知识块时向量索引自动清理，不留孤儿行。
    """
    import sqlalchemy as sa

    if engine.url.get_backend_name() != "postgresql":
        return
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(sa.text(
            """
            CREATE TABLE IF NOT EXISTS vector_entries (
                chunk_id    BIGINT PRIMARY KEY,
                vector      vector,          -- 不固定维度：本地 TF-IDF 维度随词表变化
                project_id  INTEGER NOT NULL,
                doc_type    TEXT NOT NULL DEFAULT '',
                CONSTRAINT fk_vector_entries_chunk
                    FOREIGN KEY (chunk_id) REFERENCES knowledge_chunks(id) ON DELETE CASCADE
            )
            """
        ))
        # 存量表（无 FK 的历史库）补约束；PG 无 ADD CONSTRAINT IF NOT EXISTS，用 DO 块幂等处理
        conn.execute(sa.text(
            """
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_constraint WHERE conname = 'fk_vector_entries_chunk'
                ) THEN
                    ALTER TABLE vector_entries
                        ADD CONSTRAINT fk_vector_entries_chunk
                        FOREIGN KEY (chunk_id) REFERENCES knowledge_chunks(id) ON DELETE CASCADE;
                END IF;
            END $$;
            """
        ))


def _dedupe_and_create_unique(engine, table: str, columns: tuple[str, ...],
                              index_name: str, merge_task_ids: bool = False) -> None:
    """旧重复键归档为唯一 legacy key，绝不删除 run/task 关联，再建唯一索引。"""
    import json
    import sqlalchemy as sa

    insp = sa.inspect(engine)
    if not insp.has_table(table):
        return
    existing_names = {x.get("name") for x in insp.get_indexes(table)}
    existing_names |= {x.get("name") for x in insp.get_unique_constraints(table)}
    if index_name in existing_names:
        return
    cols = ", ".join(columns)
    with engine.begin() as conn:
        rows = conn.execute(sa.text(
            f"SELECT id, {cols} FROM {table} ORDER BY id")).mappings().all()
        groups: dict[tuple, list] = {}
        for row in rows:
            key = tuple(row[c] for c in columns)
            if all(x is not None for x in key):
                groups.setdefault(key, []).append(row["id"])
        key_column = columns[0] if table == "webhook_deliveries" else columns[1]
        key_col = next(c for c in insp.get_columns(table) if c["name"] == key_column)
        # SQLAlchemy 2 inspector 的长度可能只在 type.length；读取错误会把
        # VARCHAR(1) 误当 128，最终在 UPDATE 时被数据库截断。
        key_len = key_col.get("length") or getattr(key_col.get("type"), "length", None)
        if not isinstance(key_len, int) or key_len <= 0:
            key_len = 128
        # 归档键也可能与历史数据中手工/上次迁移遗留的键冲突；不能假定
        # __legacy_dup__:<id>:... 一定空闲，否则整个旧库会卡在启动迁移。
        used_keys = {row[key_column] for row in rows if row[key_column] is not None}
        import hashlib
        for key, ids in groups.items():
            if len(ids) <= 1:
                continue
            keep, duplicates = ids[0], ids[1:]
            if merge_task_ids and "task_ids" in {c["name"] for c in insp.get_columns(table)}:
                task_ids = []
                for rid in ids:
                    raw = conn.execute(sa.text(f"SELECT task_ids FROM {table} WHERE id=:id"),
                                       {"id": rid}).scalar()
                    try:
                        values = json.loads(raw) if isinstance(raw, str) else raw
                    except (TypeError, ValueError):
                        values = []
                    for tid in values or []:
                        if tid not in task_ids:
                            task_ids.append(tid)
                conn.execute(sa.text(f"UPDATE {table} SET task_ids=:v WHERE id=:id"),
                             {"v": json.dumps(task_ids), "id": keep})
            original = key[columns.index(key_column)]
            if key_len < 32:
                raise RuntimeError(
                    f"无法为 {table}.{key_column} 的 {key_len} 字符历史键安全归档重复行；"
                    f"请先扩宽该列至至少 32 字符（建议 128）后再启动。")
            for rid in duplicates:
                digest = hashlib.sha256(
                    f"{rid}\0{original}\0{key}".encode("utf-8", "replace")).hexdigest()[:24]
                suffix = f":{digest}"
                prefix = f"__legacy_dup__:{rid}"
                room = max(0, key_len - len(prefix) - len(suffix))
                base = prefix + ":" + str(original)[:room] + suffix
                archived = base[:key_len]
                nonce = 0
                while archived in used_keys:
                    nonce += 1
                    extra = f"-{nonce}"
                    archived = (base[:max(0, key_len - len(extra))] + extra)[:key_len]
                used_keys.add(archived)
                conn.execute(sa.text(
                    f"UPDATE {table} SET {key_column}=:archived WHERE id=:id"),
                    {"archived": archived, "id": rid})
        conn.execute(sa.text(
            f"CREATE UNIQUE INDEX {index_name} ON {table} ({cols})"))


def _backfill_legacy_ownership(engine, *, notify: bool = True, comments: bool = True,
                               revisions: bool = True) -> None:
    """仅在历史列首次迁移时回填；歧义数据保持无主，后续启动不得重猜。"""
    import sqlalchemy as sa

    insp = sa.inspect(engine)
    if notify and insp.has_table("notify_records"):
        cols = {c["name"] for c in insp.get_columns("notify_records")}
        if {"project_id", "run_type"} <= cols:
            with engine.begin() as conn:
                rows = conn.execute(sa.text(
                    "SELECT id, rule_id, run_id, task_event FROM notify_records "
                    "WHERE run_type='' OR project_id=0 OR project_id IS NULL")).mappings().all()
                for row in rows:
                    run_id = int(row["run_id"] or 0)
                    project_id, run_type = 0, ""
                    if row["rule_id"] and insp.has_table("notify_rules"):
                        found = conn.execute(sa.text(
                            "SELECT project_id FROM notify_rules WHERE id=:id"),
                            {"id": row["rule_id"]}).first()
                        if found and found[0]:
                            project_id = int(found[0])
                    if run_id <= -1000000 and insp.has_table("ci_runs"):
                        found = conn.execute(sa.text(
                            "SELECT project_id FROM ci_runs WHERE id=:id"),
                            {"id": -1000000 - run_id}).first()
                        if found:
                            project_id, run_type = int(found[0]), "ci"
                    elif run_id < 0 and insp.has_table("schedule_runs"):
                        found = conn.execute(sa.text(
                            "SELECT project_id FROM schedule_runs WHERE id=:id"),
                            {"id": -run_id}).first()
                        if found:
                            project_id, run_type = int(found[0]), "schedule"
                    elif run_id > 0 and insp.has_table("asset_runs"):
                        found = conn.execute(sa.text(
                            "SELECT project_id FROM asset_runs WHERE id=:id"),
                            {"id": run_id}).first()
                        if found:
                            project_id, run_type = int(found[0]), "asset"
                    if not run_type and row["task_event"] == "schedule_failure":
                        run_type = "schedule"
                    conn.execute(sa.text(
                        "UPDATE notify_records SET project_id=:pid, run_type=:rtype WHERE id=:id"),
                        {"pid": project_id, "rtype": run_type, "id": row["id"]})

    if not comments or not insp.has_table("review_comments"):
        return
    cols = {c["name"] for c in insp.get_columns("review_comments")}
    if "asset_type" not in cols:
        return
    with engine.begin() as conn:
        rows = conn.execute(sa.text(
            "SELECT id, project_id, case_id, case_type FROM review_comments "
            "WHERE asset_type='' OR asset_type IS NULL")).mappings().all()
        for row in rows:
            case_id, ctype = int(row["case_id"]), str(row["case_type"] or "")
            candidates = []
            if ctype in ("api", "api_case") and insp.has_table("api_cases"):
                found = conn.execute(sa.text(
                    "SELECT project_id FROM api_cases WHERE id=:id"), {"id": case_id}).first()
                if found:
                    candidates.append(("api_case", int(found[0])))
            if ctype in ("ui", "ui_case") and insp.has_table("ui_cases"):
                found = conn.execute(sa.text(
                    "SELECT project_id FROM ui_cases WHERE id=:id"), {"id": case_id}).first()
                if found:
                    candidates.append(("ui_case", int(found[0])))
            if ctype in ("api", "ui", "functional", "test_case", "unit") and insp.has_table("test_cases"):
                found = conn.execute(sa.text(
                    "SELECT project_id, case_type FROM test_cases WHERE id=:id"),
                    {"id": case_id}).first()
                if found and (found[1] == ctype or ctype == "test_case" and found[1] == "functional"):
                    candidates.append(("test_case", int(found[0])))
            if row["project_id"]:
                scoped = [x for x in candidates if x[1] == int(row["project_id"])]
                if len(scoped) == 1:
                    candidates = scoped
            if len(candidates) == 1:
                asset_type, project_id = candidates[0]
                conn.execute(sa.text(
                    "UPDATE review_comments SET asset_type=:atype, project_id=:pid WHERE id=:id"),
                    {"atype": asset_type, "pid": project_id, "id": row["id"]})

    if not revisions or not insp.has_table("case_revisions") or not insp.has_table("test_cases"):
        return
    with engine.begin() as conn:
        rows = conn.execute(sa.text(
            "SELECT id, case_id, case_type FROM case_revisions "
            "WHERE project_id=0 OR project_id IS NULL")).mappings().all()
        for row in rows:
            ctype = str(row["case_type"] or "")
            if ctype not in ("api", "ui", "functional", "test_case", "unit"):
                continue
            found = conn.execute(sa.text(
                "SELECT DISTINCT project_id, case_type FROM test_cases WHERE id=:id"),
                {"id": int(row["case_id"] or 0)}).all()
            pids = {int(x[0] or 0) for x in found
                    if x[0] and (x[1] == ctype or
                                 ctype == "test_case" and x[1] == "functional")}
            if len(pids) == 1:
                conn.execute(sa.text(
                    "UPDATE case_revisions SET project_id=:pid WHERE id=:id"),
                    {"pid": pids.pop(), "id": row["id"]})


def _migrate_p0_assets(engine) -> None:
    """P0 API 资产的可移植补列/回填；不得使用 AUTOINCREMENT 等 SQLite 专有 DDL。"""
    import sqlalchemy as sa
    from . import models as m

    inspector = sa.inspect(engine)
    # 历史归属只能在新增列的那一次迁移中推断；之后仍无法确定归属的记录必须永久
    # 保持隔离，不能在后续启动时按可能已被复用的自增 ID 重新绑定到新项目。
    ownership_backfill = {"notify": False, "comments": False, "revisions": False}
    if inspector.has_table("notify_records"):
        old_notify_cols = {c["name"] for c in inspector.get_columns("notify_records")}
        ownership_backfill["notify"] = not {"project_id", "run_type"} <= old_notify_cols
    if inspector.has_table("review_comments"):
        old_comment_cols = {c["name"] for c in inspector.get_columns("review_comments")}
        ownership_backfill["comments"] = "asset_type" not in old_comment_cols
    if inspector.has_table("case_revisions"):
        old_revision_cols = {c["name"] for c in inspector.get_columns("case_revisions")}
        ownership_backfill["revisions"] = "project_id" not in old_revision_cols
    columns = {
        "projects": [("gate_policy", "JSON"), ("gate_policy_revision", "INTEGER DEFAULT 0")],
        "tasks": [("run_generation", "INTEGER DEFAULT 0 NOT NULL"),
                  ("worker_owner", "VARCHAR(128) DEFAULT '' NOT NULL")],
        "trigger_rules": [("pr_actions", "JSON"), ("paths", "JSON"),
                          ("repo_pattern", "VARCHAR(256) DEFAULT '*'")],
        "api_cases": [("source", "JSON"), ("review", "JSON"),
                      ("version", "INTEGER DEFAULT 1"), ("content_hash", "VARCHAR(64) DEFAULT ''"),
                      ("row_version", "INTEGER DEFAULT 1 NOT NULL")],
        "ui_cases": [("row_version", "INTEGER DEFAULT 1 NOT NULL")],
        "ui_script_runs": [("stream_key", "VARCHAR(36) DEFAULT '' NOT NULL")],
        "schedules": [("params", "JSON"), ("last_result", "JSON")],
        "asset_runs": [("task_id", "INTEGER"), ("error", "INTEGER DEFAULT 0"),
                       ("timeout", "INTEGER DEFAULT 0"), ("skipped", "INTEGER DEFAULT 0"),
                       ("blocked", "INTEGER DEFAULT 0"), ("passed_rate", "FLOAT DEFAULT 0"),
                       ("gate", "JSON"), ("context", "JSON"),
                       ("row_version", "INTEGER DEFAULT 1 NOT NULL")],
        "ci_run_attempts": [("row_version", "INTEGER DEFAULT 1 NOT NULL")],
        "ci_runs": [("execution_variables_enc", "TEXT"),
                    ("worker_owner", "VARCHAR(128) DEFAULT ''"),
                    ("heartbeat_at", "DATETIME"),
                    ("run_uid", "VARCHAR(36) DEFAULT '' NOT NULL")],
        "notify_records": [("project_id", "INTEGER DEFAULT 0"),
                           ("run_type", "VARCHAR(16) DEFAULT ''")],
        "review_comments": [("asset_type", "VARCHAR(16) DEFAULT ''")],
        "case_revisions": [("project_id", "INTEGER DEFAULT 0 NOT NULL")],
        "ci_run_items": [("content_fingerprint", "VARCHAR(64) DEFAULT ''"),
                         ("member_versions", "JSON"),
                         ("row_version", "INTEGER DEFAULT 1 NOT NULL")],
        "schedule_runs": [
            ("project_id", "INTEGER DEFAULT 0"), ("status", "VARCHAR(24) DEFAULT 'scheduled'"),
            ("attempts", "INTEGER DEFAULT 0"), ("run_id", "INTEGER"), ("task_id", "INTEGER"),
            ("http_status", "INTEGER"), ("error", "TEXT DEFAULT ''"), ("response", "JSON"),
            ("execution_snapshot", "JSON"), ("fence", "INTEGER DEFAULT 0"),
            ("lease_owner", "VARCHAR(128) DEFAULT ''"), ("lease_expires_at", "DATETIME"),
            ("failure_notified_at", "DATETIME"), ("scheduled_for", "DATETIME"),
            ("started_at", "DATETIME"), ("finished_at", "DATETIME"), ("created_at", "DATETIME"),
        ],
        "webhook_deliveries": [
            ("event_hash", "VARCHAR(64) DEFAULT ''"), ("project_id", "INTEGER DEFAULT 0"),
            ("repo_id", "INTEGER"), ("event", "VARCHAR(64) DEFAULT ''"),
            ("status", "VARCHAR(32) DEFAULT 'received'"), ("reason", "TEXT DEFAULT ''"),
            ("task_ids", "JSON"), ("request_meta", "JSON"), ("created_at", "DATETIME"),
            ("processed_at", "DATETIME"),
        ],
    }
    for table, additions in columns.items():
        if not inspector.has_table(table):
            continue
        existing = {c["name"] for c in inspector.get_columns(table)}
        with engine.begin() as conn:
            for name, ddl in additions:
                if name not in existing:
                    # 迁移清单沿用 SQLite 的 DATETIME 写法；PG17 必须使用 TIMESTAMP。
                    if engine.dialect.name == "postgresql":
                        ddl = ddl.replace("DATETIME", "TIMESTAMP")
                    conn.execute(sa.text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
    _dedupe_and_create_unique(engine, "webhook_deliveries", ("delivery_id",),
                              "uq_webhook_delivery_id", merge_task_ids=True)
    _dedupe_and_create_unique(engine, "schedule_runs", ("schedule_id", "dedupe_key"),
                              "uq_schedule_run_dedupe")
    # create_all 已建表；这里兼容直接调用迁移函数的场景，类型/约束由模型统一提供。
    _backfill_legacy_ownership(engine, notify=ownership_backfill["notify"],
                               comments=ownership_backfill["comments"],
                               revisions=ownership_backfill["revisions"])
    for model in (m.ApiCaseRevision, m.ProjectMember, m.WebhookEventDedup):
        model.__table__.create(bind=engine, checkfirst=True)

    if inspector.has_table("api_cases"):
        with engine.begin() as conn:
            conn.execute(sa.text("UPDATE api_cases SET version=1 WHERE version IS NULL"))
            rows = conn.execute(sa.text("""
                SELECT c.id, c.name, c.status, c.version, c.steps, c.variables
                FROM api_cases c WHERE NOT EXISTS
                  (SELECT 1 FROM api_case_revisions r WHERE r.case_id=c.id AND r.version=c.version)
            """)).mappings().all()
            import json
            from datetime import datetime
            for row in rows:
                after = {key: row[key] for key in ("id", "name", "status", "version", "steps", "variables")}
                conn.execute(sa.text("""
                    INSERT INTO api_case_revisions
                      (case_id, version, before, after, diff, change_note, changed_by, created_at)
                    VALUES (:case_id, :version, :before, :after, '', 'legacy baseline', 'system', :created_at)
                """), {"case_id": row["id"], "version": row["version"] or 1,
                       "before": "{}", "after": json.dumps(after, ensure_ascii=False, default=str),
                       "created_at": datetime.now()})
    if inspector.has_table("projects"):
        project_columns = {c["name"] for c in inspector.get_columns("projects")}
        with engine.begin() as conn:
            if inspector.has_table("users") and "owner_id" in project_columns:
                owners = conn.execute(sa.text("""
                    SELECT p.id, u.username FROM projects p
                    JOIN users u ON u.id=p.owner_id
                    WHERE p.owner_id IS NOT NULL
                """)).all()
                for project_id, username in owners:
                    exists = conn.execute(sa.text(
                        "SELECT 1 FROM project_members WHERE project_id=:pid AND username=:username"),
                        {"pid": project_id, "username": username}).first()
                    if not exists:
                        conn.execute(sa.text("""
                            INSERT INTO project_members(project_id, username, member_role, created_at)
                            VALUES (:pid, :username, 'owner', :created_at)
                        """), {"pid": project_id, "username": username,
                               "created_at": __import__("datetime").datetime.now()})
                # 旧库无 owner 的项目不能继续对所有登录用户开放；统一归属 admin。
                admin = conn.execute(sa.text(
                    "SELECT id FROM users WHERE username='admin'")).first()
                if admin:
                    orphan_ids = [row[0] for row in conn.execute(sa.text(
                        "SELECT id FROM projects WHERE owner_id IS NULL")).all()]
                    if orphan_ids:
                        conn.execute(sa.text(
                            "UPDATE projects SET owner_id=:uid WHERE owner_id IS NULL"),
                            {"uid": admin[0]})
                        for project_id in orphan_ids:
                            exists = conn.execute(sa.text(
                                "SELECT 1 FROM project_members WHERE project_id=:pid AND username='admin'"),
                                {"pid": project_id}).first()
                            if not exists:
                                conn.execute(sa.text("""
                                    INSERT INTO project_members(project_id, username, member_role, created_at)
                                    VALUES (:pid, 'admin', 'owner', :created_at)
                                """), {"pid": project_id,
                                       "created_at": __import__("datetime").datetime.now()})


def _add_missing_orm_columns(engine) -> None:
    """为历史表补齐 ORM 中新增、但手工迁移清单遗漏的列。

    新增列先允许 NULL，随后由 _backfill_required_nulls 按默认值回填；
    不在这里强行 NOT NULL，以兼容 SQLite 的 ALTER TABLE 限制。
    """
    import sqlalchemy as sa
    from web import models

    insp = sa.inspect(engine)
    added = 0
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(sa.text("SELECT pg_advisory_xact_lock(73190429)"))
        for table in models.Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            existing = {c["name"] for c in insp.get_columns(table.name)}
            for column in table.columns:
                if column.name in existing or column.primary_key:
                    continue
                type_sql = column.type.compile(dialect=engine.dialect)
                conn.execute(sa.text(
                    f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {type_sql}'))
                added += 1
    if added:
        print(f"[migrate] 通用补列 {added} 个（{engine.dialect.name}）")


def _backfill_schedule_run_project(engine) -> None:
    """旧 schedule_runs 没有 project_id：优先从 schedules 回填，无法证明时隔离为 0。

    0 不关联任何真实项目，非管理员不可见；不能默认填 1 造成跨项目泄露。
    """
    import sqlalchemy as sa

    insp = sa.inspect(engine)
    if not insp.has_table("schedule_runs"):
        return
    cols = {c["name"] for c in insp.get_columns("schedule_runs")}
    if "project_id" not in cols:
        return
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(sa.text("SELECT pg_advisory_xact_lock(73190429)"))
        if insp.has_table("schedules") and "project_id" in {
                c["name"] for c in insp.get_columns("schedules")}:
            conn.execute(sa.text(
                "UPDATE schedule_runs SET project_id=schedules.project_id "
                "FROM schedules WHERE schedule_runs.schedule_id=schedules.id "
                "AND schedule_runs.project_id IS NULL"))
        conn.execute(sa.text("UPDATE schedule_runs SET project_id=0 WHERE project_id IS NULL"))


def _backfill_required_nulls(engine) -> None:
    """回填历史遗留的 NULL：仅限 ORM NOT NULL 且有明确默认值的列。

    可空关联/时间保持 NULL；无默认值的必填业务字段不猜测，最后明确报错，
    避免 SQLite 旧库迁移到 PostgreSQL 时才以 NotNullViolation 失败。
    """
    import sqlalchemy as sa
    from web import models

    insp = sa.inspect(engine)
    remaining = []
    changed = 0
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(sa.text("SELECT pg_advisory_xact_lock(73190428)"))
        for table in models.Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            for column in table.columns:
                if column.primary_key or column.nullable:
                    continue
                null_count = int(conn.execute(
                    sa.select(sa.func.count()).select_from(table).where(column.is_(None))
                ).scalar() or 0)
                if not null_count:
                    continue
                default = column.default
                if default is None:
                    remaining.append(f"{table.name}.{column.name}({null_count})")
                    continue
                arg = default.arg
                if callable(arg):
                    try:
                        value = arg()
                    except TypeError:
                        value = arg(None)
                else:
                    value = arg
                result = conn.execute(table.update().where(column.is_(None)).values({column.name: value}))
                changed += int(result.rowcount or 0)
        if remaining:
            raise RuntimeError("历史库存在无默认值的必填 NULL 字段，需人工核对: "
                               + ", ".join(remaining))
    if changed:
        print(f"[migrate] 回填 {changed} 个历史 NULL 必填字段（使用 ORM 默认值）")


def _repair_api_case_revisions(engine) -> None:
    """修复 R26 前“case.version 已 +1，revision 又 +1”造成的历史版本错位。

    按修订 id（写入顺序）把异常序列重排为 1..N，使 v2 等历史快照可重新回滚。
    批量审批曾只增加 case.version、不写 revision，此时 N < case.version：保留版本
    缺口但不覆盖历史，后续 version=N+? 不会撞唯一键。绝不删除修订内容。
    """
    import sqlalchemy as sa

    insp = sa.inspect(engine)
    if not (insp.has_table("api_cases") and insp.has_table("api_case_revisions")):
        return
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(sa.text("SELECT pg_advisory_xact_lock(73190427)"))
        case_ids = [r[0] for r in conn.execute(sa.text(
            "SELECT DISTINCT case_id FROM api_case_revisions")).all()]
        repaired = 0
        for case_id in case_ids:
            rows = conn.execute(sa.text(
                "SELECT id, version FROM api_case_revisions WHERE case_id=:cid ORDER BY id ASC"),
                {"cid": case_id}).all()
            versions = [int(r[1] or 0) for r in rows]
            expected = list(range(1, len(rows) + 1))
            current = conn.execute(sa.text(
                "SELECT version FROM api_cases WHERE id=:cid"), {"cid": case_id}).scalar()
            # 仅在“每个版本都有修订”时按写入顺序重排。若批量审批等操作造成
            # N < case.version，无法推断每个快照的真实版本，保留原编号和缺口。
            if current is not None and int(current or 1) == len(rows) and versions != expected:
                # 先全部移到互不冲突的负版本，避免 (case_id, version) 唯一键交换冲突。
                for rid, _ in rows:
                    conn.execute(sa.text(
                        "UPDATE api_case_revisions SET version=:v WHERE id=:rid AND case_id=:cid"),
                        {"v": -1_000_000_000 - int(rid), "rid": rid, "cid": case_id})
                for index, (rid, _) in enumerate(rows, 1):
                    conn.execute(sa.text(
                        "UPDATE api_case_revisions SET version=:v WHERE id=:rid AND case_id=:cid"),
                        {"v": index, "rid": rid, "cid": case_id})
                repaired += 1
            if current is not None and int(current or 1) < len(rows):
                conn.execute(sa.text(
                    "UPDATE api_cases SET version=:v WHERE id=:cid"),
                    {"v": len(rows), "cid": case_id})
        if repaired:
            print(f"[migrate] 修复 {repaired} 个 API 用例的历史修订版本编号")


def _migrate(engine) -> None:
    """轻量迁移：为已存在的表补充新列（SQLite 无原生 ALTER 语义，幂等处理）。"""
    import sqlalchemy as sa

    # 先补齐 ORM 列，后续专用数据迁移才能查询 version/steps/project_id 等字段。
    _add_missing_orm_columns(engine)
    # P0 资产迁移独立先执行，避免历史智能层表结构异常跳过 API 门禁所需字段。
    _migrate_p0_assets(engine)
    try:
        insp = sa.inspect(engine)
        if insp.has_table("knowledge_chunks"):
            cols = {c["name"] for c in insp.get_columns("knowledge_chunks")}
            with engine.begin() as conn:
                if "parent_id" not in cols:
                    conn.execute(sa.text("ALTER TABLE knowledge_chunks ADD COLUMN parent_id INTEGER DEFAULT 0"))
                if "is_parent" not in cols:
                    conn.execute(sa.text("ALTER TABLE knowledge_chunks ADD COLUMN is_parent BOOLEAN DEFAULT 0"))
        # agent_configs：UI 配置型 Agent 支持（runner_kind / rule_config）
        if insp.has_table("agent_configs"):
            acols = {c["name"] for c in insp.get_columns("agent_configs")}
            with engine.begin() as conn:
                if "runner_kind" not in acols:
                    conn.execute(sa.text("ALTER TABLE agent_configs ADD COLUMN runner_kind VARCHAR(32) DEFAULT 'builtin'"))
                if "rule_config" not in acols:
                    conn.execute(sa.text("ALTER TABLE agent_configs ADD COLUMN rule_config JSON DEFAULT '{}'"))
        # api_endpoints：五期新增 protocol（http/ws），存量库幂等补列；P1-3 补 messages(WS 消息序列)
        if insp.has_table("api_endpoints"):
            ecols = {c["name"] for c in insp.get_columns("api_endpoints")}
            with engine.begin() as conn:
                if "protocol" not in ecols:
                    conn.execute(sa.text("ALTER TABLE api_endpoints ADD COLUMN protocol VARCHAR(8) DEFAULT 'http'"))
                if "messages" not in ecols:
                    conn.execute(sa.text("ALTER TABLE api_endpoints ADD COLUMN messages JSON DEFAULT '[]'"))
        # 四期「智能层」7 张全新表：create_all 会自动建表；此处按同一幂等模式兜底，
        # 若旧库因任何原因已存在同名表但缺列，则补齐（SQLite/PG 双兼容，无 PG 专有语法）。
        phase4_tables = {
            "chat_sessions": [
                ("user_id", "VARCHAR(64)"), ("project_id", "INTEGER"), ("title", "VARCHAR(200)"),
                ("messages", "JSON"), ("created_at", "DATETIME"), ("updated_at", "DATETIME"),
            ],
            "chat_memories": [
                ("user_id", "VARCHAR(64)"), ("project_id", "INTEGER"), ("topic", "VARCHAR(128)"),
                ("content", "TEXT"), ("priority", "INTEGER DEFAULT 0"), ("source", "VARCHAR(64) DEFAULT 'user'"),
                ("access_at", "DATETIME"), ("created_at", "DATETIME"),
            ],
            "mcp_servers": [
                ("name", "VARCHAR(128)"), ("transport", "VARCHAR(16) DEFAULT 'stdio'"),
                ("endpoint", "VARCHAR(512) DEFAULT ''"), ("config", "JSON"),
                ("enabled", "BOOLEAN DEFAULT 1"), ("last_status", "VARCHAR(32) DEFAULT ''"),
                ("last_checked_at", "DATETIME"), ("created_at", "DATETIME"),
            ],
            "pending_actions": [
                ("user_id", "VARCHAR(64)"), ("project_id", "INTEGER"), ("tool_name", "VARCHAR(64)"),
                ("args", "JSON"), ("status", "VARCHAR(16) DEFAULT 'draft'"),
                ("result_ref", "VARCHAR(256) DEFAULT ''"), ("created_at", "DATETIME"), ("decided_at", "DATETIME"),
            ],
            "business_entities": [
                ("project_id", "INTEGER"), ("name", "VARCHAR(128)"), ("etype", "VARCHAR(32)"),
                ("relations", "JSON"), ("confidence", "FLOAT DEFAULT 0"),
                ("status", "VARCHAR(16) DEFAULT 'draft'"), ("source_doc_id", "INTEGER DEFAULT 0"),
                ("source_chunk_id", "INTEGER DEFAULT 0"), ("created_at", "DATETIME"), ("updated_at", "DATETIME"),
            ],
            "assertion_lineage": [
                ("project_id", "INTEGER"), ("case_id", "INTEGER"), ("case_type", "VARCHAR(16) DEFAULT 'api'"),
                ("assertion_ref", "VARCHAR(256)"), ("entity_id", "INTEGER DEFAULT 0"),
                ("chunk_id", "INTEGER DEFAULT 0"), ("confidence", "FLOAT DEFAULT 0"),
                ("source_ref", "VARCHAR(256) DEFAULT ''"), ("status", "VARCHAR(16) DEFAULT 'active'"),
                ("created_at", "DATETIME"),
            ],
            "case_revisions": [
                ("case_id", "INTEGER"), ("case_type", "VARCHAR(16) DEFAULT 'api'"), ("kind", "VARCHAR(32)"),
                ("before", "JSON"), ("after", "JSON"), ("reason", "TEXT"),
                ("proposed_by", "VARCHAR(16) DEFAULT 'llm'"), ("status", "VARCHAR(16) DEFAULT 'draft'"),
                ("created_at", "DATETIME"),
            ],
        }
        # 五期 9 张全新表：同一幂等模式兜底（新库 create_all 完整建表，此处仅补存量缺列）。
        phase5_tables = {
            "data_factory_funcs": [
                ("name", "VARCHAR(128)"), ("category", "VARCHAR(64) DEFAULT ''"),
                ("builtin", "BOOLEAN DEFAULT 1"), ("description", "TEXT"),
                ("signature", "VARCHAR(256) DEFAULT ''"), ("example", "TEXT DEFAULT ''"),
                ("tags", "VARCHAR(256) DEFAULT ''"), ("favorite", "BOOLEAN DEFAULT 0"),
                ("expr", "TEXT"), ("created_at", "DATETIME"),
            ],
            "data_factory_history": [
                ("user_id", "VARCHAR(64) DEFAULT ''"), ("func_name", "VARCHAR(128)"),
                ("args", "JSON"), ("result", "TEXT"), ("created_at", "DATETIME"),
            ],
            "knowledge_feedback": [
                ("chunk_id", "INTEGER"), ("query", "VARCHAR(512) DEFAULT ''"),
                ("user_id", "VARCHAR(64) DEFAULT ''"), ("vote", "INTEGER DEFAULT 1"),
                ("created_at", "DATETIME"),
            ],
            "app_devices": [
                ("serial", "VARCHAR(128)"), ("name", "VARCHAR(128) DEFAULT ''"),
                ("platform", "VARCHAR(32) DEFAULT ''"), ("status", "VARCHAR(16) DEFAULT 'idle'"),
                ("capabilities", "JSON"), ("last_heartbeat_at", "DATETIME"), ("created_at", "DATETIME"),
            ],
            "app_cases": [
                ("project_id", "INTEGER"), ("name", "VARCHAR(128)"), ("steps", "JSON"),
                ("created_at", "DATETIME"), ("updated_at", "DATETIME"),
            ],
            "app_runs": [
                ("app_case_id", "INTEGER DEFAULT 0"), ("status", "VARCHAR(16) DEFAULT 'pending'"),
                ("result", "JSON"), ("created_at", "DATETIME"),
            ],
            "refresh_tokens": [
                ("user_id", "VARCHAR(64)"), ("token_hash", "VARCHAR(128)"),
                ("expires_at", "DATETIME"), ("revoked", "BOOLEAN DEFAULT 0"),
                ("created_at", "DATETIME"),
            ],
            "review_comments": [
                ("project_id", "INTEGER"), ("case_id", "INTEGER"),
                ("case_type", "VARCHAR(16) DEFAULT 'functional'"), ("parent_id", "INTEGER DEFAULT 0"),
                ("author", "VARCHAR(64)"), ("content", "TEXT"),
                ("template_type", "VARCHAR(32) DEFAULT ''"), ("created_at", "DATETIME"),
            ],
            "system_settings": [
                ("key", "VARCHAR(128)"), ("value", "TEXT"), ("category", "VARCHAR(64) DEFAULT ''"),
                ("enabled", "BOOLEAN DEFAULT 1"), ("updated_at", "DATETIME"),
            ],
        }
        # 六期 3 张全新表：同一幂等模式兜底（新库 create_all 完整建表，此处仅补存量缺列）。
        phase6_tables = {
            "ui_scripts": [
                ("project_id", "INTEGER"), ("name", "VARCHAR(200)"),
                ("language", "VARCHAR(16) DEFAULT 'python'"),
                ("framework", "VARCHAR(32) DEFAULT 'playwright'"),
                ("start_url", "VARCHAR(512) DEFAULT ''"), ("raw_content", "TEXT"),
                ("normalized_content", "TEXT"), ("locator_count", "INTEGER DEFAULT 0"),
                ("device_emulation", "VARCHAR(64) DEFAULT ''"),
                ("save_storage_state", "BOOLEAN DEFAULT 0"),
                ("health_status", "VARCHAR(16) DEFAULT 'unknown'"),
                ("content_hash", "VARCHAR(64) DEFAULT ''"), ("version", "INTEGER DEFAULT 1"),
                ("created_by", "VARCHAR(64) DEFAULT ''"), ("checkup", "JSON"),
                ("created_at", "DATETIME"), ("updated_at", "DATETIME"),
            ],
            "ui_script_runs": [
                ("script_id", "INTEGER"), ("version", "INTEGER DEFAULT 1"),
                ("engine", "VARCHAR(32) DEFAULT 'playwright'"),
                ("browser", "VARCHAR(32) DEFAULT 'chromium'"),
                ("headless", "BOOLEAN DEFAULT 1"),
                ("executor_type", "VARCHAR(16) DEFAULT 'local'"),
                ("status", "VARCHAR(16) DEFAULT 'pending'"),
                ("exit_code", "INTEGER"), ("logs", "TEXT"), ("failed_line", "INTEGER"),
                ("artifacts", "JSON"), ("duration_ms", "INTEGER DEFAULT 0"),
                ("trigger_type", "VARCHAR(16) DEFAULT 'manual'"),
                ("trigger_by", "VARCHAR(64) DEFAULT ''"), ("created_at", "DATETIME"),
            ],
            "ui_storage_states": [
                ("project_id", "INTEGER"), ("name", "VARCHAR(128)"),
                ("filename", "VARCHAR(256) DEFAULT ''"), ("encrypted_content", "TEXT"),
                ("created_at", "DATETIME"),
            ],
        }
        # P0 接口资产化：旧库补齐 AI 来源/评审、运行统计新列；新表由 create_all 创建。
        p0_tables = {
            "api_cases": [
                ("source", "JSON"), ("review", "JSON"), ("version", "INTEGER DEFAULT 1"),
                ("content_hash", "VARCHAR(64) DEFAULT ''"),
            ],
            "schedules": [
                ("params", "JSON"), ("last_result", "JSON"),
            ],
            "asset_runs": [
                ("task_id", "INTEGER"),
                ("error", "INTEGER DEFAULT 0"), ("timeout", "INTEGER DEFAULT 0"),
                ("skipped", "INTEGER DEFAULT 0"), ("blocked", "INTEGER DEFAULT 0"),
                ("passed_rate", "FLOAT DEFAULT 0"), ("gate", "JSON"), ("context", "JSON"),
            ],
        }
        # api_case_revisions/project_members 等缺失表已由 init_db 的
        # Base.metadata.create_all 按当前模型创建；这里只负责给已存在的旧表补列，
        # 不再维护一套 SQLite 专有 AUTOINCREMENT/DATETIME 建表 DDL。
        p2_tables = {
            # 仅兼容早期 P2 开发库；正式新库由 create_all 创建完整表。
            "scenario_evaluations": [("eval_metadata", "JSON")],
            "ui_cases": [
                ("version", "INTEGER DEFAULT 1"), ("content_hash", "VARCHAR(64) DEFAULT ''"),
                ("review", "JSON"), ("source", "JSON"), ("critical", "BOOLEAN DEFAULT 0"),
                ("requirement_ids", "JSON"), ("element_ids", "JSON"),
                ("api_setup_case_ids", "JSON"),
            ],
            "asset_runs": [
                ("parent_run_id", "INTEGER REFERENCES asset_runs(id) ON DELETE SET NULL"),
            ],
            "ui_suites": [("version", "INTEGER DEFAULT 1"), ("content_hash", "VARCHAR(64) DEFAULT ''"),
                          ("review", "JSON"), ("tags", "JSON"), ("critical", "BOOLEAN DEFAULT 0")],
            "api_environments": [
                ("environment_type", "VARCHAR(24) DEFAULT 'test'"),
                ("cleanup_allowed", "BOOLEAN DEFAULT 0"),
                ("cleanup_methods", "JSON"),
                ("cleanup_path_whitelist", "JSON"),
            ],
            "projects": [("test_data_policy", "JSON")],
            "cleanup_audits": [("rendered_path", "VARCHAR(512) DEFAULT ''")],
            "api_cases": [
                ("setup_steps", "JSON"), ("teardown_steps", "JSON"),
                ("cleanup_policy", "JSON"), ("required_variables", "JSON"),
                ("resource_plan", "JSON"),
            ],
        }
        all_tables = {**phase4_tables, **phase5_tables, **phase6_tables, **p0_tables, **p2_tables}
        for table, columns in all_tables.items():
            if not insp.has_table(table):
                continue  # 新库由 create_all 完整建表
            existing = {c["name"] for c in insp.get_columns(table)}
            with engine.begin() as conn:
                for col, coltype in columns:
                    if col not in existing:
                        if engine.dialect.name == "postgresql":
                            coltype = coltype.replace("DATETIME", "TIMESTAMP")
                            coltype = coltype.replace("BOOLEAN DEFAULT 1", "BOOLEAN DEFAULT TRUE")
                            coltype = coltype.replace("BOOLEAN DEFAULT 0", "BOOLEAN DEFAULT FALSE")
                        conn.execute(sa.text(f"ALTER TABLE {table} ADD COLUMN {col} {coltype}"))
        _add_missing_orm_columns(engine)
        _backfill_schedule_run_project(engine)
        _backfill_required_nulls(engine)
        _repair_api_case_revisions(engine)
    except Exception:
        # 不允许静默跳过迁移后继续以“新库已完整”的假象运行；旧库缺列会在首次
        # 查询时以更难诊断的方式爆炸，因此直接让启动/verify 失败并保留根因。
        raise


def get_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
