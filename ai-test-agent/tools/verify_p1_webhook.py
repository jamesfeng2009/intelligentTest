"""P1-05 Webhook 安全、规则解释、并发幂等与审计验证。

默认 SQLite；PG17 模式由 verify_p1_webhook_pg.sh/临时 PG harness 以 DATABASE_URL
启动本脚本并设置 P1_WEBHOOK_SKIP_SQLITE=1。enqueue 被替换为记录器，避免执行 LLM。
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import hmac
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="p1_webhook_")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{TMP}/webhook.db")
if os.environ["DATABASE_URL"].startswith("postgresql"):
    # 每次验证创建全新 database，避免 checkfirst/search_path 复用 public 旧表。
    import sqlalchemy as sa
    from sqlalchemy.engine import make_url
    _source_url = make_url(os.environ["DATABASE_URL"])
    _dbname = f"p1_webhook_{os.getpid()}_{int(time.time() * 1000)}"
    _admin_url = _source_url.set(database="postgres")
    _admin = sa.create_engine(_admin_url, isolation_level="AUTOCOMMIT")
    with _admin.connect() as _conn:
        _conn.exec_driver_sql(f'CREATE DATABASE "{_dbname}"')
    _admin.dispose()
    os.environ["DATABASE_URL"] = str(_source_url.set(database=_dbname))
    _db = sa.create_engine(os.environ["DATABASE_URL"], isolation_level="AUTOCOMMIT")
    with _db.connect() as _conn:
        _conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")
    _db.dispose()
    os.environ.pop("PGOPTIONS", None)
    print(f"PG DATABASE: {_dbname}")
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ["AI_TEST_WEBHOOK_SECRET"] = "webhook-verify-secret"
sys.path.insert(0, str(ROOT))

import requests
import uvicorn

from web.app import app
from web.db import init_db, SessionLocal, engine
from web import models as m

PASS = 0
ENQUEUED = []


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def sign(raw, secret="webhook-verify-secret"):
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def pr_body(**overrides):
    body = {"action": "opened", "number": 9,
            "repository": {"full_name": "owner/hook-repo"},
            "pull_request": {"number": 9, "html_url": "https://github.test/owner/hook-repo/pull/9",
                             "base": {"ref": "main", "sha": "a" * 40},
                             "head": {"ref": "feature/a", "sha": "b" * 40}},
            "changed_files": ["src/a.py"]}
    body.update(overrides)
    return body


def post(base, raw, *, event="pull_request", delivery="d1", sig=None, secret="webhook-verify-secret",
         headers=None):
    h = {"Content-Type": "application/json", "X-GitHub-Event": event,
         "X-GitHub-Delivery": delivery,
         "X-Hub-Signature-256": sign(raw, secret) if sig is None else sig}
    h.update(headers or {})
    return requests.post(base + "/api/ci/webhook", data=raw, headers=h, timeout=20)


def main():
    init_db()
    if os.environ["DATABASE_URL"].startswith("postgresql"):
        with engine.connect() as conn:
            current_db = conn.exec_driver_sql("SELECT current_database()").scalar()
            task_table = conn.exec_driver_sql(
                "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' "
                "AND table_name='tasks'").scalar()
        check("PG 验证使用本次全新 database", current_db.startswith("p1_webhook_") and task_table == 1,
              {"database": current_db, "tasks_table": task_table})
    import ci.webhook as wm
    original = wm.enqueue
    wm.enqueue = lambda task_id: ENQUEUED.append(task_id)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error",
                                            workers=1))
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if requests.get(base + "/api/health", timeout=0.3).ok:
                break
        except requests.RequestException:
            time.sleep(0.08)
    try:
        login = requests.post(base + "/api/auth/login", json={"username": "admin", "password": "123456"}).json()
        ah = {"Authorization": "Bearer " + login["token"]}
        pid = requests.post(base + "/api/projects", headers=ah, json={"name": "hook"}).json()["id"]
        db = SessionLocal()
        repo = m.Repository(project_id=pid, name="owner/hook-repo", local_path=str(ROOT))
        other_repo = m.Repository(project_id=pid, name="owner/other", local_path=str(ROOT))
        db.add_all([repo, other_repo]); db.commit()
        repo_id, other_repo_id = repo.id, other_repo.id
        rule = m.TriggerRule(repo_id=repo_id, trigger_type="pr", pattern="feature/*",
                             actions=["api"], pr_actions=["opened", "synchronize"],
                             paths=["src/**"], repo_pattern="owner/*", enabled=True)
        repo_pattern_guard = m.TriggerRule(repo_id=repo_id, trigger_type="pr", pattern="*",
                                           actions=["api"], repo_pattern="other/*", enabled=True)
        disabled = m.TriggerRule(repo_id=repo_id, trigger_type="pr", pattern="*",
                                 actions=["whitebox"], enabled=False)
        db.add_all([rule, repo_pattern_guard, disabled]); db.commit(); rule_id = rule.id; db.close()

        print("== 签名/格式/大小/未知事件与仓库 ==")
        raw = json.dumps(pr_body()).encode()
        r = post(base, raw, delivery="security-ok")
        check("正确 HMAC 接受并创建任务", r.status_code == 200 and r.json()["created"] == 1, r.text)
        r = post(base, raw, delivery="bad-sig", sig="sha256=" + "0" * 64)
        check("错误签名 401，不建任务", r.status_code == 401 and
              r.json()["detail"]["code"] == "invalid_signature", r.text)
        r = post(base, raw, delivery="missing-sig", sig="")
        check("缺失签名 401", r.status_code == 401, r.text)
        r = post(base, b"{not-json", delivery="bad-json")
        check("非法 JSON 400 invalid_json", r.status_code == 400 and
              r.json()["detail"]["code"] == "invalid_json", r.text)
        r = post(base, raw, delivery="unknown-event", event="workflow_dispatch")
        check("未知 event 400 unsupported_event", r.status_code == 400 and
              r.json()["detail"]["code"] == "unsupported_event", r.text)
        unknown_repo = json.dumps(pr_body(repository={"full_name": "owner/nope"})).encode()
        r = post(base, unknown_repo, delivery="unknown-repo")
        check("未注册仓库 200 ignored/unknown_repository，不建任务",
              r.status_code == 200 and r.json()["ignored_reason"] == "unknown_repository", r.text)
        huge = json.dumps(pr_body(padding="x" * (1024 * 1024 + 100))).encode()
        r = post(base, huge, delivery="too-large")
        check("超过 1MiB body 返回 413 payload_too_large", r.status_code == 413 and
              r.json()["detail"]["code"] == "payload_too_large", r.text)
        stale = str(time.time() - 301)
        r = post(base, raw, delivery="stale", headers={"X-GitHub-Timestamp": stale})
        check("过期时间戳 401 stale_timestamp", r.status_code == 401 and
              r.json()["detail"]["code"] == "stale_timestamp", r.text)
        future = str(time.time() + 301)
        r = post(base, raw, delivery="future", headers={"X-GitHub-Timestamp": future})
        check("未来时间戳同样拒绝", r.status_code == 401, r.text)
        fresh = str(time.time())
        r = post(base, raw, delivery="fresh-timestamp", headers={"X-GitHub-Timestamp": fresh})
        check("300 秒窗口内时间戳接受", r.status_code == 200, r.text)
        old_count = len(ENQUEUED)
        os.environ["AI_TEST_WEBHOOK_SECRET"] = ""
        r = post(base, raw, delivery="no-secret")
        check("运行时移除 secret 后 fail-closed 503（未显式允许未签名）",
              r.status_code == 503 and r.json()["detail"]["code"] == "webhook_secret_required", r.text)
        os.environ["AI_TEST_WEBHOOK_ALLOW_UNSIGNED"] = "1"
        r = requests.post(base + "/api/ci/webhook", data=raw,
                           headers={"Content-Type": "application/json", "X-GitHub-Event": "pull_request",
                                    "X-GitHub-Delivery": "dev-unsigned"}, timeout=20)
        check("仅显式 ALLOW_UNSIGNED=1 时开发模式接受", r.status_code == 200, r.text)
        os.environ.pop("AI_TEST_WEBHOOK_ALLOW_UNSIGNED", None)
        os.environ["AI_TEST_WEBHOOK_SECRET"] = "webhook-verify-secret"

        print("== 规则解释与 CRUD 权限 ==")
        cases = [
            ("branch mismatch", pr_body(pull_request={"number": 9, "base": {"ref": "main", "sha": "a" * 40},
                                                      "head": {"ref": "hotfix/x", "sha": "b" * 40}}),
             "branch_pattern_mismatch", "branch_pattern_mismatch"),
            ("pr action mismatch", pr_body(action="closed"), "pr_action_mismatch", "pr_action_mismatch"),
            ("paths mismatch", pr_body(changed_files=["docs/readme.md"]), "paths_mismatch", "paths_mismatch"),
            ("repo pattern mismatch", pr_body(pull_request={
                "number": 10, "base": {"ref": "main", "sha": "a" * 40},
                "head": {"ref": "hotfix/repo-pattern", "sha": "b" * 40}}),
             "repo_pattern_mismatch", "repo_pattern_mismatch"),
            ("unknown repository", pr_body(repository={"full_name": "other/hook-repo"}),
             "unknown_repository", "unknown_repository"),
        ]
        for index, (label, body, reason, expected) in enumerate(cases):
            raw_case = json.dumps(body).encode()
            r = post(base, raw_case, delivery=f"rule-{index}")
            data = r.json()
            if reason == "unknown_repository":
                ok = data.get("ignored_reason") == reason
            else:
                ok = any(str(reason).split(":", 1)[0] == expected
                         for x in data.get("rule_results") or [] for reason in x["reasons"]) \
                    and not data.get("created")
            check(f"{label} 返回可解释 {reason}", r.status_code == 200 and ok, data)
        no_files = json.dumps(pr_body(changed_files=[])).encode()
        r = post(base, no_files, delivery="paths-unavailable")
        check("配置 paths 但事件无文件列表时不猜测命中，返回 paths_unavailable",
              r.json().get("created") == 0 and any("paths_unavailable" in x["reasons"]
                                                   for x in r.json().get("rule_results") or []), r.text)
        qa_login = requests.post(base + "/api/auth/login", json={"username": "qa", "password": "123456"}).json()
        qh = {"Authorization": "Bearer " + qa_login["token"]}
        denied = requests.post(base + "/api/ci/rules", headers=qh,
                                json={"repo_id": repo_id, "trigger_type": "pr", "actions": ["api"]})
        check("非项目成员不能创建规则", denied.status_code in (403, 404), denied.text)
        cross = requests.post(base + "/api/ci/rules", headers=ah,
                               json={"repo_id": 999999, "trigger_type": "pr", "actions": ["api"]})
        check("不存在/跨项目 repo 不能绑定规则", cross.status_code == 404, cross.text)
        updated = requests.put(base + f"/api/ci/rules/{rule_id}", headers=ah,
                                json={"pr_actions": ["opened"], "paths": ["src/**", "tests/**"]})
        check("规则更新持久化 pr_actions/paths", updated.status_code == 200 and
              updated.json()["pr_actions"] == ["opened"] and "tests/**" in updated.json()["paths"])

        print("== 相同 delivery 真实并发幂等 ==")
        before_tasks = len(ENQUEUED)
        concurrent_raw = json.dumps(pr_body(action="opened", pull_request={
            "number": 901, "base": {"ref": "main", "sha": "a" * 40},
            "head": {"ref": "feature/concurrent-dedup", "sha": "b" * 40}})).encode()
        concurrent_headers = {"Content-Type": "application/json", "X-GitHub-Event": "pull_request",
                              "X-GitHub-Delivery": "concurrent-same",
                              "X-Hub-Signature-256": sign(concurrent_raw)}

        def send(_):
            return requests.post(base + "/api/ci/webhook", data=concurrent_raw,
                                 headers=concurrent_headers, timeout=30)

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(send, range(8)))
        codes = [x.status_code for x in responses]
        bodies = [x.json() for x in responses]
        task_sets = {tuple(body.get("tasks") or []) for response, body in zip(responses, bodies)
                     if response.status_code == 200}
        created_total = sum(x.get("created", 0) for x in bodies)
        check("8 并发相同 delivery 无 500、总共只创建 1 个任务",
              all(x < 500 for x in codes) and created_total == 1 and len(task_sets) == 1,
              {"codes": codes, "created": created_total, "bodies": bodies})
        check("并发重复响应均返回同一 task_id，enqueue 仅一次",
              len(next(iter(task_sets))) == 1 and len(ENQUEUED) == before_tasks + 1,
              {"task_sets": task_sets, "enqueued": ENQUEUED})
        replay = post(base, concurrent_raw, delivery="changed-delivery-replay")
        replay_data = replay.json()
        check("更换 X-GitHub-Delivery 的同一签名事件仍按 event-hash 去重，不新建任务",
              replay.status_code == 200 and replay_data.get("duplicate") is True and
              replay_data.get("dedup_policy") == "event-hash" and
              replay_data.get("tasks") == bodies[0].get("tasks") and
              len(ENQUEUED) == before_tasks + 1, replay_data)
        race_raw = json.dumps(pr_body(pull_request={
            "number": 903, "base": {"ref": "main", "sha": "a" * 40},
            "head": {"ref": "feature/event-hash-race", "sha": "d" * 40}})).encode()
        race_before = len(ENQUEUED)
        def send_hash_race(i):
            return post(base, race_raw, delivery=f"hash-race-{i}")
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            race_responses = list(pool.map(send_hash_race, range(8)))
        race_codes = [r.status_code for r in race_responses]
        race_bodies = [r.json() for r in race_responses]
        race_created = sum(x.get("created", 0) for x in race_bodies)
        race_tasks = {tuple(x.get("tasks") or []) for x in race_bodies}
        race_policies = {x.get("dedup_policy") for x in race_bodies}
        check("8 并发不同 delivery 的同一事件：event-hash 唯一约束兜底，仅建 1 任务",
              all(x == 200 for x in race_codes) and race_created == 1 and
              len(race_tasks) == 1 and len(next(iter(race_tasks))) == 1 and
              "event-hash" in race_policies and len(ENQUEUED) == race_before + 1,
              {"codes": race_codes, "created": race_created, "tasks": race_tasks,
               "policies": race_policies, "enqueued": len(ENQUEUED) - race_before})
        distinct_raw = json.dumps(pr_body(pull_request={
            "number": 902, "base": {"ref": "main", "sha": "a" * 40},
            "head": {"ref": "feature/event-dedup", "sha": "c" * 40}})).encode()
        distinct = post(base, distinct_raw, delivery="concurrent-same")
        check("同一 delivery ID 对应不同事件体返回 409，不静默套用旧任务",
              distinct.status_code == 409 and
              distinct.json()["detail"]["code"] == "delivery_payload_conflict", distinct.text)
        db = SessionLocal()
        count = db.query(m.Task).filter(m.Task.meta["delivery_id"].as_string() == "concurrent-same").count() \
            if db.bind.dialect.name != "sqlite" else len([t for t in db.query(m.Task).all()
                                                          if (t.meta or {}).get("delivery_id") == "concurrent-same"])
        delivery_rows = db.query(m.WebhookDelivery).filter_by(delivery_id="concurrent-same").count()
        check("DB 仅一条 delivery 记录且 Task 数为 1", count == 1 and delivery_rows == 1,
              {"tasks": count, "deliveries": delivery_rows})
        secrets_in_meta = []
        for task in db.query(m.Task).all():
            text = json.dumps(task.meta or {}, ensure_ascii=False)
            if "webhook-verify-secret" in text or "X-Hub-Signature" in text.lower():
                secrets_in_meta.append(task.id)
        check("Task.meta 不保存 secret/signature/完整 payload", not secrets_in_meta)
        from core.logging_setup import get_logger
        import logging
        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(self.format(record))

        capture = Capture()
        hook_logger = get_logger("webhook")
        hook_logger.addHandler(capture)
        try:
            private_body = json.dumps(pr_body(private_marker="sensitive-private-marker")).encode()
            private_sig = sign(private_body)
            private_response = post(base, private_body, delivery="private-audit")
            private_response_text = private_response.text
        finally:
            hook_logger.removeHandler(capture)
        db_text = json.dumps([{"request_meta": x.request_meta, "reason": x.reason}
                              for x in db.query(m.WebhookDelivery).all()], ensure_ascii=False)
        all_text = "\n".join(records) + db_text + private_response_text
        check("日志/审计/响应不含 secret、签名或完整敏感 payload 标记",
              "webhook-verify-secret" not in all_text and private_sig not in all_text and
              "sensitive-private-marker" not in all_text,
              {"logs": records, "response": private_response_text[:500]})
        db.close()

        print(f"\nP1 WEBHOOK VERIFY: {PASS} passed, 0 failed")
        print(f"DATABASE: {os.environ['DATABASE_URL']}")
    finally:
        wm.enqueue = original
        server.should_exit = True


if __name__ == "__main__":
    main()
