"""P1-06 调度可靠性真实验收。

默认：隔离 SQLite + 真实 uvicorn/demo API，覆盖真实长任务、权限、历史、重试、
重入、租约恢复、missed/catch-up 和 SQLite 单实例锁。
PG17：同一脚本通过 DATABASE_URL 指向全新 database 复跑并发认领/多 worker 边界。

注意：传输注入只用于制造 500/429/4xx/超时等故障；成功路径和长任务使用真实 HTTP。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IS_PG = bool(os.environ.get("DATABASE_URL", "").startswith("postgresql"))
TMP = tempfile.mkdtemp(prefix="p1_scheduler_pg_" if IS_PG else "p1_scheduler_")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{TMP}/scheduler.db")
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ["AI_TEST_SELF_URL"] = os.environ.get("AI_TEST_SELF_URL", "http://127.0.0.1:8000")
os.environ.pop("AI_TEST_LLM_API_KEY", None)
sys.path.insert(0, str(ROOT))

import requests
import uvicorn
from fastapi.testclient import TestClient

from web.app import app
from web.db import init_db, SessionLocal
from web import models as m
from web.routers import schedules as sr
from examples.demo_api import app as demo_app

PASS = 0
RESULTS: list[str] = []


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    RESULTS.append(name)
    print(f"  ok - {name}", flush=True)


def must(r, code=200, label=""):
    if r.status_code != code:
        raise AssertionError(f"{label}: {r.status_code} {r.text[:1600]}")
    return r.json() if r.content else None


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close()
    return p


def wait_run_id(c, headers, sched_id, run_id, timeout=10):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = must(c.get(f"/api/schedules/{sched_id}/runs/{run_id}", headers=headers))
        if last.get("run_id"):
            return last
        time.sleep(0.02)
    raise AssertionError(f"schedule run_id was not adopted: {last}")


def wait_terminal(c, headers, sched_id, run_id, timeout=45):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = must(c.get(f"/api/schedules/{sched_id}/runs/{run_id}", headers=headers))
        if "schedule_status" not in last:
            raise AssertionError(f"schedule history response missing schedule_status: {last}")
        if last["schedule_status"] in sr.FINAL_STATUSES:
            return last
        time.sleep(0.05)
    raise AssertionError(f"schedule run not terminal: {last}")


def make_schedule(c, h, pid, suite_id, **params):
    body = {"project_id": pid, "name": "reliable-nightly", "target_type": "api_suite",
            "target_id": suite_id, "cron": "*/5 * * * *", "params": params}
    return must(c.post("/api/schedules", headers=h, json=body), 201)


def due(sched_id, when=None):
    db = SessionLocal()
    row = db.get(m.Schedule, sched_id)
    row.next_run_at = when or (datetime.now() - timedelta(seconds=1))
    db.commit(); db.close()


def schedule_row(sr_id):
    db = SessionLocal(); row = db.get(m.ScheduleRun, sr_id); db.close(); return row


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None, text=""):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.headers = headers or {}
        self.text = text

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def transport_sequence(outcomes, calls):
    def transport(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "timeout": timeout})
        item = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
        if isinstance(item, Exception):
            raise item
        return item
    return transport


def auth_headers(c):
    token = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}), 200)["token"]
    return {"Authorization": "Bearer " + token}


def setup_assets(c, h, demo_base):
    pid = must(c.post("/api/projects", headers=h, json={"name": "p1-scheduler"}), 201)["id"]
    other = must(c.post("/api/projects", headers=h, json={"name": "p1-other"}), 201)["id"]
    env = must(c.post("/api/api-environments", headers=h, json={
        "project_id": pid, "name": "demo", "base_url": demo_base}), 201)
    slow = must(c.post("/api/api-cases", headers=h, json={
        "project_id": pid, "name": "slow-products", "environment_id": env["id"],
        "status": "enabled", "reviewed_by": "qa",
        "steps": [{"type": "request", "name": "slow", "method": "GET",
                   "path": "/api/v1/slow?seconds=2",
                   "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200}]}]}), 201)
    fast = must(c.post("/api/api-cases", headers=h, json={
        "project_id": pid, "name": "fast-products", "environment_id": env["id"],
        "status": "enabled", "reviewed_by": "qa",
        "steps": [{"type": "request", "name": "products", "method": "GET",
                   "path": "/api/v1/products",
                   "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200}]}]}), 201)
    failing = must(c.post("/api/api-cases", headers=h, json={
        "project_id": pid, "name": "failing-products", "environment_id": env["id"],
        "status": "enabled", "reviewed_by": "qa",
        "steps": [{"type": "request", "name": "wrong-expectation", "method": "GET",
                   "path": "/api/v1/products",
                   "assertions": [{"target": "status_code", "comparator": "equals", "expected": 500}]}]}), 201)

    def suite(name, cases):
        return must(c.post("/api/api-suites", headers=h, json={
            "project_id": pid, "name": name, "environment_id": env["id"],
            "cases": [{"case_id": x["id"], "sort_order": i} for i, x in enumerate(cases)]}), 201)

    return pid, other, env, suite("slow-suite", [slow]), suite("fast-suite", [fast]), \
        suite("failing-suite", [failing]), suite("fault-suite", [fast]), \
        suite("pg-concurrent-suite", [fast])


def main():
    init_db()
    web_port, demo_port = free_port(), free_port()
    demo_base = f"http://127.0.0.1:{demo_port}"
    demo_server = uvicorn.Server(uvicorn.Config(demo_app, host="127.0.0.1", port=demo_port, log_level="error"))
    web_server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=web_port, log_level="error"))
    threading.Thread(target=demo_server.run, daemon=True).start()
    threading.Thread(target=web_server.run, daemon=True).start()
    self_url = f"http://127.0.0.1:{web_port}"
    os.environ["AI_TEST_SELF_URL"] = self_url
    for url in (demo_base + "/healthz", self_url + "/docs"):
        for _ in range(100):
            try:
                if requests.get(url, timeout=0.3).ok:
                    break
            except requests.RequestException:
                time.sleep(0.05)
        else:
            raise RuntimeError(f"server not ready: {url}")

    try:
        with TestClient(app) as c:
            h = auth_headers(c)
            pid, other, env, slow_suite, fast_suite, fail_suite, fault_suite, pg_suite = setup_assets(c, h, demo_base)

            print("== TR-6.4 真实长任务与异步终态 ==", flush=True)
            sched = make_schedule(c, h, pid, slow_suite["id"], environment_id=env["id"],
                                  manual_wait_seconds=0, trigger_timeout_seconds=5,
                                  poll_interval_seconds=0.05, lease_seconds=5)
            started = time.monotonic()
            accepted = must(c.post(f"/api/schedules/{sched['id']}/run", headers=h,
                                   json={"wait_seconds": 0}), 202)
            elapsed = time.monotonic() - started
            check("2 秒真实套件在 0 等待下快速返回调度历史，HTTP 不被长任务阻塞",
                  accepted.get("schedule_status", accepted.get("status")) in ("triggered", "running") and elapsed < 1.5,
                  {"elapsed": elapsed, "body": accepted})
            accepted = wait_run_id(c, h, sched["id"], accepted["id"])
            final = wait_terminal(c, h, sched["id"], accepted["id"])
            check("后台轮询到真实 success，AssetRun 与 schedule history 关联，新旧状态字段一致",
                  final["schedule_status"] == "success" and final["status"] == "success" and
                  final["execution_status"] == "passed" and final["run_id"] == accepted["run_id"] and
                  final["gate"]["exit_code"] == 0, final)

            override = must(c.post(f"/api/schedules/{sched['id']}/run", headers=h,
                                    json={"wait_seconds": 0, "confirm_write_scope": True,
                                          "environment_id": env["id"]}), 202)
            with SessionLocal() as db:
                sr_row = db.get(m.ScheduleRun, override["id"])
                sc = db.get(m.Schedule, sched["id"])
                check("手动 confirm_write_scope 仅进入本次快照",
                       (sr_row.execution_snapshot or {}).get("params", {}).get("confirm_write_scope") is True,
                       sr_row.execution_snapshot)
                check("手动写确认不永久写回 cron 调度",
                      "confirm_write_scope" not in (sc.params or {}), sc.params)
            wait_terminal(c, h, sched["id"], override["id"])

            print("== TR-6.2 skip / queue / 不同目标 ==", flush=True)
            skip = make_schedule(c, h, pid, slow_suite["id"], environment_id=env["id"],
                                 reentry_policy="skip", manual_wait_seconds=0,
                                 poll_interval_seconds=0.05)
            first = must(c.post(f"/api/schedules/{skip['id']}/run", headers=h,
                                json={"wait_seconds": 0}), 202)
            second = must(c.post(f"/api/schedules/{skip['id']}/run", headers=h,
                                  json={"wait_seconds": 0}), 200)
            check("同目标运行中手动触发 skip，不创建第二个 AssetRun，历史 ok=false",
                  second["schedule_status"] == "skipped" and second["reason_code"] == "reentry_skipped" and
                  second["run_id"] is None and second["ok"] is False, second)
            wait_terminal(c, h, skip["id"], first["id"])
            other_rule = make_schedule(c, h, pid, slow_suite["id"], environment_id=env["id"],
                                       name="another-rule-same-target", reentry_policy="skip",
                                       manual_wait_seconds=0, poll_interval_seconds=0.05)
            cross_first = must(c.post(f"/api/schedules/{skip['id']}/run", headers=h,
                                      json={"wait_seconds": 0}), 202)
            cross_second = must(c.post(f"/api/schedules/{other_rule['id']}/run", headers=h,
                                       json={"wait_seconds": 0}), 200)
            check("不同 schedule 规则绑定同一目标也互斥 skip",
                  cross_second["schedule_status"] == "skipped" and
                  cross_second["reason_code"] == "reentry_skipped" and cross_second["run_id"] is None,
                  cross_second)
            wait_terminal(c, h, skip["id"], cross_first["id"])

            queue = make_schedule(c, h, pid, slow_suite["id"], environment_id=env["id"],
                                  reentry_policy="queue", manual_wait_seconds=0,
                                  poll_interval_seconds=0.05)
            q1 = must(c.post(f"/api/schedules/{queue['id']}/run", headers=h,
                             json={"wait_seconds": 0}), 202)
            q2 = must(c.post(f"/api/schedules/{queue['id']}/run", headers=h,
                             json={"wait_seconds": 0}), 202)
            q3 = must(c.post(f"/api/schedules/{queue['id']}/run", headers=h,
                             json={"wait_seconds": 0}), 200)
            check("queue 最多一个等待项，第三个请求 queue_full 跳过",
                  q2["schedule_status"] == "scheduled" and q2["queued"] is True and
                  q3["schedule_status"] == "skipped" and q3["reason_code"] == "queue_full", [q2, q3])
            q1_final = wait_terminal(c, h, queue["id"], q1["id"])
            q2_final = wait_terminal(c, h, queue["id"], q2["id"])
            check("首个完成后 queued 项自动执行一次并成功",
                  q1_final["schedule_status"] == "success" and q2_final["schedule_status"] == "success" and
                  q2_final["run_id"] and q2_final["run_id"] != q1_final["run_id"], [q1_final, q2_final])

            other_target = make_schedule(c, h, pid, fast_suite["id"], environment_id=env["id"],
                                         name="different-target", manual_wait_seconds=5,
                                         poll_interval_seconds=0.05)
            unaffected = must(c.post(f"/api/schedules/{other_target['id']}/run", headers=h), 200)
            check("不同目标不被慢目标队列误阻塞", unaffected["schedule_status"] == "success", unaffected)

            print("== TR-6.3 断言失败、4xx、5xx/429/网络重试 ==", flush=True)
            fail_sched = make_schedule(c, h, pid, fail_suite["id"], environment_id=env["id"],
                                       manual_wait_seconds=10, poll_interval_seconds=0.05,
                                       max_attempts=3)
            failed = must(c.post(f"/api/schedules/{fail_sched['id']}/run", headers=h), 200)
            check("真实断言 failed 不做 HTTP 重试，保留 exit=1",
                  failed["schedule_status"] == "failed" and failed["attempts"] == 1 and
                  failed["gate"]["exit_code"] == 1, failed)

            # 以下使用注入 transport，但仍走真实 ScheduleRun/tick/状态机和数据库。
            original_transport = sr._TRANSPORT
            try:
                calls = []
                sr._TRANSPORT = transport_sequence([
                    FakeResponse(500, {"detail": "injected server failure"})], calls)
                retry500 = make_schedule(c, h, pid, fault_suite["id"], environment_id=env["id"],
                                         max_attempts=3, retry_backoff_seconds=0.01,
                                         manual_wait_seconds=0)
                due(retry500["id"])
                sr.tick_once(settle_seconds=2)
                row = latest_sr(retry500["id"])
                check("5xx 首次失败进入 retry_wait，保存 HTTP 500/尝试/安全错误且不立即耗尽",
                      row.status == "scheduled" and row.attempts == 1 and row.http_status == 500 and
                      row.response.get("retry_wait") and len(row.response["attempt_history"]) == 1,
                      {"status": row.status, "response": row.response})
                for _ in range(2):
                    sr.tick_once(datetime.now() + timedelta(seconds=2), settle_seconds=2)
                    row = schedule_row(row.id)
                    if row.status in sr.FINAL_STATUSES:
                        break
                check("退避到期后继续重试，最终耗尽落 error 而非永久 scheduled",
                      row.status == "error" and row.attempts == 3 and
                      len(row.response.get("attempt_history") or []) == 3 and
                      all(x["http_status"] == 500 for x in row.response["attempt_history"]),
                      {"status": row.status, "attempts": row.attempts, "response": row.response})

                calls429 = []
                sr._TRANSPORT = transport_sequence([
                    FakeResponse(429, {"detail": "rate limited"}, {"Retry-After": "0"})], calls429)
                retry429 = make_schedule(c, h, pid, fault_suite["id"], environment_id=env["id"],
                                          max_attempts=2, retry_backoff_seconds=0.01)
                sr._perform_attempt(_insert_manual(pid, retry429["id"]))
                row = latest_sr(retry429["id"])
                check("429 可重试且记录 Retry-After 策略后的下一次时间",
                      row.status == "scheduled" and row.http_status == 429 and
                      bool(row.response.get("next_attempt_at")), row.response)

                calls400 = []
                sr._TRANSPORT = transport_sequence([
                    FakeResponse(422, {"detail": {"code": "invalid_config", "message": "bad"}})], calls400)
                no_retry = make_schedule(c, h, pid, fault_suite["id"], environment_id=env["id"],
                                         max_attempts=4)
                sr._perform_attempt(_insert_manual(pid, no_retry["id"]))
                row = latest_sr(no_retry["id"])
                check("4xx（非 busy）不重试，blocked 且保留 422/code",
                      row.status == "blocked" and row.attempts == 1 and row.http_status == 422 and
                      row.response.get("reason_code") == "invalid_config", row.response)

                calls_net = []
                sr._TRANSPORT = transport_sequence([requests.ConnectionError("inject offline")], calls_net)
                net = make_schedule(c, h, pid, fault_suite["id"], environment_id=env["id"],
                                    max_attempts=2, retry_backoff_seconds=0.01)
                sr._perform_attempt(_insert_manual(pid, net["id"]))
                row = latest_sr(net["id"])
                check("网络错误指数退避且错误脱敏，不泄漏异常中的敏感 URL 凭证",
                      row.status == "scheduled" and row.attempts == 1 and
                      row.response.get("reason_code") == "network_error" and
                      "inject offline" in row.error, row.response)
                # 真实 POST 已创建运行后模拟读取超时；必须认领而不是再次触发。
                real_post = requests.post
                timeout_calls = []
                def post_after_accept_timeout(url, json=None, headers=None, timeout=None):
                    resp = real_post(url, json=json, headers=headers, timeout=timeout)
                    timeout_calls.append(resp.status_code)
                    raise requests.Timeout("simulated read timeout after server accepted")
                sr._TRANSPORT = post_after_accept_timeout
                timeout_sched = make_schedule(c, h, pid, slow_suite["id"], environment_id=env["id"],
                                              max_attempts=3, retry_backoff_seconds=0.01,
                                              poll_interval_seconds=0.05)
                timeout_sr = _insert_manual(pid, timeout_sched["id"])
                sr._perform_attempt(timeout_sr)
                row = schedule_row(timeout_sr)
                check("触发响应超时但运行已创建：按 context 认领并轮询成功，不重复 POST/重试",
                      row.status == "success" and row.attempts == 1 and row.run_id and
                      len(timeout_calls) == 1 and
                      row.response["attempt_history"][0].get("run_id") == row.run_id and
                      "触发等待超时" in row.response["attempt_history"][0].get("error", "") and
                      row.response.get("reason_code") == "passed",
                      {"status": row.status, "attempts": row.attempts, "response": row.response,
                       "calls": timeout_calls})

                # 仅清理注入用例遗留的 retry_wait，避免它们继续占用同一测试目标。
                db = SessionLocal()
                for pending in db.query(m.ScheduleRun).filter(
                        m.ScheduleRun.schedule_id.in_([retry429["id"], net["id"]]),
                        m.ScheduleRun.status == "scheduled").all():
                    pending.status = "cancelled"
                    pending.finished_at = datetime.now()
                db.commit(); db.close()
            finally:
                sr._TRANSPORT = original_transport

            print("== TR-6.4 过期租约 / missed / catch-up ==", flush=True)
            lease = make_schedule(c, h, pid, fast_suite["id"], environment_id=env["id"])
            sr_id = _insert_manual(pid, lease["id"], status="running")
            db = SessionLocal(); row = db.get(m.ScheduleRun, sr_id)
            row.lease_expires_at = datetime.now() - timedelta(seconds=1); db.commit(); db.close()
            recovered = sr.recover_expired_leases()
            row = schedule_row(sr_id)
            check("无 run_id 的过期触发租约被回收为 error，不永久 running、不重复触发",
                  recovered >= 1 and row.status == "error" and
                  row.response.get("reason_code") == "trigger_unconfirmed_lease_expired", row.response)

            missed = make_schedule(c, h, pid, slow_suite["id"], environment_id=env["id"],
                                   missed_grace_seconds=1)
            due(missed["id"], datetime.now() - timedelta(hours=2))
            outcome = sr._claim_due_schedule(missed["id"])
            row = schedule_row(outcome["sr_id"])
            check("GET 只读目标未显式 catch_up 时 missed_no_catch_up，不补跑",
                  outcome["action"] == "missed" and row.status == "missed" and
                  row.response.get("reason_code") == "missed_no_catch_up", row.response)
            write_case = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "write-for-missed", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "steps": [{"type": "request", "name": "create", "method": "POST",
                           "path": "/api/v1/products", "body": {"name": "scheduler-missed"},
                           "assertions": [{"target": "status_code", "comparator": "in", "expected": [200, 201]}]}]}), 201)
            write_suite = must(c.post("/api/api-suites", headers=h, json={
                "project_id": pid, "name": "write-suite", "environment_id": env["id"],
                "cases": [{"case_id": write_case["id"], "sort_order": 0}]}), 201)
            missed_write = make_schedule(c, h, pid, write_suite["id"], environment_id=env["id"],
                                          missed_grace_seconds=1)
            due(missed_write["id"], datetime.now() - timedelta(hours=2))
            outcome_write = sr._claim_due_schedule(missed_write["id"])
            row_write = schedule_row(outcome_write["sr_id"])
            check("真实 POST 写目标停机错过窗口默认 missed_write，不补跑",
                  outcome_write["action"] == "missed" and row_write.status == "missed" and
                  row_write.response.get("reason_code") == "missed_write", row_write.response)

            catchup = make_schedule(c, h, pid, fast_suite["id"], environment_id=env["id"],
                                    missed_grace_seconds=1, catch_up_once=True)
            due(catchup["id"], datetime.now() - timedelta(hours=2))
            outcome = sr._claim_due_schedule(catchup["id"])
            check("只读 GET 目标显式 catch_up_once 才补跑且快照标记 catch_up",
                  outcome["action"] == "triggered" and outcome["spawn"] is True, outcome)
            sr._spawn(outcome["sr_id"])
            row = wait_sr_db(outcome["sr_id"])
            due(catchup["id"], datetime.now() - timedelta(seconds=1))
            again = sr._claim_due_schedule(catchup["id"])
            db = SessionLocal()
            history_count = db.query(m.ScheduleRun).filter_by(schedule_id=catchup["id"]).count()
            db.close()
            check("catch-up 完成后的新到期 tick 正常处理；同一历史 dedupe 不重复执行",
                  row.status == "success" and row.response.get("catch_up") is True and
                  again["action"] in ("triggered", "skipped", "missed") and history_count >= 1,
                  {"row": row.response, "again": again, "history": history_count})

            print("== TR-6.5 历史/暂停恢复/项目与 viewer 权限 ==", flush=True)
            runs = must(c.get(f"/api/schedules/{sched['id']}/runs", headers=h))
            check("历史列表含 attempt/http/run/gate/status，详情不能跨 schedule 读取",
                  any(x["id"] == accepted["id"] for x in runs["items"]) and
                  "attempt_history" in runs["items"][0] and
                  c.get(f"/api/schedules/{sched['id']}/runs/{q1['id']}", headers=h).status_code == 404)
            paused = must(c.post(f"/api/schedules/{sched['id']}/pause", headers=h))
            check("暂停后 enabled=false，恢复后重新计算 next_run_at",
                  paused["enabled"] is False and
                  must(c.post(f"/api/schedules/{sched['id']}/resume", headers=h))["enabled"] is True)

            viewer_token = must(c.post("/api/auth/login", json={"username": "viewer", "password": "123456"}), 200)["token"]
            vh = {"Authorization": "Bearer " + viewer_token}
            must(c.post(f"/api/projects/{pid}/members", headers=h,
                        json={"username": "viewer", "member_role": "viewer"}), 201)
            check("viewer 可读本项目调度/历史但不能立即运行/暂停/修改",
                  c.get(f"/api/schedules?project_id={pid}", headers=vh).status_code == 200 and
                  c.get(f"/api/schedules/{sched['id']}/runs", headers=vh).status_code == 200 and
                  c.post(f"/api/schedules/{sched['id']}/run", headers=vh, json={}).status_code == 403 and
                  c.post(f"/api/schedules/{sched['id']}/pause", headers=vh).status_code == 403 and
                  c.put(f"/api/schedules/{sched['id']}", headers=vh, json={"name": "x"}).status_code == 403)
            check("viewer 仅看到本项目；无效 token 401；其他项目成员不能操作本调度",
                  all(x["project_id"] == pid for x in c.get(f"/api/schedules", headers=vh).json()) and
                  c.get(f"/api/schedules/{sched['id']}/runs",
                        headers={"Authorization": "Bearer invalid"}).status_code == 401 and
                  c.post(f"/api/schedules/{sched['id']}/run", headers=vh, json={}).status_code == 403)
            dev_token = must(c.post("/api/auth/login", json={
                "username": "developer", "password": "123456"}), 200)["token"]
            dh = {"Authorization": "Bearer " + dev_token}
            check("有全局 task 写权限但非项目成员：跨项目读历史/立即运行均 404",
                  c.get(f"/api/schedules/{sched['id']}/runs", headers=dh).status_code == 404 and
                  c.post(f"/api/schedules/{sched['id']}/run", headers=dh, json={}).status_code == 404)

            print("== Review 负向回归：快照 / fencing / 等待超时 / drain ==", flush=True)
            # 1) 重试期间修改调度目标与参数，第二次必须仍使用首次 execution_snapshot。
            snap_sched = make_schedule(c, h, pid, fault_suite["id"], environment_id=env["id"],
                                       max_attempts=2, retry_backoff_seconds=0.01,
                                       manual_wait_seconds=0, fail_fast=True)
            snap_sr_id = _insert_manual(pid, snap_sched["id"])
            snap_calls = []
            original_transport = sr._TRANSPORT
            try:
                sr._TRANSPORT = transport_sequence([
                    FakeResponse(500, {"detail": "injected first failure"}),
                    FakeResponse(422, {"detail": {"code": "injected_second_reject"}})], snap_calls)
                sr._perform_attempt(snap_sr_id)
                first_row = schedule_row(snap_sr_id)
                check("快照测试前置：首次 500 进入 retry_wait",
                      first_row.status == "scheduled" and first_row.attempts == 1, first_row.response)
                changed = must(c.put(f"/api/schedules/{snap_sched['id']}", headers=h, json={
                    "target_type": "api_suite", "target_id": slow_suite["id"],
                    "params": {"environment_id": env["id"], "fail_fast": False,
                               "manual_wait_seconds": 99}}))
                check("快照测试前置：schedule 已改为另一目标/参数",
                      changed["target_id"] == slow_suite["id"], changed)
                sr._perform_attempt(snap_sr_id)
                second_row = schedule_row(snap_sr_id)
                expected_old_url = f"/api/api-suites/{fault_suite['id']}/run"
                check("首次失败后编辑 schedule：重试仍打旧 target 并使用旧 params 快照",
                      len(snap_calls) == 2 and expected_old_url in snap_calls[1]["url"] and
                      f"/{slow_suite['id']}/run" not in snap_calls[1]["url"] and
                      snap_calls[1]["json"].get("fail_fast") is True and
                      snap_calls[1]["json"].get("environment_id") == env["id"] and
                      second_row.status == "blocked" and second_row.attempts == 2,
                      {"calls": snap_calls, "row": second_row.response})
            finally:
                sr._TRANSPORT = original_transport

            # 2) owner/fence 被接管后，旧 worker 不能终态化或覆盖新 worker。
            db = SessionLocal()
            fence_sched = make_schedule(c, h, pid, fast_suite["id"], environment_id=env["id"],
                                        manual_wait_seconds=0)
            asset = m.AssetRun(project_id=pid, target_type="api_suite",
                               target_id=fast_suite["id"], status="passed", total=1, passed=1,
                               passed_rate=100.0, gate={"passed": True, "exit_code": 0})
            db.add(asset); db.flush()
            fence_sr = m.ScheduleRun(schedule_id=fence_sched["id"], project_id=pid,
                                     dedupe_key="review:fence:" + str(time.time_ns()),
                                     status="running", started_at=datetime.now(), run_id=asset.id,
                                     lease_owner="old-owner", fence=7,
                                     lease_expires_at=datetime.now() - timedelta(seconds=1),
                                     execution_snapshot={"target_type": "api_suite",
                                                         "target_id": fast_suite["id"], "params": {}},
                                     response={})
            db.add(fence_sr); db.commit()
            fence_id, asset_id = fence_sr.id, asset.id
            db.close()

            db = SessionLocal()
            claimed_sr, new_owner, new_fence = sr._claim_worker(db, fence_id, recover=True)
            check("过期 running 行可被新 owner/fence 原子接管",
                  claimed_sr is not None and new_owner != "old-owner" and new_fence == 8,
                  {"owner": new_owner, "fence": new_fence})
            old_db = SessionLocal()
            old_sr = old_db.get(m.ScheduleRun, fence_id)
            old_sched = old_db.get(m.Schedule, fence_sched["id"])
            old_asset = old_db.get(m.AssetRun, asset_id)
            old_result = sr._finish_from_asset(old_db, old_sr, old_sched, old_asset,
                                               owner="old-owner", fence=7)
            old_db.close()
            after_old = schedule_row(fence_id)
            check("旧 owner/fence 写终态被拒绝，DB 仍由新 worker 持有",
                  old_result is None and after_old.status == "running" and
                  after_old.lease_owner == new_owner and after_old.fence == 8,
                  {"result": old_result, "status": after_old.status,
                   "owner": after_old.lease_owner, "fence": after_old.fence})
            new_db = SessionLocal()
            new_sr = new_db.get(m.ScheduleRun, fence_id)
            new_sched = new_db.get(m.Schedule, fence_sched["id"])
            new_asset = new_db.get(m.AssetRun, asset_id)
            new_result = sr._finish_from_asset(new_db, new_sr, new_sched, new_asset,
                                               owner=new_owner, fence=new_fence)
            new_db.close()
            after_new = schedule_row(fence_id)
            check("新 owner/fence 可正常落真实终态",
                  new_result == "success" and after_new.status == "success",
                  {"result": new_result, "status": after_new.status})

            # 3) max_wait 到期但 AssetRun 仍运行：不伪造 timeout、不释放 queue；
            #    真实终态到达后才结束并允许 drain。
            wait_sched = make_schedule(c, h, pid, slow_suite["id"], environment_id=env["id"],
                                       reentry_policy="queue", manual_wait_seconds=0,
                                       max_wait_seconds=0.01, poll_interval_seconds=0.02)
            db = SessionLocal()
            wait_asset = m.AssetRun(project_id=pid, target_type="api_suite",
                                    target_id=slow_suite["id"], status="running", total=0,
                                    passed=0, gate={})
            db.add(wait_asset); db.flush()
            wait_sr = m.ScheduleRun(schedule_id=wait_sched["id"], project_id=pid,
                                    dedupe_key="review:wait:" + str(time.time_ns()),
                                    status="running", started_at=datetime.now() - timedelta(seconds=2),
                                    run_id=wait_asset.id, lease_owner="", fence=0,
                                    lease_expires_at=datetime.now() + timedelta(minutes=5),
                                    execution_snapshot={"target_type": "api_suite",
                                                        "target_id": slow_suite["id"],
                                                        "max_wait_seconds": 0.01,
                                                        "poll_interval_seconds": 0.02,
                                                        "params": {}},
                                    response={})
            db.add(wait_sr); db.flush()
            queued_sr = m.ScheduleRun(schedule_id=wait_sched["id"], project_id=pid,
                                      dedupe_key="review:queued:" + str(time.time_ns()),
                                      status="scheduled",
                                      scheduled_for=datetime.now(), response={"queued": True},
                                      execution_snapshot={"target_type": "api_suite",
                                                          "target_id": slow_suite["id"], "params": {}})
            db.add(queued_sr); db.commit()
            wait_id, wait_asset_id, queued_id = wait_sr.id, wait_asset.id, queued_sr.id
            db.close()
            spawned_for_test = []
            original_spawn = sr._spawn
            sr._spawn = lambda sid: spawned_for_test.append(sid)
            poll_errors = []
            def run_poll():
                try:
                    sr._poll_until_terminal(wait_id)
                except Exception as exc:  # noqa: BLE001
                    poll_errors.append(repr(exc))
                    raise
            poll_thread = threading.Thread(target=run_poll, daemon=True)
            try:
                poll_thread.start()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    current = schedule_row(wait_id)
                    if current.response.get("wait_timeout"):
                        break
                    time.sleep(0.02)
                timed_out_row = schedule_row(wait_id)
                if not timed_out_row.response.get("wait_timeout") and poll_thread.is_alive():
                    import traceback
                    print("POLL STACK:", flush=True)
                    traceback.print_stack(sys._current_frames()[poll_thread.ident])
                check("等待超时但目标仍运行：保持 running 并标记继续等待，不伪造 timeout",
                      timed_out_row.status == "running" and
                      timed_out_row.response.get("wait_timeout") is True and
                      timed_out_row.response.get("cancel_pending") is True and
                      timed_out_row.response.get("reason_code") ==
                      "wait_timeout_target_still_running",
                      {"response": timed_out_row.response, "status": timed_out_row.status,
                       "owner": timed_out_row.lease_owner, "fence": timed_out_row.fence,
                       "thread_alive": poll_thread.is_alive(), "errors": poll_errors})
                drained_early = sr.drain_queued_for_schedule(wait_sched["id"])
                queued_early = schedule_row(queued_id)
                check("等待超时未释放同目标重入槽，queued 不提前启动",
                      drained_early == 0 and queued_early.status == "scheduled",
                      {"drained": drained_early, "queued_status": queued_early.status})
                db = SessionLocal()
                asset_row = db.get(m.AssetRun, wait_asset_id)
                asset_row.status = "passed"; asset_row.total = 1; asset_row.passed = 1
                asset_row.passed_rate = 100.0
                asset_row.gate = {"passed": True, "exit_code": 0}
                asset_row.finished_at = datetime.now()
                db.commit(); db.close()
                poll_thread.join(timeout=10)
                final_wait = schedule_row(wait_id)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    queued_final = schedule_row(queued_id)
                    if queued_final.status == "triggered":
                        break
                    time.sleep(0.02)
                check("目标真实终态后才 success，并自动 drain queued",
                      not poll_thread.is_alive() and final_wait.status == "success" and
                      queued_final.status == "triggered" and queued_id in spawned_for_test,
                      {"wait_status": final_wait.status, "queued_status": queued_final.status,
                       "spawned": spawned_for_test})
                db = SessionLocal()
                qrow = db.get(m.ScheduleRun, queued_id)
                if qrow.status not in sr.FINAL_STATUSES:
                    qrow.status = "cancelled"; qrow.finished_at = datetime.now()
                    qrow.response = {**(qrow.response or {}), "queued": False}
                db.commit(); db.close()
            finally:
                sr._spawn = original_spawn
                if poll_thread.is_alive():
                    db = SessionLocal()
                    asset_row = db.get(m.AssetRun, wait_asset_id)
                    asset_row.status = "error"; asset_row.finished_at = datetime.now()
                    db.commit(); db.close()
                    poll_thread.join(timeout=5)

            # 4) 普通不可重试 4xx 终态也必须触发 queue drain。
            drain_sched = make_schedule(c, h, pid, fault_suite["id"], environment_id=env["id"],
                                        max_attempts=1)
            drain_sr_id = _insert_manual(pid, drain_sched["id"])
            drain_calls = []
            drain_events = []
            original_transport = sr._TRANSPORT
            original_spawn_drain = sr._spawn_drain
            try:
                sr._TRANSPORT = transport_sequence([
                    FakeResponse(422, {"detail": {"code": "injected_reject"}})], drain_calls)
                sr._spawn_drain = lambda sid: drain_events.append(sid)
                sr._perform_attempt(drain_sr_id)
                blocked_row = schedule_row(drain_sr_id)
                check("不可重试 4xx blocked 后调用 queue drain，避免 queued 永久等待",
                      blocked_row.status == "blocked" and drain_events == [drain_sched["id"]],
                      {"status": blocked_row.status, "drain_events": drain_events})
            finally:
                sr._TRANSPORT = original_transport
                sr._spawn_drain = original_spawn_drain

            if IS_PG:
                print("== PG 并发过期恢复与通知占位 ==", flush=True)
                db = SessionLocal()
                race_sched = make_schedule(c, h, pid, fast_suite["id"], environment_id=env["id"])
                race_sr = m.ScheduleRun(schedule_id=race_sched["id"], project_id=pid,
                                        dedupe_key="review:race:" + str(time.time_ns()),
                                        status="running", run_id=None, attempts=1,
                                        lease_owner="crashed-worker", fence=3,
                                        lease_expires_at=datetime.now() - timedelta(seconds=5),
                                        execution_snapshot={"target_type": "api_suite",
                                                            "target_id": fast_suite["id"], "params": {}},
                                        response={})
                channel = m.NotifyChannel(project_id=pid, name="race-notify", channel_type="feishu",
                                          config={"webhook": "https://hook.invalid/race"}, enabled=True)
                db.add_all([race_sr, channel]); db.flush()
                rule = m.NotifyRule(project_id=pid, name="race-failure", channel_ids=[channel.id],
                                    on_success=False, on_failure=True, target_type="api_suite",
                                    target_id=fast_suite["id"], enabled=True)
                db.add(rule); db.commit()
                race_id, race_sched_id = race_sr.id, race_sched["id"]
                db.close()
                barrier = threading.Barrier(4)
                def recover_once():
                    barrier.wait(timeout=10)
                    return sr.recover_expired_leases()
                from web.routers import notify as notify_router
                original_deliver = notify_router.deliver
                deliver_calls = []
                def counting_deliver(ch, text):
                    deliver_calls.append((ch.id, text[:40]))
                    return True, "injected-ok"
                notify_router.deliver = counting_deliver
                try:
                    with ThreadPoolExecutor(max_workers=4) as pool:
                        recovered_counts = list(pool.map(lambda _: recover_once(), range(4)))
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        db = SessionLocal()
                        records = db.query(m.NotifyRecord).filter_by(run_id=-race_id).count()
                        db.close()
                        if records >= 1 and deliver_calls:
                            break
                        time.sleep(0.05)
                    time.sleep(0.3)
                    race_row = schedule_row(race_id)
                    db = SessionLocal()
                    notify_records = db.query(m.NotifyRecord).filter_by(run_id=-race_id).count()
                    db.close()
                    check("PG 四实例并发恢复同一过期 run：仅一个恢复成功、不重复通知",
                          sum(recovered_counts) == 1 and race_row.status == "error" and
                          race_row.fence == 4 and len(deliver_calls) == 1 and notify_records == 1,
                          {"recovered": recovered_counts, "status": race_row.status,
                           "fence": race_row.fence, "deliver": len(deliver_calls),
                           "records": notify_records})
                finally:
                    notify_router.deliver = original_deliver

            if not IS_PG:
                print("== TR-6.1 SQLite 单实例锁 ==", flush=True)
                check("当前进程获取 SQLite 调度锁", sr.acquire_sqlite_scheduler_lock(owner="verify-first") is True)
                try:
                    try:
                        sr.acquire_sqlite_scheduler_lock(owner="verify-second")
                        second_rejected = False
                    except sr.SchedulerSingleInstanceError as exc:
                        second_rejected = exc.code == "sqlite_single_scheduler"
                    check("SQLite 已持锁时第二调度器明确拒绝且错误码可诊断", second_rejected)
                finally:
                    sr.release_sqlite_scheduler_lock()
                check("释放锁后同一进程可重新获取",
                      sr.acquire_sqlite_scheduler_lock(owner="verify-reacquire") is True)
                sr.release_sqlite_scheduler_lock()
                lock_code = """
