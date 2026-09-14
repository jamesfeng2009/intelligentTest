"""触发与 Webhook（T49）：PR 提交 / 合并 main / 每日定时 三种触发。

- 接收 webhook 事件（push / pull_request / schedule）
- 按 TriggerRule 匹配（repo + 事件 + 分支模式）→ 创建任务并进入队列
- 签名校验：配置 AI_TEST_WEBHOOK_SECRET 后强制校验（GitHub X-Hub-Signature-256
  或自定义 X-AI-Test-Token），防止伪造事件触发资源消耗型任务
"""
from __future__ import annotations

import hashlib
import hmac
import os

from sqlalchemy.orm import Session

from core.logging_setup import get_logger
from web.models import Repository, Task, TriggerRule
from web.queue import enqueue

logger = get_logger("webhook")


def verify_webhook_signature(headers, raw_body: bytes) -> str | None:
    """校验 webhook 签名。返回 None 表示通过，否则返回错误信息。

    未配置 AI_TEST_WEBHOOK_SECRET 时跳过校验（仅限演示/内网，记录 warning）。
    支持两种携带方式：
    - GitHub 标准：header `X-Hub-Signature-256: sha256=<HMAC-SHA256(secret, raw_body)>`
    - 自定义：header `X-AI-Test-Token: <secret>`（明文比较，供 CI 示例使用）
    """
    secret = os.environ.get("AI_TEST_WEBHOOK_SECRET", "").strip()
    if not secret:
        logger.warning("未配置 AI_TEST_WEBHOOK_SECRET，webhook 签名校验跳过（仅限演示/内网环境）")
        return None

    gh_sig = headers.get("x-hub-signature-256", "")
    if gh_sig:
        expected = "sha256=" + hmac.new(secret.encode(), raw_body or b"", hashlib.sha256).hexdigest()
        return None if hmac.compare_digest(gh_sig, expected) else "webhook 签名校验失败（X-Hub-Signature-256）"

    token = headers.get("x-ai-test-token", "")
    if token:
        return None if hmac.compare_digest(token, secret) else "webhook Token 校验失败（X-AI-Test-Token）"

    return "缺少 webhook 签名（已配置 AI_TEST_WEBHOOK_SECRET，请求需携带 X-Hub-Signature-256 或 X-AI-Test-Token）"


def dispatch_webhook(db: Session, event: str, repo_name: str, branch: str,
                     payload: dict | None = None) -> dict:
    """处理一次 webhook：返回创建的 task 列表。"""
    payload = payload or {}
    repo = db.query(Repository).filter_by(name=repo_name).first()
    if repo is None:
        return {"ok": False, "error": f"仓库 {repo_name} 未注册，忽略事件", "tasks": []}

    # 事件归一：pull_request → pr；push+main → merge；schedule → cron
    evt = event.lower()
    if evt == "pull_request":
        evt_type = "pr"
    elif evt == "push":
        evt_type = "merge" if branch in (repo.default_branch, "main", "master") else "pr"
    else:
        evt_type = "cron"

    rules = db.query(TriggerRule).filter_by(repo_id=repo.id, enabled=True).all()
    matched = [r for r in rules if r.trigger_type == evt_type]
    if not matched:
        return {"ok": True, "created": 0, "tasks": [], "note": f"无 {evt_type} 触发规则"}

    created_tasks = []
    for rule in matched:
        actions = rule.actions or ["whitebox"]
        task_type = "orchestrator" if "orchestrator" in actions or len(actions) > 1 else actions[0]
        requirement = (
            f"Webhook 触发回归（{evt_type} @ {repo_name}/{branch}）："
            + "；".join(f"{a} 回归验证" for a in actions)
        )
        task = Task(
            project_id=repo.project_id,
            repo_id=repo.id,
            title=f"[{evt_type}] {repo_name} {branch} 触发回归",
            task_type=task_type,
            requirement=requirement,
            scope=actions,
            status="pending",
            meta={"trigger": {"event": event, "branch": branch, "repo": repo_name}, "repo_path": repo.local_path},
        )
        db.add(task)
        db.flush()
        created_tasks.append(task.id)
        enqueue(task.id)
    db.commit()
    return {"ok": True, "created": len(created_tasks), "tasks": created_tasks, "repo": repo_name, "branch": branch}
