"""GitHub Webhook 归一化、安全校验、规则解释与任务幂等分发。

原始 body 的 HMAC 必须由路由在 JSON 解析前校验；delivery 唯一约束是并发幂等的
最终防线。request_meta 只保存白名单元数据，绝不保存签名、token 或完整 payload。
"""
from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import os
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.logging_setup import get_logger
from web import models as m
from web.models import Repository, Task, TriggerRule, WebhookDelivery, WebhookEventDedup
from web.queue import enqueue

logger = get_logger("webhook")

MAX_PAYLOAD_BYTES = 1024 * 1024
REPLAY_WINDOW_SECONDS = 300
_COMMIT_FIELDS = ("base_commit", "target_commit", "commit", "before", "after")


class WebhookError(ValueError):
    def __init__(self, message: str, code: str = "webhook_rejected", status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def webhook_secret() -> str:
    return os.environ.get("AI_TEST_WEBHOOK_SECRET", "").strip()


def allow_unsigned() -> bool:
    return os.environ.get("AI_TEST_WEBHOOK_ALLOW_UNSIGNED", "").strip().lower() in ("1", "true", "yes")


def verify_webhook_signature(headers, raw_body: bytes) -> str | None:
    """兼容旧调用：返回 None 表示通过；新路由使用 require_webhook_security。"""
    secret = webhook_secret()
    if not secret:
        if allow_unsigned():
            logger.warning("显式允许未签名 webhook（仅限开发模式）")
            return None
        return "未配置 AI_TEST_WEBHOOK_SECRET，且未显式允许未签名请求"
    gh_sig = headers.get("x-hub-signature-256", "")
    if gh_sig:
        expected = "sha256=" + hmac.new(secret.encode(), raw_body or b"", hashlib.sha256).hexdigest()
        return None if hmac.compare_digest(gh_sig, expected) else "webhook 签名校验失败（X-Hub-Signature-256）"
    token = headers.get("x-ai-test-token", "")
    if token:
        return None if hmac.compare_digest(token, secret) else "webhook Token 校验失败（X-AI-Test-Token）"
    return "缺少 webhook 签名"


def require_webhook_security(headers, raw_body: bytes) -> None:
    secret = webhook_secret()
    if not secret:
        if allow_unsigned():
            return
        raise WebhookError("Webhook 未安全配置：拒绝接收", "webhook_secret_required", 503)
    error = verify_webhook_signature(headers, raw_body)
    if error:
        raise WebhookError(error, "invalid_signature", 401)
    content_type = (headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type and content_type != "application/json":
        raise WebhookError("Content-Type 必须为 application/json", "invalid_content_type", 415)
    event = (headers.get("x-github-event") or "").strip().lower()
    if event and event not in ("push", "pull_request", "ping"):
        raise WebhookError(f"不支持的 GitHub event: {event}", "unsupported_event", 400)
    delivery = (headers.get("x-github-delivery") or "").strip()
    if delivery and len(delivery) > 128:
        raise WebhookError("X-GitHub-Delivery 过长", "invalid_delivery", 400)
    timestamp = headers.get("x-github-timestamp") or headers.get("x-hub-timestamp")
    if timestamp:
        _check_timestamp(str(timestamp))


def _check_timestamp(raw: str) -> None:
    try:
        value = float(raw)
        if value > 10_000_000_000:
            value /= 1000.0
        age = abs(datetime.now(timezone.utc).timestamp() - value)
    except (TypeError, ValueError):
        raise WebhookError("时间戳必须是 Unix 秒/毫秒", "invalid_timestamp", 401)
    window = int(os.environ.get("AI_TEST_WEBHOOK_REPLAY_WINDOW", REPLAY_WINDOW_SECONDS))
    if age > max(30, window):
        raise WebhookError("webhook 时间戳超出重放窗口", "stale_timestamp", 401)


def normalize_event(event: str, body: dict[str, Any], query: dict[str, Any] | None = None) -> dict[str, Any]:
    query = query or {}
    payload = body.get("payload") if isinstance(body.get("payload"), dict) else body
    repository = body.get("repository") if isinstance(body.get("repository"), dict) else {}
    pr = payload.get("pull_request") if isinstance(payload.get("pull_request"), dict) else {}
    pr_base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    pr_head = pr.get("head") if isinstance(pr.get("head"), dict) else {}

    event_name = str(event or body.get("event") or query.get("event") or "").strip().lower()
    if event_name == "pull_request":
        evt_type = "pr"
    elif event_name == "push":
        ref = str(body.get("ref") or payload.get("ref") or "")
        branch = str(body.get("branch") or payload.get("branch") or "")
        if not branch and ref.startswith("refs/heads/"):
            branch = ref.removeprefix("refs/heads/")
        evt_type = "merge" if branch in ("main", "master") else "pr"
    elif event_name in ("schedule", "cron"):
        evt_type = "cron"
    elif event_name == "ping":
        evt_type = "ping"
    else:
        evt_type = "unknown"

    repo_name = str(body.get("repo") or body.get("repo_path") or
                    repository.get("full_name") or repository.get("name") or "").strip()
    branch = str(body.get("branch") or payload.get("branch") or pr_head.get("ref") or
                 pr_base.get("ref") or "").strip()
    if not branch and event_name == "push":
        ref = str(body.get("ref") or payload.get("ref") or "")
        branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ref
    if event_name == "push" and not branch:
        branch = str(query.get("branch") or "")

    base_commit = str(body.get("base_commit") or payload.get("base_commit") or
                      pr_base.get("sha") or body.get("before") or payload.get("before") or "")[:128]
    target_commit = str(body.get("target_commit") or body.get("commit") or
                        payload.get("target_commit") or pr_head.get("sha") or
                        body.get("after") or payload.get("after") or "")[:128]
    pr_number = body.get("pr_number") or payload.get("pr_number") or body.get("number") or pr.get("number")
    if event_name != "pull_request":
        pr_number = None
    try:
        from ci.runner import strict_id
        pr_number = strict_id(pr_number, "pr_number") if pr_number is not None else None
    except Exception:
        raise WebhookError("pr_number 必须是有效范围内的正整数", "invalid_pr_number")
    pr_url = str(body.get("pr_url") or payload.get("pr_url") or pr.get("html_url") or "")[:512]
    sender = body.get("sender") if isinstance(body.get("sender"), dict) else {}
    sender_name = str(sender.get("login") or body.get("sender_name") or "")[:128]
    action = str(body.get("action") or payload.get("action") or "")[:64]
    changed_files = body.get("changed_files") or payload.get("changed_files") or []
    if not isinstance(changed_files, list):
        changed_files = []
    return {"event": event_name, "event_type": evt_type, "repo": repo_name, "branch": branch,
            "action": action, "base_commit": base_commit, "target_commit": target_commit,
            "pr_number": pr_number, "pr_url": pr_url, "sender": sender_name,
            "changed_files": [str(x) for x in changed_files][:500],
            "delivery_id": str(body.get("delivery_id") or query.get("delivery_id") or "")[:128],
            "installation_id": repository.get("id") or "",
            "ref": str(body.get("ref") or payload.get("ref") or "")[:256]}


def _glob_match(value: str, pattern: str) -> bool:
    value, pattern = value or "", pattern or "*"
    if pattern in ("", "*", "**"):
        return True
    # fnmatch 支持 refs/heads/main 与 release/*；**/ 也按普通通配兼容常见配置。
    return fnmatch.fnmatchcase(value, pattern) or fnmatch.fnmatchcase(value, f"refs/heads/{pattern}")


def explain_rule(rule: TriggerRule, normalized: dict[str, Any], repo: Repository) -> dict[str, Any]:
    reasons = []
    if not rule.enabled:
        reasons.append("rule_disabled")
    if rule.trigger_type != normalized["event_type"]:
        reasons.append(f"trigger_type:{rule.trigger_type}!={normalized['event_type']}")
    if not _glob_match(normalized["repo"], rule.repo_pattern or "*"):
        reasons.append(f"repo_pattern_mismatch:{rule.repo_pattern}")
    if normalized["event_type"] != "cron" and not _glob_match(normalized["branch"], rule.pattern or "*"):
        reasons.append(f"branch_pattern_mismatch:{rule.pattern}")
    pr_actions = rule.pr_actions or []
    if normalized["event"] == "pull_request" and pr_actions and normalized["action"] not in pr_actions:
        reasons.append(f"pr_action_mismatch:{normalized['action'] or 'missing'}")
    paths = rule.paths or []
    if paths and normalized["changed_files"]:
        matched = any(fnmatch.fnmatchcase(path, pattern) or
                      any(path.startswith(pattern.rstrip("/") + "/") for pattern in paths)
                      for path in normalized["changed_files"] for pattern in paths)
        if not matched:
            reasons.append("paths_mismatch")
    elif paths and not normalized["changed_files"]:
        # 未提供文件列表时不能猜测 paths 命中；明确 ignored，避免错误触发。
        reasons.append("paths_unavailable")
    return {"rule_id": rule.id, "matched": not reasons, "reasons": reasons or ["matched"]}


def _event_hash(normalized: dict[str, Any], raw_body: bytes) -> str:
    canonical = json.dumps({k: normalized.get(k) for k in
                            ("event", "repo", "action", "base_commit", "target_commit",
                             "pr_number", "branch")}, sort_keys=True,
                           ensure_ascii=False, separators=(",", ":"))
    # body 上限 1MiB；必须哈希完整内容，否则同一 delivery 尾部被修改会绕过冲突检测。
    digest = hashlib.sha256((canonical + "|").encode() + raw_body).hexdigest()
    return digest


def _get_or_create_delivery(db: Session, normalized: dict[str, Any], raw_body: bytes,
                            delivery_id: str) -> tuple[WebhookDelivery | None, bool, str]:
    """返回 (delivery, duplicate, dedupe_policy)。

    delivery 唯一键解决同一投递重试；独立 event hash 解决更换 X-GitHub-Delivery
    的签名 body 重放。两者都在数据库唯一约束上兜底并发。
    """
    event_hash = _event_hash(normalized, raw_body)
    if delivery_id:
        existing = db.query(WebhookDelivery).filter_by(delivery_id=delivery_id).first()
        if existing:
            if existing.event_hash and existing.event_hash != event_hash:
                raise WebhookError("同一 X-GitHub-Delivery 不能对应不同事件内容",
                                   "delivery_payload_conflict", 409)
            return existing, True, "x-github-delivery"
    event_row = db.query(m.WebhookEventDedup).filter_by(event_hash=event_hash).first()
    if event_row:
        delivery = db.query(WebhookDelivery).filter_by(delivery_id=event_row.delivery_id).first()
        if delivery is None:
            delivery = WebhookDelivery(delivery_id=delivery_id or ("event-" + event_hash[:32]),
                                       event_hash=event_hash, event=normalized["event"],
                                       status=event_row.status, task_ids=event_row.task_ids)
            db.add(delivery)
            try:
                db.flush(); db.commit()
            except IntegrityError:
                db.rollback()
                delivery = db.query(WebhookDelivery).filter_by(delivery_id=delivery.delivery_id).first()
        return delivery, True, "event-hash"
    key = delivery_id or ("event-" + event_hash[:48])
    existing = db.query(WebhookDelivery).filter_by(delivery_id=key).first()
    if existing:
        return existing, True, "x-github-delivery"
    row = WebhookDelivery(delivery_id=key, event_hash=event_hash,
                          event=normalized["event"], status="received",
                          request_meta={"repo": normalized["repo"], "branch": normalized["branch"],
                                        "action": normalized["action"],
                                        "pr_number": normalized["pr_number"]})
    event_row = m.WebhookEventDedup(event_hash=event_hash, delivery_id=key, status="received")
    db.add_all([row, event_row])
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        existing = db.query(WebhookDelivery).filter_by(delivery_id=key).first()
        event_row = db.query(m.WebhookEventDedup).filter_by(event_hash=event_hash).first()
        if existing is not None:
            if existing.event_hash and existing.event_hash != event_hash:
                raise WebhookError("同一 X-GitHub-Delivery 不能对应不同事件内容",
                                   "delivery_payload_conflict", 409)
            return existing, True, "x-github-delivery"
        if event_row is not None:
            delivery = db.query(WebhookDelivery).filter_by(delivery_id=event_row.delivery_id).first()
            return delivery, True, "event-hash"
        raise
    return row, False, "delivery+event-hash"


def dispatch_webhook(db: Session, event: str, repo_name: str, branch: str,
                     payload: dict | None = None, *, raw_body: bytes = b"",
                     headers: Any = None, query: dict[str, Any] | None = None) -> dict:
    """处理一次已通过安全校验的事件并创建任务。

    为兼容旧调用，单独传 event/repo_name/branch/payload 也可使用；HTTP 路由会
    传入完整 body 归一化所需的 headers/query/raw_body。
    """
    payload = payload or {}
    body = dict(payload)
    body.setdefault("event", event)
    body.setdefault("repo", repo_name)
    body.setdefault("branch", branch)
    normalized = normalize_event(event, body, query)
    if headers is not None:
        normalized["delivery_id"] = normalized["delivery_id"] or \
            str(headers.get("x-github-delivery") or "")[:128]
    if normalized["event"] == "ping":
        return {"ok": True, "created": 0, "tasks": [], "matched": False, "ignored_reason": "ping"}
    if normalized["event_type"] == "unknown":
        raise WebhookError(f"不支持的事件: {normalized['event']}", "unsupported_event")

    raw_bytes = raw_body or json.dumps(body, ensure_ascii=False).encode()
    event_hash = _event_hash(normalized, raw_bytes)
    delivery, duplicate, dedup_policy = _get_or_create_delivery(
        db, normalized, raw_bytes, normalized["delivery_id"])
    if duplicate:
        return {"ok": True, "created": 0, "duplicate": True,
                "tasks": delivery.task_ids if delivery else [],
                "task_ids": delivery.task_ids if delivery else [],
                "delivery_id": delivery.delivery_id if delivery else normalized["delivery_id"],
                "status": delivery.status if delivery else "duplicate",
                "dedup_policy": dedup_policy,
                "note": "相同 delivery 或相同事件内容已处理；不同 delivery 的重放不会重复建任务"}

    repo = db.query(Repository).filter_by(name=normalized["repo"]).first()
    if repo is None and "/" in normalized["repo"]:
        repo = db.query(Repository).filter_by(url=normalized["repo"]).first()
    if repo is None:
        if delivery:
            delivery.status, delivery.reason, delivery.processed_at = "ignored", "unknown_repository", datetime.now()
            db.commit()
        return {"ok": False, "created": 0, "tasks": [], "matched": False,
                "code": "unknown_repository", "ignored_reason": "unknown_repository",
                "error": f"仓库 {normalized['repo']} 未注册，忽略事件"}

    rules = db.query(TriggerRule).filter_by(repo_id=repo.id, enabled=True).all()
    explanations = [explain_rule(rule, normalized, repo) for rule in rules]
    matched_rules = [rule for rule, explanation in zip(rules, explanations) if explanation["matched"]]
    result = {"ok": True, "repo": normalized["repo"], "branch": normalized["branch"],
              "event": normalized["event"], "action": normalized["action"],
              "commit": normalized["target_commit"], "base_commit": normalized["base_commit"],
              "target_commit": normalized["target_commit"], "pr_number": normalized["pr_number"],
              "rule_results": explanations, "matched_rules": [r.id for r in matched_rules],
              "dedup_policy": dedup_policy}
    if not matched_rules:
        result.update(created=0, tasks=[], task_ids=[], matched=False,
                      ignored_reason="no_matching_rule")
        if delivery:
            delivery.project_id, delivery.repo_id = repo.project_id, repo.id
            delivery.status, delivery.reason, delivery.processed_at = "ignored", "no_matching_rule", datetime.now()
            db.commit()
        return result

    # 白盒/差异分析必须明确版本；缺失时不能回退到工作区当前 HEAD。
    missing_commit = []
    if not normalized["target_commit"]:
        missing_commit.append("target_commit")
    if any("whitebox" in (r.actions or []) for r in matched_rules) and not normalized["base_commit"]:
        missing_commit.append("base_commit")
    if missing_commit:
        result.update(created=0, tasks=[], task_ids=[], matched=True, blocked=True,
                      code="missing_commit", missing_commit=missing_commit,
                      ignored_reason="missing_commit",
                      note="缺少必需 commit，未创建可能读取错误版本的任务")
        if delivery:
            delivery.project_id, delivery.repo_id = repo.project_id, repo.id
            delivery.status, delivery.reason = "blocked", "missing_commit:" + ",".join(missing_commit)
            delivery.processed_at = datetime.now()
            db.commit()
        return result

    created_tasks = []
    for rule in matched_rules:
        actions = rule.actions or ["whitebox"]
        task_type = "orchestrator" if "orchestrator" in actions or len(actions) > 1 else actions[0]
        trigger = {**normalized, "rule_id": rule.id, "delivery_id": delivery.delivery_id if delivery else ""}
        meta = {"trigger": trigger, "repo_path": repo.local_path,
                "repo": normalized["repo"], "branch": normalized["branch"],
                "base_commit": normalized["base_commit"],
                "target_commit": normalized["target_commit"],
                "commit": normalized["target_commit"],
                "pr_number": normalized["pr_number"], "pr_url": normalized["pr_url"],
                "sender": normalized["sender"], "delivery_id": normalized["delivery_id"],
                # 冻结输入快照，重试时不得静默改用当前分支/HEAD。
                "input_snapshot": {"repo_path": repo.local_path,
                                   "base_commit": normalized["base_commit"],
                                   "target_commit": normalized["target_commit"],
                                   "branch": normalized["branch"], "repo": normalized["repo"],
                                   "pr_number": normalized["pr_number"], "pr_url": normalized["pr_url"]}}
        task = Task(project_id=repo.project_id, repo_id=repo.id,
                    title=f"[{normalized['event_type']}] {normalized['repo']} {normalized['branch']} 触发回归",
                    task_type=task_type, requirement=f"Webhook 触发回归（{normalized['event_type']} @ {normalized['repo']}/{normalized['branch']}）：" +
                                "；".join(f"{a} 回归验证" for a in actions),
                    scope=actions, status="pending", meta=meta)
        db.add(task)
        db.flush()
        created_tasks.append(task.id)
        enqueue(task.id)
    if delivery:
        delivery.project_id, delivery.repo_id = repo.project_id, repo.id
        delivery.status, delivery.reason = "processed", "matched"
        delivery.task_ids = created_tasks
        delivery.processed_at = datetime.now()
    event_row = db.query(m.WebhookEventDedup).filter_by(event_hash=event_hash).first()
    if event_row:
        event_row.status, event_row.task_ids = "processed", created_tasks
    db.commit()
    result.update(created=len(created_tasks), tasks=created_tasks, task_ids=created_tasks,
                  matched=True, delivery_id=delivery.delivery_id if delivery else "")
    return result
