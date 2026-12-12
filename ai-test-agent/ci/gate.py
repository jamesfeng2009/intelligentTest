"""CI 门禁最小入口（P0-03/P0-13）。

从已完成的 Task 或 AssetRun 读取统一 gate，输出机器可读摘要和 JUnit，
并以 gate.exit_code 退出。完整触发协议/Service Token/轮询属于 P1-01/02。

用法：
  python3 -m ci.gate --database-url sqlite:///data/test.db --task-id 123 \
      --junit ci-results/junit.xml
  python3 -m ci.gate --database-url ... --run-id 456 --pr-comment comment.md
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _flatten(value):
    from web.execution import flatten_rows
    return list(flatten_rows(value))


def _rows_from_task(task) -> list[dict]:
    return _flatten((task.result or {}).get("results"))


def _rows_from_run(run) -> list[dict]:
    rows = []
    for step in run.steps or []:
        rows.append(step)
        for case in step.get("cases") or []:
            rows.extend(case.get("steps") or [])
    return rows


def write_junit(path: Path, *, name: str, rows: list[dict], counts: dict,
                gate: dict, run_ref: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    suite = ET.Element("testsuite", {
        "name": name,
        "tests": str(len(rows)),
        "failures": str(sum(1 for r in rows if r.get("status") == "failed")),
        "errors": str(sum(1 for r in rows if r.get("status") in ("error", "blocked", "timeout", "cancelled"))),
        "skipped": str(sum(1 for r in rows if r.get("status") == "skipped")),
        "time": f"{sum(float(r.get('duration_ms') or 0) for r in rows) / 1000:.3f}",
        "timestamp": run_ref,
    })
    for row in rows:
        status = row.get("status") or "error"
        case = ET.SubElement(suite, "testcase", {
            "classname": str(row.get("agent") or row.get("suite") or name),
            "name": str(row.get("name") or row.get("id") or "unnamed"),
            "time": f"{float(row.get('duration_ms') or 0) / 1000:.3f}",
        })
        if status == "failed":
            ET.SubElement(case, "failure", {"message": str(row.get("error") or "断言失败")[:1000]}).text = json.dumps(
                row.get("assertions") or row, ensure_ascii=False, default=str)[:20000]
        elif status in ("error", "blocked", "timeout", "cancelled"):
            ET.SubElement(case, "error", {"type": status,
                                          "message": str(row.get("error") or status)[:1000]}).text = str(
                row.get("logs") or row.get("error") or "")[:20000]
        elif status == "skipped":
            ET.SubElement(case, "skipped", {"message": str(row.get("error") or "skipped")[:800]})
    ET.SubElement(suite, "properties").append(ET.Element("property", {
        "name": "ai-test-gate", "value": json.dumps(gate, ensure_ascii=False, sort_keys=True)}))
    tree = ET.ElementTree(suite)
    ET.indent(tree, space="  ")
    tree.write(path, encoding="utf-8", xml_declaration=True)


def _wait_for_ci_run(base_url: str, token: str, run_id: int, timeout: float,
                     interval: float, fail_fast: bool = False) -> tuple[dict | None, int]:
    """通过真实 HTTP 等待 CI；等待超时是协议错误 5，不修改服务端运行。"""
    import time
    import requests

    base = base_url.rstrip("/")
    headers = {"Authorization": "Bearer " + token}
    deadline = time.monotonic() + max(0.1, timeout)
    last = None
    while True:
        try:
            response = requests.get(f"{base}/api/ci/runs/{run_id}", headers=headers, timeout=15)
        except requests.RequestException as exc:
            return {"reason_code": "ci_query_failed", "error_type": type(exc).__name__,
                    "message": "无法查询 CI 运行，未将平台故障解释为测试通过",
                    "exit_code": 5}, 5
        if response.status_code != 200:
            return {"reason_code": "ci_query_failed", "http_status": response.status_code,
                    "response": response.text[:1000], "exit_code": 5}, 5
        last = response.json()
        terminal = last.get("status") in ("passed", "failed", "error", "timeout", "blocked", "cancelled")
        if terminal:
            exit_code = last.get("exit_code")
            return last, int(exit_code) if exit_code is not None else 2
        if fail_fast:
            failed = [x for x in last.get("targets") or [] if x.get("status") in
                      ("failed", "error", "timeout", "blocked")]
            if failed:
                last["fail_fast_stop"] = True
                statuses = {x.get("status") for x in failed}
                if "timeout" in statuses:
                    exit_code = 3
                elif statuses & {"error", "blocked", "cancelled"}:
                    exit_code = 2
                else:
                    exit_code = 1
                return last, exit_code
        if time.monotonic() >= deadline:
            return {"reason_code": "wait_timeout", "exit_code": 5, "ci_run_id": run_id,
                    "status": last.get("status"), "message": f"等待 {timeout}s 超时；运行未被取消或改判"}, 5
        time.sleep(max(0.05, interval))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="读取 CI/Task/AssetRun 并按统一门禁退出")
    parser.add_argument("--task-id", type=int)
    parser.add_argument("--run-id", type=int)
    parser.add_argument("--ci-run-id", type=int)
    parser.add_argument("--wait", action="store_true", help="通过 HTTP 等待 --ci-run-id 终态")
    parser.add_argument("--base-url", default=os.environ.get("AI_TEST_BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--token", default=os.environ.get("AI_TEST_CI_TOKEN", ""))
    parser.add_argument("--wait-timeout", type=float, default=1800)
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--fail-fast", action="store_true")
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL", ""))
    parser.add_argument("--junit", default="")
    parser.add_argument("--pr-comment", default="")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    if not args.task_id and not args.run_id and not args.ci_run_id:
        print(json.dumps({"reason_code": "invalid_ci_arguments", "exit_code": 4}, ensure_ascii=False))
        return 4
    if args.wait:
        if not args.ci_run_id:
            print(json.dumps({"reason_code": "wait_requires_ci_run", "exit_code": 5}, ensure_ascii=False))
            return 5
        if not args.token:
            print(json.dumps({"reason_code": "ci_token_required", "exit_code": 5}, ensure_ascii=False))
            return 5
        payload, code = _wait_for_ci_run(args.base_url, args.token, args.ci_run_id,
                                         args.wait_timeout, args.poll_interval, args.fail_fast)
        if code != 5 and args.junit:
            # 等待进程通常不共享服务端 DB；通过已鉴权 API 获取同一不可变运行的 JUnit。
            try:
                response = requests.get(
                    f"{args.base_url.rstrip('/')}/api/ci/runs/{args.ci_run_id}/junit",
                    headers={"Authorization": f"Bearer {args.token}"}, timeout=20)
                if response.status_code != 200:
                    payload = {"reason_code": "junit_download_failed",
                               "http_status": response.status_code, "exit_code": 5}
                    code = 5
                else:
                    path = Path(args.junit)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(response.content)
                    payload["junit"] = args.junit
            except requests.RequestException as exc:
                payload = {"reason_code": "junit_download_failed",
                           "error_type": type(exc).__name__, "exit_code": 5}
                code = 5
        if args.as_json or code == 5:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(f"[ci-run:{args.ci_run_id}] status={payload.get('status')} "
                  f"gate={payload.get('gate', {}).get('decision')} reason={payload.get('reason_code')} "
                  f"exit={code}")
        return code
    if args.database_url:
        os.environ["DATABASE_URL"] = args.database_url

    from web.db import SessionLocal
    from web import models as m
    from web.execution import evaluate_gate

    db = SessionLocal()
    try:
        if args.task_id:
            obj = db.get(m.Task, args.task_id)
            if obj is None:
                print(json.dumps({"reason_code": "task_not_found", "task_id": args.task_id,
                                  "exit_code": 5}, ensure_ascii=False))
                return 5
            result = obj.result or {}
            run_gate = result.get("gate") or evaluate_gate(result)
            rows = _rows_from_task(obj)
            counts = result
            ref = f"task:{obj.id}"
            title = obj.title
            if args.pr_comment:
                from ci.feedback import build_pr_comment
                comment = build_pr_comment(db, obj.id)
                Path(args.pr_comment).parent.mkdir(parents=True, exist_ok=True)
                Path(args.pr_comment).write_text(comment, encoding="utf-8")
        elif args.ci_run_id:
            from ci.reports import build_junit
            obj = db.get(m.CiRun, args.ci_run_id)
            if obj is None:
                print(json.dumps({"reason_code": "ci_run_not_found", "ci_run_id": args.ci_run_id,
                                  "exit_code": 5}, ensure_ascii=False))
                return 5
            items = db.query(m.CiRunItem).filter_by(ci_run_id=obj.id).order_by(m.CiRunItem.id).all()
            assets = {x.id: x for x in __import__("ci.reports", fromlist=["ci_asset_runs"]).ci_asset_runs(db, obj)}
            run_gate = obj.gate or evaluate_gate({"total": 0})
            counts = run_gate.get("counts") or run_gate
            ref = f"ci-run:{obj.id}"
            title = f"CI Run #{obj.id}"
            exit_code = run_gate.get("exit_code")
            exit_code = int(exit_code) if exit_code is not None else 2
            report_path = f"/api/ci/runs/{obj.id}/report"
            report_url = args.base_url.rstrip("/") + report_path if args.base_url else report_path
            failed_cases = []
            failed_targets = list(run_gate.get("failed_targets") or [])
            for item in items:
                result = item.result or {}
                for case in result.get("cases") or []:
                    if isinstance(case, dict) and case.get("status") in ("failed", "error", "timeout", "blocked"):
                        failed_cases.append({"name": case.get("name") or f"case:{case.get('case_id')}",
                                             "case_id": case.get("case_id"), "status": case.get("status"),
                                             "error": case.get("error") or case.get("error_message") or ""})
                if item.status in ("failed", "error", "timeout", "blocked") and \
                        not any(x.get("target_id") == item.target_id for x in failed_targets):
                    failed_targets.append({"target_type": item.target_type, "target_id": item.target_id,
                                           "name": item.target_name, "status": item.status,
                                           "run_id": item.run_id, "error": item.error})
            payload = {"ref": ref, "title": title, "ci_run_id": obj.id, "run_id": obj.id,
                       "status": obj.status, "reason_code": run_gate.get("reason_code"),
                       "failed_targets": failed_targets, "failed_cases": failed_cases,
                       "report_url": report_url,
                       "junit_url": f"/api/ci/runs/{obj.id}/junit",
                       "counts": {k: counts.get(k, 0) for k in
                                  ("total", "passed", "failed", "error", "timeout", "skipped", "blocked", "passed_rate")},
                       "gate": run_gate, "exit_code": exit_code}
            if args.junit:
                path = Path(args.junit); path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(build_junit(obj, items, assets))
                payload["junit"] = args.junit
            if args.as_json:
                print(json.dumps(payload, ensure_ascii=False))
            else:
                print(f"[{ref}] {title}")
                print(f"total={payload['counts']['total']} passed={payload['counts']['passed']} "
                      f"failed={payload['counts']['failed']} error={payload['counts']['error']} "
                      f"timeout={payload['counts']['timeout']} blocked={payload['counts']['blocked']} "
                      f"rate={payload['counts']['passed_rate']}%")
                print(f"gate={run_gate.get('decision')} reason={run_gate.get('reason_code')} "
                      f"exit={payload['exit_code']}: {'; '.join(run_gate.get('reasons') or [])}")
            return exit_code
        else:
            obj = db.get(m.AssetRun, args.run_id)
            if obj is None:
                print(json.dumps({"reason_code": "run_not_found", "run_id": args.run_id,
                                  "exit_code": 5}, ensure_ascii=False))
                return 5
            run_gate = obj.gate or evaluate_gate({
                "passed": obj.passed, "failed": obj.failed, "error": obj.error,
                "timeout": obj.timeout, "skipped": obj.skipped, "blocked": obj.blocked})
            rows = _rows_from_run(obj)
            counts = {"passed": obj.passed, "failed": obj.failed, "error": obj.error,
                      "timeout": obj.timeout, "skipped": obj.skipped, "blocked": obj.blocked,
                      "total": obj.total, "passed_rate": obj.passed_rate}
            ref = f"run:{obj.id}"
            title = f"{obj.target_type} #{obj.target_id}"

        exit_code = run_gate.get("exit_code")
        exit_code = int(exit_code) if exit_code is not None else 2
        payload = {"ref": ref, "title": title, "task_id": obj.id if args.task_id else None,
                   "run_id": obj.id if args.run_id else None,
                   "reason_code": run_gate.get("reason_code"),
                   "report_url": f"/api/ci/runs/{obj.id}/report" if args.ci_run_id else None,
                   "counts": {k: counts.get(k, 0) for k in
                   ("total", "passed", "failed", "error", "timeout", "skipped", "blocked", "passed_rate")},
                   "gate": run_gate, "exit_code": exit_code}
        if args.junit:
            write_junit(Path(args.junit), name=title, rows=rows, counts=counts, gate=run_gate, run_ref=ref)
            payload["junit"] = args.junit
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(f"[{ref}] {title}")
            print(f"total={payload['counts']['total']} passed={payload['counts']['passed']} "
                  f"failed={payload['counts']['failed']} error={payload['counts']['error']} "
                  f"timeout={payload['counts']['timeout']} blocked={payload['counts']['blocked']} "
                  f"rate={payload['counts']['passed_rate']}%")
            print(f"gate={run_gate.get('decision')} reason={run_gate.get('reason_code')} "
                  f"exit={payload['exit_code']}: {'; '.join(run_gate.get('reasons') or [])}")
        # 进程退出码不使用 `or`：0 是成功，不能被当成 falsy 后回退为 2。
        return int(run_gate["exit_code"])
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
