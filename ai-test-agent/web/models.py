"""SQLAlchemy 模型（对齐任务清单 T37）。

用户 / 项目 / 仓库 / 任务 / 报告 / 知识库 / 评估 / 指标 / Agent 配置 / Webhook 规则。
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def _now() -> datetime:
    return datetime.now()


# ---------------- 用户与权限（T35 权限矩阵） ----------------
class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    role: Mapped[str] = mapped_column(String(32), default="viewer")  # admin/qa/developer/viewer
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)

    projects: Mapped[list["Project"]] = relationship(back_populates="owner")


# ---------------- 项目 / 仓库 ----------------
class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=True)
    gate_policy: Mapped[dict] = mapped_column(JSON, default=dict)
    gate_policy_revision: Mapped[int] = mapped_column(Integer, default=0)
    test_data_policy: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)

    owner: Mapped[User | None] = relationship(back_populates="projects")
    members: Mapped[list["ProjectMember"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    repositories: Mapped[list["Repository"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    tasks: Mapped[list["Task"]] = relationship(back_populates="project", cascade="all, delete-orphan")


class ProjectMember(Base):
    """项目成员；admin 为全局运维角色，其余用户必须是项目成员。"""
    __tablename__ = "project_members"
    __table_args__ = (UniqueConstraint("project_id", "username", name="uq_project_member"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    username: Mapped[str] = mapped_column(String(64), index=True)
    member_role: Mapped[str] = mapped_column(String(16), default="viewer")  # owner/editor/viewer
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)

    project: Mapped[Project] = relationship(back_populates="members")


class Repository(Base):
    __tablename__ = "repositories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    url: Mapped[str] = mapped_column(String(512), default="")
    local_path: Mapped[str] = mapped_column(String(512), default="")  # 本地白盒分析路径
    default_branch: Mapped[str] = mapped_column(String(64), default="main")
    language: Mapped[str] = mapped_column(String(32), default="python")  # python/javascript/typescript/go
    status: Mapped[str] = mapped_column(String(32), default="active")  # active/archived
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)

    project: Mapped[Project] = relationship(back_populates="repositories")
    tasks: Mapped[list["Task"]] = relationship(back_populates="repo")


# ---------------- 任务（T38） ----------------
class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    repo_id: Mapped[int | None] = mapped_column(ForeignKey("repositories.id", ondelete="SET NULL"), nullable=True)
    title: Mapped[str] = mapped_column(String(200))
    task_type: Mapped[str] = mapped_column(String(32), index=True)  # api/ui/whitebox/orchestrator
    requirement: Mapped[str] = mapped_column(Text, default="")
    scope: Mapped[list] = mapped_column(JSON, default=list)  # ["api","ui","whitebox"]
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    # pending → running → done / failed；done 后可进 review（人工复核）
    review_status: Mapped[str] = mapped_column(String(32), default="none")  # none/pending/approved/rejected
    meta: Mapped[dict] = mapped_column(JSON, default=dict)  # base_url/commits/repo_path/trigger...
    result: Mapped[dict] = mapped_column(JSON, default=dict)  # 汇总结果（summary/passed/failed/...）
    error: Mapped[str] = mapped_column(Text, default="")
    trace_id: Mapped[str] = mapped_column(String(64), default="")
    run_generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    worker_owner: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    project: Mapped[Project] = relationship(back_populates="tasks")
    repo: Mapped[Repository | None] = relationship(back_populates="tasks")
    reports: Mapped[list["Report"]] = relationship(back_populates="task", cascade="all, delete-orphan")


# ---------------- 报告（T34） ----------------
class Report(Base):
    __tablename__ = "reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    report_type: Mapped[str] = mapped_column(String(32))  # api/ui/whitebox/orchestrator
    summary: Mapped[str] = mapped_column(Text, default="")
    passed: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    passed_rate: Mapped[float] = mapped_column(Float, default=0.0)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)  # 完整结果（用例/变更函数/走查意见）
    artifact_paths: Mapped[list] = mapped_column(JSON, default=list)  # 报告/截图等产物链接
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)

    task: Mapped[Task] = relationship(back_populates="reports")


# ---------------- 知识库 RAG（T40-T43） ----------------
class KnowledgeDoc(Base):
    __tablename__ = "knowledge_docs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    doc_type: Mapped[str] = mapped_column(String(32), index=True)  # prd/api/cases/defects/checklist
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(32), default="processing")  # processing/ready/failed
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)

    chunks: Mapped[list["KnowledgeChunk"]] = relationship(back_populates="doc", cascade="all, delete-orphan")


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    doc_id: Mapped[int] = mapped_column(ForeignKey("knowledge_docs.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)
    content: Mapped[str] = mapped_column(Text)
    vector: Mapped[list] = mapped_column(JSON, default=list)  # embedding 向量（本地 TF-IDF 或模型向量）
    source: Mapped[str] = mapped_column(String(256), default="")
    doc_type: Mapped[str] = mapped_column(String(32), index=True, default="")
    parent_id: Mapped[int] = mapped_column(Integer, index=True, default=0)  # 0=父块/独立块；>0=子块所属父块
    is_parent: Mapped[bool] = mapped_column(Boolean, default=False)          # True=父块（仅存全文，不建向量）

    doc: Mapped[KnowledgeDoc] = relationship(back_populates="chunks")


# ---------------- 评估体系（T44-T48） ----------------
class EvalSample(Base):
    __tablename__ = "eval_samples"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    category: Mapped[str] = mapped_column(String(64), index=True)  # api_case/ui_script/whitebox_case
    title: Mapped[str] = mapped_column(String(200), default="")
    prompt: Mapped[str] = mapped_column(Text, default="")
    test_case: Mapped[str] = mapped_column(Text, default="")  # 模型生成的用例
    labels: Mapped[dict] = mapped_column(JSON, default=dict)  # 人工标注：coverage/correctness/stability
    graded: Mapped[dict] = mapped_column(JSON, default=dict)  # Grader 打分结果
    status: Mapped[str] = mapped_column(String(32), default="pending")  # pending/graded/reviewed
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ReviewTask(Base):
    __tablename__ = "review_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), nullable=True)
    sample_id: Mapped[int | None] = mapped_column(ForeignKey("eval_samples.id", ondelete="CASCADE"), nullable=True)
    kind: Mapped[str] = mapped_column(String(32), default="report")  # report/sample
    assignee: Mapped[str] = mapped_column(String(64), default="qa")
    status: Mapped[str] = mapped_column(String(32), default="pending")  # pending/reviewed
    feedback: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class TraceEntry(Base):
    __tablename__ = "trace_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trace_id: Mapped[str] = mapped_column(String(64), index=True)
    agent: Mapped[str] = mapped_column(String(64))
    step: Mapped[str] = mapped_column(String(128))
    level: Mapped[str] = mapped_column(String(16), default="info")  # info/warning/error
    input: Mapped[str] = mapped_column(Text, default="")
    output: Mapped[str] = mapped_column(Text, default="")
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)


class MetricSnapshot(Base):
    __tablename__ = "metric_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64), index=True)  # 覆盖率/采纳率/回归时长/问题发现率/缺陷逃逸率/闭环效率
    value: Mapped[float] = mapped_column(Float, default=0.0)
    unit: Mapped[str] = mapped_column(String(16), default="%")
    period: Mapped[str] = mapped_column(String(32), default="week")
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ---------------- Agent 配置（T35）与 Webhook（T49） ----------------
class AgentConfig(Base):
    __tablename__ = "agent_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # orchestrator/api/ui/whitebox/verifier
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    model: Mapped[str] = mapped_column(String(128), default="")
    harness: Mapped[dict] = mapped_column(JSON, default=dict)  # max_steps/approvals/guards...
    runner_kind: Mapped[str] = mapped_column(String(32), default="builtin")  # builtin=代码注册 / rule=UI 配置型
    rule_config: Mapped[dict] = mapped_column(JSON, default=dict)  # rule 型：{rule_type, rules, blockers}
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class TriggerRule(Base):
    __tablename__ = "trigger_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    repo_id: Mapped[int] = mapped_column(ForeignKey("repositories.id", ondelete="CASCADE"), index=True)
    trigger_type: Mapped[str] = mapped_column(String(32))  # pr/merge/cron
    pattern: Mapped[str] = mapped_column(String(256), default="*")  # 分支 glob
    actions: Mapped[list] = mapped_column(JSON, default=list)  # ["whitebox","api"]
    pr_actions: Mapped[list] = mapped_column(JSON, default=list)  # opened/synchronize/reopened；空=全部
    paths: Mapped[list] = mapped_column(JSON, default=list)  # 可选 fnmatch/glob；空=全部
    repo_pattern: Mapped[str] = mapped_column(String(256), default="*")  # 注册仓库内进一步匹配
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ---------------- 测试用例库（③：编写 / 管理 / 收编） ----------------
class TestCase(Base):
    __tablename__ = "test_cases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    repo_id: Mapped[int | None] = mapped_column(ForeignKey("repositories.id", ondelete="SET NULL"), nullable=True)
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True)
    case_type: Mapped[str] = mapped_column(String(32), index=True)  # api/ui/functional/unit
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    steps: Mapped[list] = mapped_column(JSON, default=list)        # 操作步骤列表
    expected: Mapped[str] = mapped_column(Text, default="")       # 预期结果
    automation_ref: Mapped[str] = mapped_column(String(512), default="")  # 脚本/产物引用
    status: Mapped[str] = mapped_column(String(32), default="draft", index=True)  # draft/ready/enabled/obsolete
    priority: Mapped[str] = mapped_column(String(8), default="P2")  # P0/P1/P2/P3
    tags: Mapped[list] = mapped_column(JSON, default=list)
    source: Mapped[str] = mapped_column(String(16), default="manual")  # manual/generated
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ---------------- 三期自动化产品化：UI 自动化（页面树 / 元素库 / 用例 / 套件） ----------------
class UiPage(Base):
    __tablename__ = "ui_pages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    parent_id: Mapped[int] = mapped_column(Integer, default=0)  # 0=根
    name: Mapped[str] = mapped_column(String(128))
    url: Mapped[str] = mapped_column(String(512), default="")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class UiElement(Base):
    __tablename__ = "ui_elements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    page_id: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(String(128))
    element_type: Mapped[str] = mapped_column(String(32), default="element")
    locator_type: Mapped[str] = mapped_column(String(32), default="css")
    locator_value: Mapped[str] = mapped_column(Text)
    timeout_ms: Mapped[int] = mapped_column(Integer, default=5000)
    force_actions: Mapped[list] = mapped_column(JSON, default=list)
    health: Mapped[dict] = mapped_column(JSON, default=dict)
    ref_count: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class UiCase(Base):
    __tablename__ = "ui_cases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    row_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    __mapper_args__ = {"version_id_col": row_version}
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    suite_id: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    engine: Mapped[str] = mapped_column(String(16), default="playwright")
    browser: Mapped[str] = mapped_column(String(32), default="chromium")
    steps: Mapped[list] = mapped_column(JSON, default=list)
    variables: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="draft")
    tags: Mapped[list] = mapped_column(JSON, default=list)
    version: Mapped[int] = mapped_column(Integer, default=1)
    content_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    review: Mapped[dict] = mapped_column(JSON, default=dict)
    source: Mapped[dict] = mapped_column(JSON, default=dict)
    critical: Mapped[bool] = mapped_column(Boolean, default=False)
    requirement_ids: Mapped[list] = mapped_column(JSON, default=list)
    element_ids: Mapped[list] = mapped_column(JSON, default=list)
    api_setup_case_ids: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class UiCaseRevision(Base):
    __tablename__ = "ui_case_revisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("ui_cases.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    before: Mapped[dict] = mapped_column(JSON, default=dict)
    after: Mapped[dict] = mapped_column(JSON, default=dict)
    diff: Mapped[str] = mapped_column(Text, default="")
    change_note: Mapped[str] = mapped_column(String(500), default="")
    changed_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class UiSuite(Base):
    __tablename__ = "ui_suites"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    case_ids: Mapped[list] = mapped_column(JSON, default=list)
    variables: Mapped[dict] = mapped_column(JSON, default=dict)
    pre_fail_skip: Mapped[bool] = mapped_column(Boolean, default=True)
    engine: Mapped[str] = mapped_column(String(16), default="playwright")
    version: Mapped[int] = mapped_column(Integer, default=1)
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    review: Mapped[dict] = mapped_column(JSON, default=dict)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    critical: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ---------------- 三期：运行记录 / 定时调度 / 通知 ----------------
class AssetRun(Base):
    __tablename__ = "asset_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    row_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    __mapper_args__ = {"version_id_col": row_version}
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    target_type: Mapped[str] = mapped_column(String(32))
    target_id: Mapped[int] = mapped_column(Integer)
    parent_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("asset_runs.id", ondelete="SET NULL"), nullable=True, index=True)
    engine: Mapped[str] = mapped_column(String(32), default="")
    browser: Mapped[str] = mapped_column(String(32), default="")
    status: Mapped[str] = mapped_column(String(16), default="running")
    total: Mapped[int] = mapped_column(Integer, default=0)
    passed: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[int] = mapped_column(Integer, default=0)
    timeout: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    blocked: Mapped[int] = mapped_column(Integer, default=0)
    passed_rate: Mapped[float] = mapped_column(Float, default=0.0)
    gate: Mapped[dict] = mapped_column(JSON, default=dict)
    context: Mapped[dict] = mapped_column(JSON, default=dict)
    steps: Mapped[list] = mapped_column(JSON, default=list)
    summary: Mapped[str] = mapped_column(Text, default="")
    trigger_type: Mapped[str] = mapped_column(String(16), default="manual")
    trigger_by: Mapped[str] = mapped_column(String(64), default="")
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ---------------- P1：Service Token、CI 批次与 Webhook 投递 ----------------
class ServiceToken(Base):
    """CI Service Token；只保存 SHA-256 哈希，明文仅创建时返回一次。"""
    __tablename__ = "service_tokens"
    __table_args__ = (UniqueConstraint("token_hash", name="uq_service_token_hash"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    token_prefix: Mapped[str] = mapped_column(String(24), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), index=True)
    scopes: Mapped[list] = mapped_column(JSON, default=lambda: ["ci:trigger", "ci:read"])
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class CiRun(Base):
    """一次 CI 触发批次；policy_snapshot 和 trigger_snapshot 均不含 secret。"""
    __tablename__ = "ci_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_uid: Mapped[str] = mapped_column(String(36), default=lambda: uuid.uuid4().hex,
                                         nullable=False, index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    trigger_source: Mapped[str] = mapped_column(String(32), default="ci")
    commit: Mapped[str] = mapped_column(String(128), default="")
    base_commit: Mapped[str] = mapped_column(String(128), default="")
    target_commit: Mapped[str] = mapped_column(String(128), default="")
    branch: Mapped[str] = mapped_column(String(256), default="")
    repo: Mapped[str] = mapped_column(String(256), default="")
    pr_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pr_url: Mapped[str] = mapped_column(String(512), default="")
    trigger_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    # 请求变量的加密副本，仅供后台执行解密；任何 API/日志/报告都不返回。
    execution_variables_enc: Mapped[str] = mapped_column(Text, default="")
    policy_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    gate: Mapped[dict] = mapped_column(JSON, default=dict)
    status_url: Mapped[str] = mapped_column(String(512), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    requested_by: Mapped[str] = mapped_column(String(64), default="")
    idempotency_key: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    worker_owner: Mapped[str] = mapped_column(String(128), default="")
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CiRunItem(Base):
    __tablename__ = "ci_run_items"
    __table_args__ = (UniqueConstraint("ci_run_id", "target_type", "target_id",
                                       name="uq_ci_run_target"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    row_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    __mapper_args__ = {"version_id_col": row_version}
    ci_run_id: Mapped[int] = mapped_column(ForeignKey("ci_runs.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    target_type: Mapped[str] = mapped_column(String(32))  # api_suite/api_case/ui_suite/ui_case
    target_id: Mapped[int] = mapped_column(Integer)
    target_name: Mapped[str] = mapped_column(String(200), default="")
    asset_version: Mapped[int] = mapped_column(Integer, default=1)
    content_fingerprint: Mapped[str] = mapped_column(String(64), default="")
    member_versions: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(16), default="queued")
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CiRunAttempt(Base):
    """每个 CI 目标的逐次执行；重试不覆盖首轮 AssetRun 与结论。"""
    __tablename__ = "ci_run_attempts"
    __table_args__ = (UniqueConstraint("ci_run_item_id", "attempt",
                                       name="uq_ci_run_item_attempt"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    row_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    __mapper_args__ = {"version_id_col": row_version}
    ci_run_id: Mapped[int] = mapped_column(ForeignKey("ci_runs.id", ondelete="CASCADE"), index=True)
    ci_run_item_id: Mapped[int] = mapped_column(ForeignKey("ci_run_items.id", ondelete="CASCADE"), index=True)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(16), default="running")
    category: Mapped[str] = mapped_column(String(32), default="")
    retryable: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str] = mapped_column(Text, default="")
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class CiIdempotencyKey(Base):
    """幂等记录；response 只保存首次批次 ID 和安全摘要，不保存请求 secret。"""
    __tablename__ = "ci_idempotency_keys"
    __table_args__ = (UniqueConstraint("project_id", "idempotency_key",
                                       name="uq_ci_idempotency_project_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), index=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    ci_run_id: Mapped[int] = mapped_column(Integer, index=True)
    token_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class RunArtifact(Base):
    __tablename__ = "run_artifacts"
    __table_args__ = (UniqueConstraint("run_id", "storage_path", name="uq_run_artifact_path"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("asset_runs.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(24), default="file")
    filename: Mapped[str] = mapped_column(String(255))
    storage_path: Mapped[str] = mapped_column(Text)
    content_type: Mapped[str] = mapped_column(String(128), default="application/octet-stream")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class CiAuditLog(Base):
    __tablename__ = "ci_audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer, index=True, default=0)
    token_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    action: Mapped[str] = mapped_column(String(64))
    result: Mapped[str] = mapped_column(String(32), default="")
    reason_code: Mapped[str] = mapped_column(String(64), default="")
    ci_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)


class WebhookDelivery(Base):
    __tablename__ = "webhook_deliveries"
    __table_args__ = (UniqueConstraint("delivery_id", name="uq_webhook_delivery_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    delivery_id: Mapped[str] = mapped_column(String(128), index=True)
    event_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    project_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    repo_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    event: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(32), default="received")
    reason: Mapped[str] = mapped_column(Text, default="")
    task_ids: Mapped[list] = mapped_column(JSON, default=list)
    request_meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WebhookEventDedup(Base):
    """同一事件内容的跨 delivery 重放去重；event_hash 不含 X-GitHub-Delivery。"""
    __tablename__ = "webhook_event_dedup"
    __table_args__ = (UniqueConstraint("event_hash", name="uq_webhook_event_hash"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_hash: Mapped[str] = mapped_column(String(64), index=True)
    delivery_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    task_ids: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(32), default="received")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)


class ScheduleRun(Base):
    __tablename__ = "schedule_runs"
    __table_args__ = (UniqueConstraint("schedule_id", "dedupe_key",
                                       name="uq_schedule_run_dedupe"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    schedule_id: Mapped[int] = mapped_column(ForeignKey("schedules.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int] = mapped_column(Integer, index=True)
    dedupe_key: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(24), default="scheduled", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str] = mapped_column(Text, default="")
    response: Mapped[dict] = mapped_column(JSON, default=dict)
    execution_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    fence: Mapped[int] = mapped_column(Integer, default=0)
    lease_owner: Mapped[str] = mapped_column(String(128), default="")
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    failure_notified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class Schedule(Base):
    __tablename__ = "schedules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    target_type: Mapped[str] = mapped_column(String(16))
    target_id: Mapped[int] = mapped_column(Integer)
    cron: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    last_result: Mapped[dict] = mapped_column(JSON, default=dict)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class NotifyChannel(Base):
    __tablename__ = "notify_channels"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(String(128))
    channel_type: Mapped[str] = mapped_column(String(16))
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class NotifyRule(Base):
    __tablename__ = "notify_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(String(200))
    channel_ids: Mapped[list] = mapped_column(JSON, default=list)
    on_success: Mapped[bool] = mapped_column(Boolean, default=True)
    on_failure: Mapped[bool] = mapped_column(Boolean, default=True)
    target_type: Mapped[str] = mapped_column(String(16), default="")
    target_id: Mapped[int] = mapped_column(Integer, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class NotifyRecord(Base):
    __tablename__ = "notify_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rule_id: Mapped[int] = mapped_column(Integer, default=0)
    channel_id: Mapped[int] = mapped_column(Integer, default=0)
    project_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    run_type: Mapped[str] = mapped_column(String(16), default="", index=True)
    run_id: Mapped[int] = mapped_column(Integer, default=0)
    task_event: Mapped[str] = mapped_column(String(16))
    delivered: Mapped[bool] = mapped_column(Boolean, default=False)
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ---------------- 三期：API 自动化（环境 / 接口库 / 用例 / 变量池） ----------------
class ApiEnvironment(Base):
    __tablename__ = "api_environments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    base_url: Mapped[str] = mapped_column(String(512), default="")
    headers: Mapped[dict] = mapped_column(JSON, default=dict)
    variables: Mapped[dict] = mapped_column(JSON, default=dict)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    environment_type: Mapped[str] = mapped_column(String(24), default="test")
    cleanup_allowed: Mapped[bool] = mapped_column(Boolean, default=False)
    cleanup_methods: Mapped[list] = mapped_column(JSON, default=lambda: ["DELETE"])
    cleanup_path_whitelist: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ApiEndpoint(Base):
    __tablename__ = "api_endpoints"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    folder: Mapped[str] = mapped_column(String(128), default="")
    name: Mapped[str] = mapped_column(String(200))
    method: Mapped[str] = mapped_column(String(8), default="GET")
    path: Mapped[str] = mapped_column(String(512))
    protocol: Mapped[str] = mapped_column(String(8), default="http")  # http/ws
    messages: Mapped[list] = mapped_column(JSON, default=list)  # WS 消息序列 [{send, expect_timeout, timeout_ms, assertions}]
    base_url: Mapped[str] = mapped_column(String(512), default="")
    headers: Mapped[dict] = mapped_column(JSON, default=dict)
    params: Mapped[list] = mapped_column(JSON, default=list)
    body: Mapped[dict] = mapped_column(JSON, default=dict)
    pre_script: Mapped[str] = mapped_column(Text, default="")
    post_script: Mapped[str] = mapped_column(Text, default="")
    assertions: Mapped[list] = mapped_column(JSON, default=list)
    extractors: Mapped[list] = mapped_column(JSON, default=list)
    description: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ApiCase(Base):
    __tablename__ = "api_cases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    row_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    __mapper_args__ = {"version_id_col": row_version}
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    endpoint_id: Mapped[int] = mapped_column(Integer, default=0)
    environment_id: Mapped[int] = mapped_column(Integer, default=0)
    steps: Mapped[list] = mapped_column(JSON, default=list)
    setup_steps: Mapped[list] = mapped_column(JSON, default=list)
    teardown_steps: Mapped[list] = mapped_column(JSON, default=list)
    cleanup_policy: Mapped[dict] = mapped_column(JSON, default=dict)
    required_variables: Mapped[list] = mapped_column(JSON, default=list)
    resource_plan: Mapped[dict] = mapped_column(JSON, default=dict)
    variables: Mapped[dict] = mapped_column(JSON, default=dict)
    pre_script: Mapped[str] = mapped_column(Text, default="")
    post_script: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="draft")
    tags: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[str] = mapped_column(String(64), default="")
    # P0：AI 生成来源、评审与乐观版本控制
    source: Mapped[dict] = mapped_column(JSON, default=dict)
    review: Mapped[dict] = mapped_column(JSON, default=dict)
    version: Mapped[int] = mapped_column(Integer, default=1)
    content_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ApiSpec(Base):
    """OpenAPI 规格快照；content 保存规范化后的原始文档（不保存拉取凭证）。"""
    __tablename__ = "api_specs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    source_type: Mapped[str] = mapped_column(String(16), default="upload")  # upload/url/endpoints/demo
    source_ref: Mapped[str] = mapped_column(String(1000), default="")
    version: Mapped[str] = mapped_column(String(64), default="")
    content_hash: Mapped[str] = mapped_column(String(64), index=True, default="")
    content: Mapped[dict] = mapped_column(JSON, default=dict)
    endpoint_count: Mapped[int] = mapped_column(Integer, default=0)
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ApiGenerationBatch(Base):
    """一次需求/OpenAPI 生成批次；items 保存原始 AI 用例与逐项转换状态。"""
    __tablename__ = "api_generation_batches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    spec_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    requirement: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    prompt_hash: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(24), default="draft")
    input_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    items: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ScenarioBatch(Base):
    """P2-01：需求 → 业务场景 → 可执行步骤的一次生成与校验快照。"""
    __tablename__ = "scenario_batches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    spec_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    requirement: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(128), default="mock-rule-v1")
    model_kind: Mapped[str] = mapped_column(String(16), default="mock")  # mock/real
    prompt_version: Mapped[str] = mapped_column(String(64), default="scenario-v1")
    prompt_hash: Mapped[str] = mapped_column(String(64), default="")
    dataset_version: Mapped[str] = mapped_column(String(64), default="")
    spec_hash: Mapped[str] = mapped_column(String(64), default="")
    knowledge_snapshot_hash: Mapped[str] = mapped_column(String(64), default="")
    retrieval: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(24), default="draft")
    scenarios: Mapped[list] = mapped_column(JSON, default=list)
    issues: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ScenarioEvaluation(Base):
    """固定数据集的一次可复现评测；指标与逐项结果均冻结，不暴露知识原文秘密。"""
    __tablename__ = "scenario_evaluations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    dataset_version: Mapped[str] = mapped_column(String(64), index=True)
    model: Mapped[str] = mapped_column(String(128), default="")
    model_kind: Mapped[str] = mapped_column(String(16), default="mock")
    prompt_version: Mapped[str] = mapped_column(String(64), default="")
    spec_hash: Mapped[str] = mapped_column(String(64), default="")
    knowledge_snapshot_hash: Mapped[str] = mapped_column(String(64), default="")
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
    results: Mapped[list] = mapped_column(JSON, default=list)
    eval_metadata: Mapped[dict] = mapped_column(JSON, default=dict)
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ApiAuthCredential(Base):
    """项目级 API 鉴权配置；secret 仅保存密文，列表/详情只返回掩码。"""
    __tablename__ = "api_auth_credentials"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    auth_type: Mapped[str] = mapped_column(String(32), default="none")  # none/bearer/api_key/login_token
    config_encrypted: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ApiSuite(Base):
    __tablename__ = "api_suites"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    environment_id: Mapped[int] = mapped_column(Integer, default=0)
    variables: Mapped[dict] = mapped_column(JSON, default=dict)
    fail_strategy: Mapped[str] = mapped_column(String(16), default="continue")  # continue/abort
    execution_mode: Mapped[str] = mapped_column(String(16), default="sequential")  # sequential
    status: Mapped[str] = mapped_column(String(16), default="enabled")
    tags: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ApiCaseRevision(Base):
    """API 用例已确认版本历史；回滚以新版本追加，不覆盖历史。"""
    __tablename__ = "api_case_revisions"
    __table_args__ = (UniqueConstraint("case_id", "version", name="uq_api_case_revision"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("api_cases.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer, index=True)
    before: Mapped[dict] = mapped_column(JSON, default=dict)
    after: Mapped[dict] = mapped_column(JSON, default=dict)
    diff: Mapped[str] = mapped_column(Text, default="")
    change_note: Mapped[str] = mapped_column(Text, default="")
    changed_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ApiSuiteCase(Base):
    __tablename__ = "api_suite_cases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    suite_id: Mapped[int] = mapped_column(ForeignKey("api_suites.id", ondelete="CASCADE"), index=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("api_cases.id", ondelete="RESTRICT"), index=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    critical: Mapped[bool] = mapped_column(Boolean, default=False)
    variables: Mapped[dict] = mapped_column(JSON, default=dict)


class CleanupAudit(Base):
    """清理授权与结果审计；只保存资源引用/路径模板，不保存秘密或完整请求。"""
    __tablename__ = "cleanup_audits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    case_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    run_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    actor: Mapped[str] = mapped_column(String(64), default="")
    environment_id: Mapped[int] = mapped_column(Integer, default=0)
    resource_kind: Mapped[str] = mapped_column(String(64), default="")
    resource_ref: Mapped[str] = mapped_column(String(256), default="")
    method: Mapped[str] = mapped_column(String(8), default="")
    path_template: Mapped[str] = mapped_column(String(512), default="")
    rendered_path: Mapped[str] = mapped_column(String(512), default="")
    decision: Mapped[str] = mapped_column(String(16), default="")  # allowed/rejected
    reason_code: Mapped[str] = mapped_column(String(64), default="")
    result: Mapped[str] = mapped_column(String(24), default="")  # passed/failed/error/skipped/rejected
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class TestDataResource(Base):
    """测试资源过期/清理状态；只保存不可逆资源摘要，不保存真实资源 ID。"""
    __tablename__ = "test_data_resources"
    __table_args__ = (UniqueConstraint("run_id", "resource_ref", name="uq_test_data_run_resource"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    case_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    run_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    environment_id: Mapped[int] = mapped_column(Integer, default=0)
    kind: Mapped[str] = mapped_column(String(64), default="")
    resource_ref: Mapped[str] = mapped_column(String(256), default="", index=True)
    state: Mapped[str] = mapped_column(String(24), default="active")  # active/cleaned
    cleanup_result: Mapped[str] = mapped_column(String(24), default="pending")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    cleaned_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)


class RequirementItem(Base):
    """P2-03：可版本化的需求条目；来源可追溯到 PRD 文档/分块。"""
    __tablename__ = "trace_requirements"
    __table_args__ = (UniqueConstraint("project_id", "req_key", name="uq_trace_requirement_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    req_key: Mapped[str] = mapped_column(String(128))
    title: Mapped[str] = mapped_column(String(300), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    source_doc_id: Mapped[int] = mapped_column(Integer, default=0)
    source_ref: Mapped[str] = mapped_column(String(512), default="")
    version: Mapped[str] = mapped_column(String(64), default="1")
    content_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    status: Mapped[str] = mapped_column(String(24), default="active")  # active/changed/archived
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class TraceLink(Base):
    """需求/接口/场景/用例版本/套件/运行/缺陷的确定性追溯边。"""
    __tablename__ = "trace_links"
    __table_args__ = (UniqueConstraint("project_id", "link_key", name="uq_trace_link_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    link_key: Mapped[str] = mapped_column(String(64), index=True)
    link_type: Mapped[str] = mapped_column(String(40), index=True)
    requirement_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    endpoint_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    scenario_batch_id: Mapped[int] = mapped_column(Integer, default=0)
    scenario_key: Mapped[str] = mapped_column(String(160), default="")
    case_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    case_version: Mapped[int] = mapped_column(Integer, default=0)
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    suite_id: Mapped[int] = mapped_column(Integer, default=0)
    run_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    defect_ref: Mapped[str] = mapped_column(String(256), default="")
    spec_id: Mapped[int] = mapped_column(Integer, default=0)
    spec_hash: Mapped[str] = mapped_column(String(64), default="")
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ChangeImpact(Base):
    """规格/需求变更影响；items 中每个用例需人工复核，不改写用例内容。"""
    __tablename__ = "trace_change_impacts"
    __table_args__ = (UniqueConstraint("project_id", "analysis_key", name="uq_trace_impact_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    analysis_key: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(24), default="spec")
    requirement_id: Mapped[int] = mapped_column(Integer, default=0)
    base_spec_id: Mapped[int] = mapped_column(Integer, default=0)
    target_spec_id: Mapped[int] = mapped_column(Integer, default=0)
    base_hash: Mapped[str] = mapped_column(String(64), default="")
    target_hash: Mapped[str] = mapped_column(String(64), default="")
    changes: Mapped[list] = mapped_column(JSON, default=list)
    items: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(24), default="pending")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ApiVariablePool(Base):
    __tablename__ = "api_variable_pool"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    environment_id: Mapped[int] = mapped_column(Integer, default=0)
    key: Mapped[str] = mapped_column(String(128), index=True)
    value: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(32), default="manual")
    ref_from: Mapped[str] = mapped_column(String(256), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ---------------- 三期：根因分析 ----------------
class RootCause(Base):
    __tablename__ = "root_causes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    run_id: Mapped[int] = mapped_column(Integer, default=0)
    failure_ref: Mapped[str] = mapped_column(String(256), default="")
    classification: Mapped[str] = mapped_column(String(64), default="")
    root_cause: Mapped[str] = mapped_column(Text, default="")
    fix_suggestion: Mapped[str] = mapped_column(Text, default="")
    related_defect_ids: Mapped[list] = mapped_column(JSON, default=list)
    llm_raw: Mapped[str] = mapped_column(Text, default="")
    human_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ---------------- 四期：智能层（对话 / 记忆 / MCP / 待办动作） ----------------
class ChatSession(Base):
    __tablename__ = "chat_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    messages: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ChatMemory(Base):
    __tablename__ = "chat_memories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    topic: Mapped[str] = mapped_column(String(128), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    priority: Mapped[int] = mapped_column(Integer, default=0)
    source: Mapped[str] = mapped_column(String(64), default="user")  # user/agent/system
    access_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    # 每用户上限 100 条，priority + LRU 淘汰


class McpServer(Base):
    __tablename__ = "mcp_servers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    transport: Mapped[str] = mapped_column(String(16), default="stdio")  # stdio/sse/http
    endpoint: Mapped[str] = mapped_column(String(512), default="")
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_status: Mapped[str] = mapped_column(String(32), default="")
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class PendingAction(Base):
    __tablename__ = "pending_actions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tool_name: Mapped[str] = mapped_column(String(64))
    args: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft/approved/rejected/executed
    result_ref: Mapped[str] = mapped_column(String(256), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 写工具草稿 → 人工确认 → 执行


# ---------------- 四期：智能层（业务实体 / 断言血缘 / 用例修订） ----------------
class BusinessEntity(Base):
    __tablename__ = "business_entities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    etype: Mapped[str] = mapped_column(String(32), default="")
    relations: Mapped[list] = mapped_column(JSON, default=list)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft/published/deprecated
    source_doc_id: Mapped[int] = mapped_column(Integer, default=0)
    source_chunk_id: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class AssertionLineage(Base):
    __tablename__ = "assertion_lineage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    case_id: Mapped[int] = mapped_column(Integer, index=True)
    case_type: Mapped[str] = mapped_column(String(16), default="api")  # api/ui/functional
    assertion_ref: Mapped[str] = mapped_column(String(256), default="")
    entity_id: Mapped[int] = mapped_column(Integer, default=0)
    chunk_id: Mapped[int] = mapped_column(Integer, default=0)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    source_ref: Mapped[str] = mapped_column(String(256), default="")
    status: Mapped[str] = mapped_column(String(16), default="active")  # active/pending_review
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class CaseRevision(Base):
    __tablename__ = "case_revisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer, default=0, nullable=False, index=True)
    case_id: Mapped[int] = mapped_column(Integer, index=True)
    case_type: Mapped[str] = mapped_column(String(16), default="api")  # api/ui/functional
    kind: Mapped[str] = mapped_column(String(32), default="")
    before: Mapped[dict] = mapped_column(JSON, default=dict)
    after: Mapped[dict] = mapped_column(JSON, default=dict)
    reason: Mapped[str] = mapped_column(Text, default="")
    proposed_by: Mapped[str] = mapped_column(String(16), default="llm")  # llm/human
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft/approved/rejected
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ---------------- 五期：数据工厂 / 知识反馈 / App 设备用例运行 ----------------
class DataFactoryFunc(Base):
    __tablename__ = "data_factory_funcs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    category: Mapped[str] = mapped_column(String(64), default="")
    builtin: Mapped[bool] = mapped_column(Boolean, default=True)
    description: Mapped[str] = mapped_column(Text, default="")
    signature: Mapped[str] = mapped_column(String(256), default="")
    example: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[str] = mapped_column(String(256), default="")
    favorite: Mapped[bool] = mapped_column(Boolean, default=False)
    expr: Mapped[str] = mapped_column(Text, default="")  # 自定义函数表达式（builtin=False 时使用）
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class DataFactoryHistory(Base):
    __tablename__ = "data_factory_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), default="")
    func_name: Mapped[str] = mapped_column(String(128))
    args: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class KnowledgeFeedback(Base):
    __tablename__ = "knowledge_feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chunk_id: Mapped[int] = mapped_column(Integer, index=True)
    query: Mapped[str] = mapped_column(String(512), default="")
    user_id: Mapped[str] = mapped_column(String(64), default="")
    vote: Mapped[int] = mapped_column(Integer, default=1)  # 1=赞 / -1=踩
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ---------------- 五期：App 设备 / 用例 / 运行 ----------------
class AppDevice(Base):
    __tablename__ = "app_devices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    serial: Mapped[str] = mapped_column(String(128), unique=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    platform: Mapped[str] = mapped_column(String(32), default="")
    status: Mapped[str] = mapped_column(String(16), default="idle")  # idle/busy/offline
    capabilities: Mapped[dict] = mapped_column(JSON, default=dict)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class AppCase(Base):
    __tablename__ = "app_cases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    steps: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class AppRun(Base):
    __tablename__ = "app_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_case_id: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ---------------- 五期：认证令牌 / 评审评论 / 系统设置 ----------------
class RefreshToken(Base):
    __tablename__ = "refresh_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ReviewComment(Base):
    __tablename__ = "review_comments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    case_id: Mapped[int] = mapped_column(Integer, index=True)
    case_type: Mapped[str] = mapped_column(String(16), default="functional")  # 原始兼容类型
    asset_type: Mapped[str] = mapped_column(String(16), default="", index=True)  # api_case/ui_case/test_case
    parent_id: Mapped[int] = mapped_column(Integer, default=0)
    author: Mapped[str] = mapped_column(String(64))
    content: Mapped[str] = mapped_column(Text, default="")
    template_type: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class SystemSetting(Base):
    __tablename__ = "system_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(128), unique=True)
    value: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(64), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ---------------- 六期：UI 脚本 / 运行 / 存储态 ----------------
class UiScript(Base):
    __tablename__ = "ui_scripts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    language: Mapped[str] = mapped_column(String(16), default="python")  # python/javascript/typescript
    framework: Mapped[str] = mapped_column(String(32), default="playwright")
    start_url: Mapped[str] = mapped_column(String(512), default="")
    raw_content: Mapped[str] = mapped_column(Text, default="")
    normalized_content: Mapped[str] = mapped_column(Text, default="")
    locator_count: Mapped[int] = mapped_column(Integer, default=0)
    device_emulation: Mapped[str] = mapped_column(String(64), default="")
    save_storage_state: Mapped[bool] = mapped_column(Boolean, default=False)
    health_status: Mapped[str] = mapped_column(String(16), default="unknown")  # unknown/healthy/warn/risky
    content_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_by: Mapped[str] = mapped_column(String(64), default="")
    checkup: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class UiScriptRun(Base):
    __tablename__ = "ui_script_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    script_id: Mapped[int] = mapped_column(Integer, index=True)
    stream_key: Mapped[str] = mapped_column(String(36), default="", nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    engine: Mapped[str] = mapped_column(String(32), default="playwright")
    browser: Mapped[str] = mapped_column(String(32), default="chromium")
    headless: Mapped[bool] = mapped_column(Boolean, default=True)
    executor_type: Mapped[str] = mapped_column(String(16), default="local")  # local/k8s
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/running/passed/failed/skipped/error
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    logs: Mapped[str] = mapped_column(Text, default="")
    failed_line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    artifacts: Mapped[dict] = mapped_column(JSON, default=dict)  # 截图/视频路径
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    trigger_type: Mapped[str] = mapped_column(String(16), default="manual")  # manual/schedule
    trigger_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class UiStorageState(Base):
    __tablename__ = "ui_storage_states"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    filename: Mapped[str] = mapped_column(String(256), default="")
    encrypted_content: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