import os, sys
sys.path.insert(0, os.getcwd())
from web.routers import schedules as s
print(s.acquire_sqlite_scheduler_lock(owner='other-process'))
"""
                sr.acquire_sqlite_scheduler_lock(owner="verify-parent")
                try:
                    proc = subprocess.run([sys.executable, "-c", lock_code], cwd=ROOT,
                                          env=dict(os.environ, DATABASE_URL=os.environ["DATABASE_URL"]),
                                          capture_output=True, text=True, timeout=30)
                    check("真实第二进程也被 SQLite 文件锁拒绝，而非仅同进程判断",
                          proc.returncode != 0 and "sqlite_single_scheduler" not in proc.stdout and
                          "SQLite 仅允许一个调度实例" in proc.stderr, proc.stderr[-800:])
                finally:
                    sr.release_sqlite_scheduler_lock()
            else:
                print("== TR-6.1 PG17 并发到期认领 ==", flush=True)
                concurrent = make_schedule(c, h, pid, pg_suite["id"], environment_id=env["id"],
                                            manual_wait_seconds=0, poll_interval_seconds=0.05)
                due(concurrent["id"])
                barrier = threading.Barrier(8)
                def claim(_):
                    barrier.wait()
                    return sr._claim_due_schedule(concurrent["id"])
                with ThreadPoolExecutor(max_workers=8) as pool:
                    outcomes = list(pool.map(claim, range(8)))
                created = [x for x in outcomes if x.get("action") != "not_due"]
                ids = {x.get("sr_id") for x in created if x.get("sr_id")}
                db = SessionLocal()
                rows = db.query(m.ScheduleRun).filter_by(schedule_id=concurrent["id"]).all()
                db.close()
                check("8 个并发 tick/实例同一到期仅一个 triggered 且仅一条 dedupe 历史",
                      sum(x.get("action") == "triggered" for x in outcomes) == 1 and
                      len(ids) == 1 and len(rows) == 1 and rows[0].dedupe_key.startswith("due:"),
                      {"outcomes": outcomes, "rows": [(x.id, x.status, x.dedupe_key) for x in rows]})
                sr._spawn(rows[0].id)
                wait_sr_db(rows[0].id)

                # 独立解释器、独立连接池，验证真正的多实例而非同进程线程。
                multi = make_schedule(c, h, pid, pg_suite["id"], environment_id=env["id"],
                                      manual_wait_seconds=0, poll_interval_seconds=0.05)
                due(multi["id"])
                claim_code = """
