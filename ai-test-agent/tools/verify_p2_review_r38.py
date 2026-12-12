"""R38：UI 准备阶段异常终态、数值门禁 fail-closed、suite 子 run 通过率。

真实路由/DB/权限与 run 持久化；浏览器边界使用明确 fake，故障通过 patch 注入。
所有 DATABASE_URL 必须指向临时 SQLite 或新 PG17，不写 data/app.db。
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r38_"))
os.environ["DATABASE_URL"] = (os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or
                              os.environ.get("DATABASE_URL") or
                              f"sqlite:///{TMP}/review.db")
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ.pop("AI_TEST_ARTIFACTS", None)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web import models as m  # noqa: E402
from web.app import app  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from web.db import SessionLocal, init_db  # noqa: E402
from web.execution import CiWriteFenceLost, evaluate_gate  # noqa: E402
from web.routers import api_core, schedules  # noqa: E402
from web import api_assets  # noqa: E402
from agents import api_flow  # noqa: E402
from ci.runner import recover_interrupted_runs  # noqa: E402
from ci.reports import test_rows_for_asset  # noqa: E402
import web.routers.ui_orch as uo  # noqa: E402
import tools.verify_p2_review_r35 as base  # noqa: E402

PASS = 0


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}", flush=True)


def main():
    init_db()
    original_runtime = uo._ui_runtime
    original_post = uo._post_ui

    async def fake_ui(path, payload, timeout=150):
        return {"status": "success", "engine": "r38-fake-boundary",
                "steps": [{"name": "ui", "status": "passed"}]}

    uo._post_ui = fake_ui
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            login = base.must(client.post("/api/auth/login", json={
                "username": "admin", "password": "123456"}))
            headers = {"Authorization": "Bearer " + login["token"]}
            pid = base.make_project(client, headers, "r38-ui-faults")
            env = base.make_env(client, headers, pid, "http://127.0.0.1:9")

            def make_ui(name, setup_ids=None):
                uid = base.make_ui(client, headers, pid, setup_ids)
                base.approve_ui(client, headers, uid)
                return uid

            def make_suite(uid, name):
                return base.must(client.post("/api/ui-suites", headers=headers, json={
                    "project_id": pid, "name": name, "case_ids": [uid],
                    "pre_fail_skip": False}), 201)["id"]

            def before(kind, target):
                with SessionLocal() as db:
                    return {x.id for x in db.query(m.AssetRun).filter_by(
                        target_type=kind, target_id=target).all()}

            def rows_since(kind, target, old):
                with SessionLocal() as db:
                    rows = db.query(m.AssetRun).filter_by(
                        target_type=kind, target_id=target).order_by(m.AssetRun.id).all()
                    return [{"id": x.id, "status": x.status, "error": x.error,
                             "finished_at": x.finished_at,
                             "gate_passed": bool((x.gate or {}).get("passed")),
                             "gate_reason": (x.gate or {}).get("reason_code"),
                             "gate_rate": ((x.gate or {}).get("thresholds") or {}).get(
                                 "min_pass_rate")}
                            for x in rows if x.id not in old]

            body = {"environment_id": env["id"]}

            print("== 1. 严格数值与统一 gate fail-closed ==")
            for field, raw in (("timeout_seconds", 1.5), ("max_failed", 1.5),
                               ("timeout_seconds", float("inf")),
                               ("max_failed", float("inf")),
                               ("min_pass_rate", float("nan")),
                               ("min_pass_rate", -0.1), ("min_pass_rate", 100.1),
                               ("max_failed", -1), ("timeout_seconds", True)):
                try:
                    uo._ui_run_options({field: raw})
                except Exception as exc:
                    rejected = getattr(exc, "status_code", None) == 400
                else:
                    rejected = False
                check(f"_ui_run_options 拒绝 {field}={raw!r}", rejected)
            check("合法 timeout/max_failed 整数仍接受",
                  uo._ui_run_options({"timeout_seconds": "12", "max_failed": "2"})["timeout"] == 12)

            passing = {"passed": 2, "failed": 0, "error": 0, "timeout": 0,
                       "blocked": 0, "skipped": 0, "total": 2, "passed_rate": 100.0}
            for field, value in (("min_pass_rate", float("nan")),
                                 ("min_pass_rate", float("inf")),
                                 ("min_pass_rate", -1), ("min_pass_rate", 101),
                                 ("max_failed", 1.5), ("max_failed", -1),
                                 ("max_failed", True)):
                gate = evaluate_gate(passing, **{field: value})
                check(f"evaluate_gate 非法 {field}={value!r} 不得 passed",
                      gate["passed"] is False and gate["exit_code"] != 0 and
                      "非法" in " ".join(gate["reasons"]), gate)
                json.dumps(gate, allow_nan=False)

            uid = make_ui("nan-real-route")
            old = before("ui_case", uid)
            response = client.post(f"/api/ui-cases/{uid}/run", headers=headers,
                                   json={**body, "min_pass_rate": "NaN", "max_failed": 1})
            rows = rows_since("ui_case", uid, old)
            check("真实路由 NaN 阈值在建 run 前 400",
                  response.status_code == 400 and not rows,
                  f"{response.status_code} {response.text[:300]} rows={rows}")
            uid = make_ui("infinite-timeout-real-route")
            old = before("ui_case", uid)
            response = client.post(
                f"/api/ui-cases/{uid}/run",
                headers={**headers, "content-type": "application/json"},
                content=json.dumps({**body, "timeout_seconds": float("inf")}))
            rows = rows_since("ui_case", uid, old)
            check("真实路由 Infinity timeout 4xx 且无 run",
                  400 <= response.status_code < 500 and not rows,
                  f"{response.status_code} {response.text[:300]} rows={rows}")

            print("== 2. case setup/runtime/vars 异常必须收口 ==")
            faults = [
                ("setup", patch.object(uo, "_run_api_setup",
                                       side_effect=RuntimeError("r38 setup boom"))),
                ("apply_vars", patch.object(uo.uiengine, "apply_vars",
                                            side_effect=RuntimeError("r38 vars boom"))),
            ]
            for name, patcher in faults:
                uid = make_ui(f"case-{name}-error")
                old = before("ui_case", uid)
                with patcher:
                    response = client.post(f"/api/ui-cases/{uid}/run", headers=headers, json=body)
                rows = rows_since("ui_case", uid, old)
                check(f"case {name} RuntimeError 后 run error/finished",
                      response.status_code == 500 and len(rows) == 1 and
                      rows[0]["status"] == "error" and rows[0]["finished_at"] is not None,
                      f"{response.status_code} rows={rows}")

            uid = make_ui("case-second-runtime-error")
            old = before("ui_case", uid)
            calls = {"n": 0}

            def fail_second(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("r38 second runtime boom")
                return original_runtime(*args, **kwargs)

            with patch.object(uo, "_run_api_setup", return_value=([], {"token": "x"})), \
                    patch.object(uo, "_ui_runtime", side_effect=fail_second):
                response = client.post(f"/api/ui-cases/{uid}/run", headers=headers, json=body)
            rows = rows_since("ui_case", uid, old)
            check("case 第二次 _ui_runtime 异常后 run error/finished",
                  response.status_code == 500 and len(rows) == 1 and
                  rows[0]["status"] == "error" and rows[0]["finished_at"] is not None,
                  f"{response.status_code} calls={calls} rows={rows}")

            print("== 3. suite setup/runtime 异常父子 run 终态 ==")
            aid = base.make_api(client, headers, pid, env["id"], "/setup-for-suite", "GET")
            uid = make_ui("suite-setup-error", [aid])
            sid = make_suite(uid, "suite-setup-error")
            oldp, oldc = before("ui_suite", sid), before("ui_case", uid)
            with patch.object(uo, "_run_api_setup",
                              side_effect=RuntimeError("r38 suite setup boom")) as setup_mock:
                response = client.post(f"/api/ui-suites/{sid}/run", headers=headers, json=body)
            parents = rows_since("ui_suite", sid, oldp)
            children = rows_since("ui_case", uid, oldc)
            check("suite 确实进入绑定 setup 且故障被注入", setup_mock.call_count == 1,
                  f"calls={setup_mock.call_count}")
            check("suite setup RuntimeError 父子均 error/finished",
                  response.status_code == 500 and len(parents) == 1 and len(children) == 1 and
                  all(x["status"] == "error" and x["finished_at"] is not None
                      for x in parents + children),
                  f"{response.status_code} parents={parents} children={children}")

            uid = make_ui("suite-runtime-error")
            sid = make_suite(uid, "suite-runtime-error")
            oldp, oldc = before("ui_suite", sid), before("ui_case", uid)
            calls = {"n": 0}

            def fail_second_suite(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("r38 suite runtime boom")
                return original_runtime(*args, **kwargs)

            with patch.object(uo, "_ui_runtime", side_effect=fail_second_suite):
                response = client.post(f"/api/ui-suites/{sid}/run", headers=headers, json=body)
            parents = rows_since("ui_suite", sid, oldp)
            children = rows_since("ui_case", uid, oldc)
            check("suite per-case runtime 异常父子均 error/finished",
                  response.status_code == 500 and len(parents) == 1 and len(children) == 1 and
                  all(x["status"] == "error" and x["finished_at"] is not None
                      for x in parents + children),
                  f"{response.status_code} calls={calls} parents={parents} children={children}")

            uid = make_ui("suite-child-gate")
            sid = make_suite(uid, "suite-child-gate")
            oldp, oldc = before("ui_suite", sid), before("ui_case", uid)
            response = client.post(f"/api/ui-suites/{sid}/run", headers=headers, json=body)
            parents = rows_since("ui_suite", sid, oldp)
            children = rows_since("ui_case", uid, oldc)
            check("suite 1/1 passed 子 run gate 使用真实 rate 且 passed",
                  response.status_code == 200 and len(children) == 1 and
                  children[0]["gate_passed"] is True and children[0]["gate_reason"] == "passed" and
                  parents and parents[0]["gate_passed"] is True,
                  f"{response.status_code} parents={parents} children={children}")

            # R42：初始/最终 commit 后均不得依赖 refresh；最终响应严格 JSON。
            uid = make_ui("final-refresh")
            old = before("ui_case", uid)
            original_ui_refresh = Session.refresh
            ui_refresh = {"fired": False}

            def fail_ui_refresh(session, obj, *args, **kwargs):
                if isinstance(obj, m.AssetRun) and obj.target_type == "ui_case" and \
                        obj.target_id == uid and obj.status == "passed":
                    ui_refresh["fired"] = True
                    raise RuntimeError("ui postcommit refresh")
                return original_ui_refresh(session, obj, *args, **kwargs)

            with patch.object(Session, "refresh", fail_ui_refresh):
                response = client.post(f"/api/ui-cases/{uid}/run", headers=headers, json=body)
            rows = rows_since("ui_case", uid, old)
            check("R42 UI 最终 commit 后无 refresh 且 200/passed",
                  ui_refresh["fired"] is False and response.status_code == 200 and
                  rows and rows[-1]["status"] == "passed" and rows[-1]["gate_passed"],
                  f"fired={ui_refresh} http={response.status_code} rows={rows}")

            uid = make_ui("nonfinite-step")
            old = before("ui_case", uid)

            def nonfinite_ui(*args, **kwargs):
                return {"status": "success", "engine": "r42-fake",
                        "steps": [{"name": "bad", "status": "passed",
                                   "actual": float("inf")}], "logs": []}

            with patch.object(uo, "_post_ui", side_effect=nonfinite_ui):
                response = client.post(f"/api/ui-cases/{uid}/run", headers=headers, json=body)
            rows = rows_since("ui_case", uid, old)
            check("R42 UI non-finite step 不得 passed+500，终态 error/gate false",
                  response.status_code == 500 and rows and
                  rows[-1]["status"] == "error" and rows[-1]["finished_at"] and
                  rows[-1]["gate_passed"] is False,
                  f"http={response.status_code} body={response.text[:1000]} rows={rows}")

            uid = make_ui("db-error-safe")
            old = before("ui_case", uid)

            def failing_db_ingest(*args, **kwargs):
                from sqlalchemy.exc import DataError
                raise DataError("SELECT secret_sql_with_bind", {},
                                Exception("Token Infinity invalid"))

            with patch.object(uo, "_ingest_evidence", side_effect=failing_db_ingest):
                response = client.post(f"/api/ui-cases/{uid}/run", headers=headers, json=body)
            rows = rows_since("ui_case", uid, old)
            check("R43 DB 异常响应不泄露 SQL/Infinity，且 run error/finished",
                  response.status_code == 500 and "secret_sql_with_bind" not in response.text and
                  "Token Infinity" not in response.text and "数据库" in response.text and
                  rows and rows[-1]["status"] == "error" and rows[-1]["finished_at"],
                  f"http={response.status_code} body={response.text[:700]} rows={rows}")

            uid = make_ui("request-variable-inf")
            old = before("ui_case", uid)
            raw = ('{"environment_id":' + str(env["id"]) +
                   ',"variables":{"bad":1e400}}')
            response = client.post(f"/api/ui-cases/{uid}/run", headers={
                **headers, "content-type": "application/json"}, content=raw)
            rows = rows_since("ui_case", uid, old)
            check("R42 UI 请求变量 1e400 在 run/请求前 400 且零 run",
                  response.status_code == 400 and not rows,
                  f"http={response.status_code} rows={rows}")

            for field, raw_value in (("schedule_id", 1e400),
                                     ("case_version", 1e400),
                                     ("trigger_type", 1e400)):
                uid = make_ui(f"bad-meta-{field}")
                old = before("ui_case", uid)
                raw = ('{"environment_id":' + str(env["id"]) + ',"' + field + '":1e400}')
                response = client.post(f"/api/ui-cases/{uid}/run", headers={
                    **headers, "content-type": "application/json"}, content=raw)
                rows = rows_since("ui_case", uid, old)
                check(f"R42 UI {field}=1e400 400 且零 run",
                      response.status_code == 400 and not rows,
                      f"http={response.status_code} rows={rows}")
            uid = make_ui("bad-gate-policy-extra")
            old = before("ui_case", uid)
            raw = ('{"environment_id":' + str(env["id"]) +
                   ',"gate_policy":{"revision":0,"extra":1e400}}')
            response = client.post(f"/api/ui-cases/{uid}/run", headers={
                **headers, "content-type": "application/json"}, content=raw)
            rows = rows_since("ui_case", uid, old)
            check("R42 UI gate_policy.extra=inf 400 且零 run",
                  response.status_code == 400 and not rows,
                  f"http={response.status_code} rows={rows}")

            print("== 4. CI 写围栏异常不得被普通收口吞掉 ==")
            uid = make_ui("fence-propagation")
            db = SessionLocal()
            try:
                async def invoke_fence():
                    with patch.object(uo, "_run_api_setup",
                                      side_effect=CiWriteFenceLost("r38 fence lost")):
                        try:
                            await uo.run_ui_case(uid, body=body, db=db, user={
                                "username": "admin", "role": "admin"})
                            return "NO_EXCEPTION"
                        except Exception as exc:
                            return type(exc).__name__

                outcome = asyncio.run(invoke_fence())
            finally:
                db.close()
            check("CiWriteFenceLost 原样传播", outcome == "CiWriteFenceLost", outcome)

            print("== 5. API 非法阈值在外部请求/run 前 400 ==")
            aid = base.make_api(client, headers, pid, env["id"], "/api-invalid-quality", "GET")
            for field, raw in (("min_pass_rate", "NaN"), ("min_pass_rate", float("inf")),
                               ("max_failed", 1.5), ("max_failed", -1),
                               ("min_pass_rate", 101)):
                before_ids = new_ids = None
                with SessionLocal() as db:
                    before_ids = {x.id for x in db.query(m.AssetRun).filter_by(
                        target_type="api_case", target_id=aid).all()}
                response = client.post(
                    f"/api/api-cases/{aid}/run",
                    headers={**headers, "content-type": "application/json"},
                    content=json.dumps({"environment_id": env["id"], field: raw}))
                with SessionLocal() as db:
                    new_ids = {x.id for x in db.query(m.AssetRun).filter_by(
                        target_type="api_case", target_id=aid).all()} - before_ids
                check(f"API {field}={raw!r} 400 且零新增 run",
                      response.status_code == 400 and not new_ids,
                      f"{response.status_code} {response.text[:300]} runs={new_ids}")

            print("== 6. JUnit 同关联去重，不同 suite item 保留 ==")
            frozen = {"ref_type": "ui_case", "case_id": 42, "name": "ui-blocked",
                      "suite_item_id": "ui_suite:7:item:0", "suite_index": 0,
                      "target_refs": [{"target_type": "ui_suite", "target_id": 7}]}
            case_result = {"case_id": 42, "name": "ui-blocked", "status": "blocked",
                           "run_id": 5, "child_run_id": 5, "blocked": 1, "total": 0,
                           "steps": [], "error_message": "setup failed"}
            not_run = {"case_id": 42, "name": "ui-blocked", "status": "blocked",
                       "suite_item_id": "ui_suite:7:item:0", "suite_index": 0,
                       "run_id": 5, "child_run_id": 5, "ref_type": "ui_case",
                       "target_ref": {"target_type": "ui_suite", "target_id": 7},
                       "error": "setup failed"}
            asset = m.AssetRun(project_id=pid, target_type="ui_suite", target_id=7,
                               status="blocked", total=0, blocked=1,
                               steps=[case_result],
                               context={"case_results": [case_result], "not_run": [not_run],
                                        "gate_policy": {"selected_cases": [frozen]}}, gate={})
            item = m.CiRunItem(target_type="ui_suite", target_id=7,
                               target_name="suite", status="blocked", run_id=0)
            rows = test_rows_for_asset(asset, item)
            check("同一 case+suite_item 的 target_ref/target_refs 只生成一行",
                  len(rows) == 1 and rows[0].get("status") == "blocked", rows)

            selected, observed = [], []
            for index in (0, 1):
                item_id = f"ui_suite:8:item:{index}"
                selected.append({"ref_type": "ui_case", "case_id": 43, "name": "repeat",
                                  "suite_item_id": item_id, "suite_index": index,
                                  "target_refs": [{"target_type": "ui_suite", "target_id": 8}]})
                observed.append({"case_id": 43, "name": "repeat", "status": "blocked",
                                 "suite_item_id": item_id, "suite_index": index,
                                 "ref_type": "ui_case",
                                 "target_ref": {"target_type": "ui_suite", "target_id": 8},
                                 "error": f"blocked-{index}"})
            asset2 = m.AssetRun(project_id=pid, target_type="ui_suite", target_id=8,
                                 status="blocked", total=0, blocked=2, steps=[],
                                 context={"not_run": observed,
                                          "gate_policy": {"selected_cases": selected}}, gate={})
            item2 = m.CiRunItem(target_type="ui_suite", target_id=8,
                                target_name="repeat", status="blocked")
            rows2 = test_rows_for_asset(asset2, item2)
            check("同 case 两个不同 suite_item 不被误合并",
                  len(rows2) == 2 and
                  {x.get("suite_item_id") for x in rows2} ==
                  {"ui_suite:8:item:0", "ui_suite:8:item:1"}, rows2)

            print("== 7. R39 追加：观测计数/revision/跨 target/gate 故障 ==")
            for name, summary in (
                    ("negative failed", {"passed": 1, "failed": -1, "total": 1,
                                         "passed_rate": 100}),
                    ("fraction failed", {"passed": 1, "failed": 0.5, "total": 1.5,
                                         "passed_rate": 100}),
                    ("nan observed rate", {"passed": 1, "total": 2,
                                           "passed_rate": float("nan")}),
                    ("executed > total", {"passed": 2, "failed": 1, "total": 1,
                                          "passed_rate": 100})):
                gate = evaluate_gate(summary)
                check(f"非法观测 {name} 不得 passed", gate["passed"] is False and
                      "统计非法" in " ".join(gate["reasons"]), gate)
            for raw in (1.5, "1.5", "abc", True, [], 10**1000, float("inf")):
                try:
                    uo._ui_run_options({"gate_policy": {"revision": raw}})
                except Exception as exc:
                    rejected = getattr(exc, "status_code", None) == 400
                else:
                    rejected = False
                check(f"UI policy revision={raw!r} 400", rejected)
            aid_rev = base.make_api(client, headers, pid, env["id"], "/api-revision", "GET")
            response = client.post(f"/api/api-cases/{aid_rev}/run", headers=headers,
                                   json={"environment_id": env["id"],
                                         "gate_policy": {"revision": "abc"}})
            with SessionLocal() as db:
                revision_runs = db.query(m.AssetRun).filter_by(
                    target_type="api_case", target_id=aid_rev).count()
            check("API 非法 revision 在 run 前 400",
                  response.status_code == 400 and revision_runs == 0,
                  f"{response.status_code} runs={revision_runs}")

            selected3, observed3 = [], []
            for target_id, error in ((1, "one"), (2, "two")):
                item_id = "ui_suite:1:item:0"
                selected3.append({"ref_type": "ui_case", "case_id": 78,
                                  "suite_item_id": item_id,
                                  "target_refs": [{"target_type": "ui_suite",
                                                    "target_id": target_id}]})
                observed3.append({"case_id": 78, "ref_type": "ui_case",
                                  "status": "blocked", "suite_item_id": item_id,
                                  "error": error,
                                  "target_ref": {"target_type": "ui_suite",
                                                 "target_id": target_id}})
            asset3 = m.AssetRun(project_id=pid, target_type="ui_suite", target_id=999,
                                status="blocked", total=0, blocked=2, steps=[],
                                context={"not_run": observed3,
                                         "gate_policy": {"selected_cases": selected3}}, gate={})
            item3 = m.CiRunItem(target_type="ui_suite", target_id=999,
                                target_name="cross-target", status="blocked")
            rows3 = test_rows_for_asset(asset3, item3)
            check("相同 item 字符串跨 target 不被错并",
                  len(rows3) == 2 and {x.get("error") for x in rows3} == {"one", "two"}, rows3)

            gate_fault_ui = make_ui("final-gate-fault")
            gate_fault_sid = make_suite(gate_fault_ui, "final-gate-fault")
            oldp, oldc = before("ui_suite", gate_fault_sid), before("ui_case", gate_fault_ui)
            original_gate = uo.evaluate_gate
            gate_calls = {"n": 0}

            def fail_second_gate(*args, **kwargs):
                gate_calls["n"] += 1
                if gate_calls["n"] >= 2:
                    raise RuntimeError("r39 final gate boom")
                return original_gate(*args, **kwargs)

            with patch.object(uo, "evaluate_gate", side_effect=fail_second_gate):
                response = client.post(f"/api/ui-suites/{gate_fault_sid}/run",
                                       headers=headers, json=body)
            parents = rows_since("ui_suite", gate_fault_sid, oldp)
            children = rows_since("ui_case", gate_fault_ui, oldc)
            check("最终 gate 自身故障时父 run 仍 error/finished（最小 fail-closed gate）",
                  response.status_code == 500 and len(parents) == 1 and
                  parents[0]["status"] == "error" and parents[0]["finished_at"] is not None and
                  children and children[0]["finished_at"] is not None,
                  f"{response.status_code} parents={parents} children={children}")

            print("== 8. R39 最终：API 策略类型、布尔与执行后 gate 异常 ==")
            for raw in (123, [], "x", True):
                response = client.post(f"/api/api-cases/{aid_rev}/run", headers=headers,
                                       json={"environment_id": env["id"], "gate_policy": raw})
                with SessionLocal() as db:
                    count = db.query(m.AssetRun).filter_by(
                        target_type="api_case", target_id=aid_rev).count()
                check(f"API gate_policy={raw!r} 400 且零 run",
                      response.status_code == 400 and count == 0,
                      f"{response.status_code} {response.text[:250]} runs={count}")
            for raw in ("false", "0", 2, -1, [], "true"):
                response = client.post(f"/api/api-cases/{aid_rev}/run", headers=headers,
                                       json={"environment_id": env["id"], "allow_skipped": raw})
                check(f"allow_skipped={raw!r} 非明确 bool/0/1 时 400",
                      response.status_code == 400,
                      f"{response.status_code} {response.text[:250]}")
            for raw, expected in ((0, False), (1, True), (False, False), (True, True), (None, False)):
                parsed = uo._ui_run_options({"allow_skipped": raw})
                check(f"allow_skipped={raw!r} 严格解析为 {expected}",
                      parsed["allow_skipped"] is expected, parsed)
            malformed_expected = [{"ref_type": "api_case", "case_id": aid_rev,
                                   "target_refs": 1}]
            response = client.post(f"/api/api-cases/{aid_rev}/run", headers=headers,
                                   json={"environment_id": env["id"],
                                         "expected_cases": malformed_expected})
            with SessionLocal() as db:
                count = db.query(m.AssetRun).filter_by(
                    target_type="api_case", target_id=aid_rev).count()
            check("API malformed expected_cases 在执行前 400/零 run",
                  response.status_code == 400 and count == 0,
                  f"{response.status_code} runs={count}")

            gate_fault_api = base.make_api(client, headers, pid, env["id"],
                                           "/api-runtime-gate-fault", "GET")
            old_api = before("api_case", gate_fault_api)
            with patch("web.routers.api_core.evaluate_gate",
                       side_effect=RuntimeError("api final gate boom")):
                response = client.post(f"/api/api-cases/{gate_fault_api}/run",
                                       headers=headers, json=body)
            api_rows = rows_since("api_case", gate_fault_api, old_api)
            check("API 合法输入但最终 gate 运行时异常仍 error/finished",
                  response.status_code == 500 and len(api_rows) == 1 and
                  api_rows[0]["status"] == "error" and api_rows[0]["finished_at"] is not None,
                  f"{response.status_code} rows={api_rows}")

            suite_gate_api = base.must(client.post("/api/api-suites", headers=headers, json={
                "project_id": pid, "name": "api-suite-gate-fault",
                "case_ids": [gate_fault_api]}), 201)["id"]
            old_suite = before("api_suite", suite_gate_api)
            with patch("web.routers.api_core.evaluate_gate",
                       side_effect=RuntimeError("api suite final gate boom")):
                response = client.post(f"/api/api-suites/{suite_gate_api}/run",
                                       headers=headers, json=body)
            suite_rows = rows_since("api_suite", suite_gate_api, old_suite)
            check("API suite 最终 gate 异常父 run error/finished",
                  response.status_code == 500 and len(suite_rows) == 1 and
                  suite_rows[0]["status"] == "error" and suite_rows[0]["finished_at"] is not None,
                  f"{response.status_code} rows={suite_rows}")

            trace_fault_api = base.make_api(client, headers, pid, env["id"],
                                            "/api-trace-fault", "GET")
            old_api = before("api_case", trace_fault_api)
            with patch("web.routers.api_core.traceability.record_run_links",
                       side_effect=RuntimeError("api trace boom")):
                response = client.post(f"/api/api-cases/{trace_fault_api}/run",
                                       headers=headers, json=body)
            api_rows = rows_since("api_case", trace_fault_api, old_api)
            check("trace 与 run 同事务：trace 异常不得留下 500+passed",
                  response.status_code == 500 and len(api_rows) == 1 and
                  api_rows[0]["status"] == "error" and
                  api_rows[0]["gate_passed"] is False and api_rows[0]["finished_at"] is not None,
                  f"{response.status_code} rows={api_rows}")

            trace_fault_suite_case = base.make_api(client, headers, pid, env["id"],
                                                    "/api-suite-trace-fault", "GET")
            trace_fault_suite = base.must(client.post("/api/api-suites", headers=headers, json={
                "project_id": pid, "name": "api-suite-trace-fault",
                "case_ids": [trace_fault_suite_case]}), 201)["id"]
            old_suite = before("api_suite", trace_fault_suite)
            with patch("web.routers.api_core.traceability._upsert_link",
                       side_effect=RuntimeError("api suite trace boom")):
                response = client.post(f"/api/api-suites/{trace_fault_suite}/run",
                                       headers=headers, json=body)
            suite_rows = rows_since("api_suite", trace_fault_suite, old_suite)
            check("suite trace 异常后父 run error/finished 且非 passed",
                  response.status_code == 500 and len(suite_rows) == 1 and
                  suite_rows[0]["status"] == "error" and
                  suite_rows[0]["gate_passed"] is False and suite_rows[0]["finished_at"] is not None,
                  f"{response.status_code} rows={suite_rows}")

            response_redact_case = base.make_api(client, headers, pid, env["id"],
                                                  "/api-response-redact", "GET")
            response_redact_suite = base.must(client.post("/api/api-suites", headers=headers, json={
                "project_id": pid, "name": "api-response-redact",
                "case_ids": [response_redact_case]}), 201)["id"]
            old_suite = before("api_suite", response_redact_suite)
            original_run_case = api_flow.run_case

            def passed_run_case(*args, **kwargs):
                return {"status": "passed", "passed": 1, "failed": 0, "error": 0,
                        "timeout": 0, "skipped": 0, "blocked": 0, "total": 1,
                        "passed_rate": 100.0, "steps": [
                            {"name": "request", "type": "request", "status": "passed",
                             "request": {"method": "GET", "url": "http://local/test"},
                             "logs": []}], "cases": [], "variables": {}}

            original_redact = api_assets.redact_evidence
            original_commit = Session.commit
            armed = {"after_commit": False, "fired": False}

            def arm_after_commit(session, *args, **kwargs):
                is_suite = isinstance(session, Session) and any(
                    isinstance(obj, m.AssetRun) and obj.target_type == "api_suite" and
                    obj.status in ("passed", "failed", "error", "timeout", "blocked")
                    for obj in session.identity_map.values())
                result = original_commit(session, *args, **kwargs)
                # 只在父 suite 主结果提交后武装；之后任何脱敏调用都属于
                # 旧版“提交后响应组装”路径，应直接让测试失败。
                if is_suite:
                    armed["after_commit"] = True
                return result

            def fail_after_commit(value, *args, **kwargs):
                if armed["after_commit"] and not armed["fired"]:
                    armed["fired"] = True
                    raise RuntimeError("postcommit response redact")
                return original_redact(value, *args, **kwargs)

            with patch.object(api_flow, "run_case", side_effect=passed_run_case), \
                    patch.object(Session, "commit", arm_after_commit), \
                    patch.object(api_assets, "redact_evidence",
                                 side_effect=fail_after_commit):
                response = TestClient(app, raise_server_exceptions=True).post(
                    f"/api/api-suites/{response_redact_suite}/run",
                    headers=headers, json=body)
            suite_rows = rows_since("api_suite", response_redact_suite, old_suite)
            check("不存在提交后第二次响应脱敏：探针不会触发且 suite passed",
                  armed["fired"] is False and response.status_code == 200 and
                  len(suite_rows) == 1 and suite_rows[0]["status"] == "passed" and
                  suite_rows[0]["gate_passed"] is True,
                  f"fired={armed} http={response.status_code} body={response.text[:800]} rows={suite_rows}")

            # R43：API suite/执行阶段 DB 异常也必须 rollback、安全摘要、500。
            db_error_case = base.make_api(client, headers, pid, env["id"],
                                           "/api-db-exec-error", "GET")
            old_db_error = before("api_case", db_error_case)

            def db_exec_error(*args, **kwargs):
                from sqlalchemy.exc import DataError
                raise DataError("SELECT api_exec_secret", {"secret": "bind-value"},
                                Exception("Token Infinity invalid"))

            with patch.object(api_flow, "run_case", side_effect=db_exec_error):
                response = client.post(f"/api/api-cases/{db_error_case}/run",
                                       headers=headers, json=body)
            db_error_rows = rows_since("api_case", db_error_case, old_db_error)
            check("R43 API 执行阶段 DB 异常安全 500 且 run error/finished",
                  response.status_code == 500 and "api_exec_secret" not in response.text and
                  "bind-value" not in response.text and db_error_rows and
                  db_error_rows[-1]["status"] == "error" and
                  db_error_rows[-1]["finished_at"] is not None,
                  f"http={response.status_code} body={response.text[:600]} rows={db_error_rows}")

            db_error_suite = base.must(client.post("/api/api-suites", headers=headers, json={
                "project_id": pid, "name": "api-db-suite-error",
                "case_ids": [db_error_case]}), 201)["id"]
            old_db_suite = before("api_suite", db_error_suite)

            def db_save_error(*args, **kwargs):
                from sqlalchemy.exc import DataError
                raise DataError("SELECT api_suite_save_secret", {"secret": "bind-value"},
                                Exception("Token Infinity invalid"))

            with patch.object(api_core, "_save_asset_run", side_effect=db_save_error):
                response = client.post(f"/api/api-suites/{db_error_suite}/run",
                                       headers=headers, json=body)
            db_suite_rows = rows_since("api_suite", db_error_suite, old_db_suite)
            check("R43 API suite DB 异常安全 500，summary/gate 不含 SQL",
                  response.status_code == 500 and "api_suite_save_secret" not in response.text and
                  db_suite_rows and db_suite_rows[-1]["status"] == "error" and
                  db_suite_rows[-1]["finished_at"] is not None and
                  "api_suite_save_secret" not in str(db_suite_rows[-1]),
                  f"http={response.status_code} body={response.text[:600]} rows={db_suite_rows}")

            # R41-01：完整响应/落库 evidence 必须在最终 commit 前通过与
            # FastAPI JSONResponse 相同的严格 allow_nan=False 校验。
            nonfinite_case = base.make_api(client, headers, pid, env["id"],
                                            "/api-nonfinite", "GET")
            old_api = before("api_case", nonfinite_case)

            def nonfinite_run_case(*args, **kwargs):
                evidence = passed_run_case(*args, **kwargs)
                evidence["assertions"] = [{"actual": float("inf"), "passed": True}]
                return evidence

            with patch.object(api_flow, "run_case", side_effect=nonfinite_run_case):
                response = client.post(f"/api/api-cases/{nonfinite_case}/run",
                                       headers=headers, json=body)
            api_rows = rows_since("api_case", nonfinite_case, old_api)
            check("R41 单例 non-finite evidence 收口为 error 而非 passed+500",
                  response.status_code == 500 and len(api_rows) == 1 and
                  api_rows[0]["status"] == "error" and
                  api_rows[0]["gate_passed"] is False and
                  api_rows[0]["finished_at"] is not None,
                  f"http={response.status_code} rows={api_rows}")
            raw_bad_variables = ('{"environment_id":' + str(env["id"]) +
                                 ',"variables":{"bad":1e400}}')
            old_raw_bad = before("api_case", nonfinite_case)
            raw_response = client.post(f"/api/api-cases/{nonfinite_case}/run", headers={
                **headers, "content-type": "application/json"}, content=raw_bad_variables)
            raw_rows = rows_since("api_case", nonfinite_case, old_raw_bad)
            check("R42 API 请求变量 1e400 在 run/请求前 400 且零 run",
                  raw_response.status_code == 400 and not raw_rows,
                  f"http={raw_response.status_code} rows={raw_rows}")
            for field, raw_value in (("task_id", 1e400), ("trigger_type", 1e400)):
                old_meta = before("api_case", nonfinite_case)
                raw = ('{"environment_id":' + str(env["id"]) + ',"' + field + '":1e400}')
                meta_response = client.post(f"/api/api-cases/{nonfinite_case}/run",
                                            headers={**headers, "content-type": "application/json"},
                                            content=raw)
                meta_rows = rows_since("api_case", nonfinite_case, old_meta)
                check(f"R42 API {field}=1e400 400 且零 run",
                      meta_response.status_code == 400 and not meta_rows,
                      f"http={meta_response.status_code} rows={meta_rows}")

            if api_rows:
                with SessionLocal() as db:
                    run_id = db.query(m.AssetRun).filter_by(
                        target_type="api_case", target_id=nonfinite_case).order_by(
                        m.AssetRun.id.desc()).first().id
                gate_env = os.environ.copy()
                gate = subprocess.run([sys.executable, "-m", "ci.gate", "--run-id",
                                       str(run_id), "--json"], cwd=ROOT, env=gate_env,
                                      capture_output=True, text=True, timeout=60)
                check("R41 异常 run 的真实 ci.gate 进程退出 2，绝不 exit 0",
                      gate.returncode == 2 and '"passed": true' not in gate.stdout,
                      f"rc={gate.returncode} stdout={gate.stdout[-500:]} stderr={gate.stderr[-300:]}")

            nonfinite_suite_case = base.make_api(client, headers, pid, env["id"],
                                                  "/api-nonfinite-suite", "GET")
            nonfinite_suite = base.must(client.post("/api/api-suites", headers=headers, json={
                "project_id": pid, "name": "api-nonfinite-suite",
                "case_ids": [nonfinite_suite_case]}), 201)["id"]
            old_nonfinite_suite = before("api_suite", nonfinite_suite)
            with patch.object(api_flow, "run_case", side_effect=nonfinite_run_case):
                response = client.post(f"/api/api-suites/{nonfinite_suite}/run",
                                       headers=headers, json=body)
            suite_rows = rows_since("api_suite", nonfinite_suite, old_nonfinite_suite)
            check("R41 套件 non-finite evidence 父 run error/finished 且 gate false",
                  response.status_code == 500 and len(suite_rows) == 1 and
                  suite_rows[0]["status"] == "error" and
                  suite_rows[0]["gate_passed"] is False and
                  suite_rows[0]["finished_at"] is not None,
                  f"http={response.status_code} body={response.text[:500]} rows={suite_rows}")

            hidden_nonfinite_case = base.make_api(client, headers, pid, env["id"],
                                                   "/api-hidden-nonfinite", "GET")
            old_hidden = before("api_case", hidden_nonfinite_case)

            def hidden_nonfinite_run_case(*args, **kwargs):
                evidence = passed_run_case(*args, **kwargs)
                evidence["setup"] = {"status_detail": float("nan")}
                return evidence

            with patch.object(api_flow, "run_case", side_effect=hidden_nonfinite_run_case):
                response = client.post(f"/api/api-cases/{hidden_nonfinite_case}/run",
                                       headers=headers, json=body)
            hidden_rows = rows_since("api_case", hidden_nonfinite_case, old_hidden)
            check("R41 顶层 setup 子树 NaN 也在 commit 前 fail closed",
                  response.status_code == 500 and hidden_rows and
                  hidden_rows[-1]["status"] == "error" and
                  hidden_rows[-1]["gate_passed"] is False,
                  f"http={response.status_code} rows={hidden_rows}")

            # R41-02：最终 commit 后不再 refresh；若仍调用，本次注入会让旧版
            # 在 commit 成功后 500 并留下 passed。新版应 fired=false、200/pass。
            refresh_case = base.make_api(client, headers, pid, env["id"],
                                          "/api-final-refresh", "GET")
            refresh_suite = base.must(client.post("/api/api-suites", headers=headers, json={
                "project_id": pid, "name": "api-final-refresh",
                "case_ids": [refresh_case]}), 201)["id"]
            old_refresh = before("api_suite", refresh_suite)
            original_refresh = Session.refresh
            refresh_probe = {"fired": False}

            def fail_final_refresh(session, obj, *args, **kwargs):
                if (isinstance(obj, m.AssetRun) and obj.target_type == "api_suite" and
                        obj.target_id == refresh_suite and obj.status == "passed"):
                    refresh_probe["fired"] = True
                    raise RuntimeError("postcommit refresh must not be called")
                return original_refresh(session, obj, *args, **kwargs)

            with patch.object(api_flow, "run_case", side_effect=passed_run_case), \
                    patch.object(Session, "refresh", fail_final_refresh):
                response = client.post(f"/api/api-suites/{refresh_suite}/run",
                                       headers=headers, json=body)
            refresh_rows = rows_since("api_suite", refresh_suite, old_refresh)
            check("R41 最终 commit 后无 refresh，正常 200/passed",
                  refresh_probe["fired"] is False and response.status_code == 200 and
                  refresh_rows and refresh_rows[0]["status"] == "passed" and
                  refresh_rows[0]["gate_passed"] is True,
                  f"fired={refresh_probe} http={response.status_code} rows={refresh_rows}")
            try:
                schedules._validate_policy({"trigger_timeout_seconds": True})
            except Exception as exc:
                bool_timeout_rejected = getattr(exc, "status_code", None) == 400
            else:
                bool_timeout_rejected = False
            check("调度保存期拒绝 bool 超时，不与数字 1 混淆", bool_timeout_rejected)
            for key in ("max_attempts", "lease_seconds"):
                for raw in (True, 1.5, "1.5", float("nan"), float("inf"), 0, 11):
                    try:
                        schedules._validate_policy({key: raw})
                    except Exception as exc:
                        rejected = getattr(exc, "status_code", None) == 400
                    else:
                        rejected = False
                    check(f"调度 {key}={raw!r} 非 1..10 整数时 400", rejected)
                check(f"调度 {key}='3' 数字字符串仍接受并归一为 3",
                      schedules._validate_policy({key: "3"})[key] == 3)

            for raw in ("false", "0", float("nan"), float("inf")):
                try:
                    schedules._validate_policy({"allow_skipped": raw}
                                                if isinstance(raw, str) else
                                                {"min_pass_rate": raw})
                except Exception as exc:
                    rejected = getattr(exc, "status_code", None) == 400
                else:
                    rejected = False
                check(f"调度保存期拒绝非法 policy {raw!r}", rejected)
    finally:
        uo._post_ui = original_post
        uo._ui_runtime = original_runtime

    print(f"\nP2 REVIEW R38 VERIFY: {PASS} passed, 0 failed")
    print(f"DATABASE: {os.environ['DATABASE_URL']}")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
