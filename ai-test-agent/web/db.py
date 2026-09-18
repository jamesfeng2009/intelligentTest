"""数据库与会话管理。

开发默认 SQLite（零依赖、开箱即演示）；生产通过 DATABASE_URL 切换到 PostgreSQL。
对齐任务清单 T37：用户/项目/仓库/任务/报告/指标等模型。
"""
from __future__ import annotations

import os
from pathlib import Path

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


def init_db() -> None:
    from . import models  # noqa: F401  确保模型注册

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

    if not _database_url().startswith("postgresql"):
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

    if not _database_url().startswith("postgresql"):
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


def _migrate(engine) -> None:
    """轻量迁移：为已存在的表补充新列（SQLite 无原生 ALTER 语义，幂等处理）。"""
    import sqlalchemy as sa

    try:
        insp = sa.inspect(engine)
        if not insp.has_table("knowledge_chunks"):
            return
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
        all_tables = {**phase4_tables, **phase5_tables, **phase6_tables}
        for table, columns in all_tables.items():
            if not insp.has_table(table):
                continue  # 新库由 create_all 完整建表
            existing = {c["name"] for c in insp.get_columns(table)}
            with engine.begin() as conn:
                for col, coltype in columns:
                    if col not in existing:
                        try:
                            conn.execute(sa.text(f"ALTER TABLE {table} ADD COLUMN {col} {coltype}"))
                        except Exception:  # noqa: BLE001 单列失败不阻断其余
                            pass
    except Exception:  # noqa: BLE001 迁移失败不阻断启动（新库 create_all 已含新列）
        pass


def get_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