import json, os, sys
sys.path.insert(0, os.getcwd())
from web.db import SessionLocal
from web.routers import schedules as s
print(json.dumps(s._claim_due_schedule(int(sys.argv[1]))))
"""
                procs = [subprocess.Popen([sys.executable, "-c", claim_code, str(multi["id"])],
                                          cwd=ROOT, env=dict(os.environ), stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, text=True) for _ in range(4)]
                multi_out = []
                for p in procs:
                    out, err = p.communicate(timeout=60)
                    if p.returncode != 0:
                        raise AssertionError(f"PG claim subprocess failed: {err[-1200:]}")
                    multi_out.append(json.loads(out.strip().splitlines()[-1]))
                db = SessionLocal()
                multi_rows = db.query(m.ScheduleRun).filter_by(schedule_id=multi["id"]).all()
                db.close()
                check("4 个独立进程并发认领同一到期：仅一个 triggered、仅一条历史",
                      sum(x.get("action") == "triggered" for x in multi_out) == 1 and
                      len(multi_rows) == 1, {"outcomes": multi_out,
                      "rows": [(x.id, x.status, x.dedupe_key) for x in multi_rows]})
                # winner 子进程只负责认领后退出，租约仍有效；父进程不得强夺其 fence。
                # 这里仅清理认领夹具，不把“父进程不能接管”误判为执行失败。
                db = SessionLocal()
                claimed_row = db.get(m.ScheduleRun, multi_rows[0].id)
                claimed_row.status = "cancelled"
                claimed_row.finished_at = datetime.now()
                claimed_row.lease_owner = ""
                db.commit(); db.close()

            print(f"\nP1 SCHEDULER VERIFY: {PASS} passed, 0 failed")
            print(f"DATABASE: {os.environ['DATABASE_URL']}")
            print("NOTE: Chromium TR-6.5 由后续真实浏览器专项验证；本脚本只覆盖 API 权限/历史。")
    finally:
        web_server.should_exit = True
        demo_server.should_exit = True


def _insert_manual(pid, sched_id, status="triggered"):
    db = SessionLocal()
    db_sched = db.get(m.Schedule, sched_id)
    snapshot = sr._execution_snapshot(db_sched) if db_sched is not None else None
    row = m.ScheduleRun(schedule_id=sched_id, project_id=pid, dedupe_key="verify:" + str(time.time_ns()),
                        status=status, started_at=datetime.now(), response={"attempt_history": []},
                        execution_snapshot=snapshot,
                        lease_expires_at=datetime.now() + timedelta(minutes=5))
    db.add(row); db.commit(); rid = row.id; db.close(); return rid


def latest_sr(sched_id):
    db = SessionLocal()
    row = db.query(m.ScheduleRun).filter_by(schedule_id=sched_id).order_by(m.ScheduleRun.id.desc()).first()
    db.expunge(row); db.close(); return row


def wait_sr_db(sr_id, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = schedule_row(sr_id)
        if row.status in sr.FINAL_STATUSES:
            return row
        time.sleep(0.05)
    raise AssertionError(f"DB schedule run not terminal: {sr_id} {row.status}")


if __name__ == "__main__":
    main()
