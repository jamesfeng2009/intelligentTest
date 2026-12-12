"""Pydantic 请求/响应模型。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


# ---------------- 项目 / 仓库 ----------------
class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str = ""


class ProjectOut(BaseModel):
    id: int
    name: str
    description: str
    test_data_policy: dict | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class RepositoryIn(BaseModel):
    project_id: int
    name: str
    url: str = ""
    local_path: str = ""
    default_branch: str = "main"
    language: str = "python"


class RepositoryOut(BaseModel):
    id: int
    project_id: int
    name: str
    url: str
    local_path: str
    default_branch: str
    language: str
    status: str
    created_at: datetime

    model_config = {"from_attributes": True}


# ---------------- 任务 ----------------
class TaskIn(BaseModel):
    project_id: int
    repo_id: int | None = None
    title: str = Field(min_length=1, max_length=200)
    task_type: str = "orchestrator"  # api/ui/whitebox/orchestrator
    requirement: str = ""
    scope: list[str] = ["api", "ui", "whitebox", "functional", "security"]
    meta: dict[str, Any] = Field(default_factory=dict)  # base_url/base_commit/target_commit/repo_path/ui_url
    llm_api_key: str | None = None  # 用户自填 LLM Key（仅本次任务生效，不入库）
    llm_base_url: str | None = None  # 用户选择的厂商网关地址（OpenAI 兼容），仅本次任务生效
    llm_model: str | None = None  # 用户指定的模型名，仅本次任务生效


class TaskOut(BaseModel):
    id: int
    project_id: int
    repo_id: int | None
    title: str
    task_type: str
    requirement: str
    scope: list
    status: str
    review_status: str
    meta: dict
    result: dict
    error: str
    trace_id: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    model_config = {"from_attributes": True}


class ReportOut(BaseModel):
    id: int
    task_id: int
    report_type: str
    summary: str
    passed: int
    failed: int
    total: int
    passed_rate: float
    detail: dict
    artifact_paths: list
    created_at: datetime

    model_config = {"from_attributes": True}


# ---------------- 知识库 ----------------
class KnowledgeUploadIn(BaseModel):
    project_id: int
    doc_type: str  # prd/api/cases/defects/checklist
    name: str
    content: str


class KnowledgeDocOut(BaseModel):
    id: int
    project_id: int
    doc_type: str
    name: str
    status: str
    chunk_count: int
    created_at: datetime

    model_config = {"from_attributes": True}


class RagQueryIn(BaseModel):
    project_id: int
    question: str
    top_k: int = 3
    doc_types: list[str] | None = None


class KnowledgeFeedbackIn(BaseModel):
    chunk_id: int
    query: str = ""
    vote: int = Field(...)  # 1=赞 / -1=踩
    user_id: str = ""


# ---------------- 评估 ----------------
class ReviewIn(BaseModel):
    status: str  # approved/rejected
    feedback: str = ""


class MetricOut(BaseModel):
    id: int
    project_id: int
    name: str
    value: float
    unit: str
    period: str
    meta: dict
    created_at: datetime

    model_config = {"from_attributes": True}


# ---------------- CI ----------------
class WebhookIn(BaseModel):
    event: str  # push / pull_request / schedule
    repo: str = ""
    branch: str = "main"
    payload: dict[str, Any] = Field(default_factory=dict)


# ---------------- 测试用例库（③） ----------------
class TestCaseIn(BaseModel):
    project_id: int
    repo_id: int | None = None
    case_type: str = "functional"  # api/ui/functional/unit
    title: str = Field(min_length=1, max_length=200)
    description: str = ""
    steps: list[str] = Field(default_factory=list)
    expected: str = ""
    automation_ref: str = ""
    status: str = "draft"
    priority: str = "P2"
    tags: list[str] = Field(default_factory=list)
    source: str = "manual"
    task_id: int | None = None


class TestCaseUpdateIn(BaseModel):
    """用例编辑请求（全可选，仅更新显式提供的字段，类型由 Pydantic 校验）。"""
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    steps: list[str] | None = None
    expected: str | None = None
    automation_ref: str | None = None
    status: str | None = None
    priority: str | None = None
    tags: list[str] | None = None
    case_type: str | None = None


class TestCaseOut(BaseModel):
    id: int
    project_id: int
    repo_id: int | None
    task_id: int | None
    case_type: str
    title: str
    description: str
    steps: list
    expected: str
    automation_ref: str
    status: str
    priority: str
    tags: list
    source: str
    created_by: str
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class CaseBatchIn(BaseModel):
    """把某次任务生成的用例批量收编进用例库。"""
    task_id: int | None = None
    project_id: int | None = None
    repo_id: int | None = None
    case_type: str = "functional"
    cases: list[dict[str, Any]] = Field(default_factory=list)
