"""P1 第十二轮 Review：零有效执行不得在 JUnit 中保留 passed 容器。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p1_review_r12_"))
os.environ["DATABASE_URL"] = f"sqlite:///{TMP / 'review.db'}"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import init_db  # noqa: E402

PASS = 0


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}", flush=True)


def must(r, code=200):
    if r.status_code != code:
        raise AssertionError(f"{r.status_code} {r.text[:1000]}")
    return r.json() if r.content else None


def wait_ci(c, h, rid):
    for _ in range(160):
        d = must(c.get(f"/api/ci/runs/{rid}", headers=h))
        if d["status"] not in ("queued", "running"):
            return d
        time.sleep(0.05)
    raise AssertionError("CI timeout")


def junit_counts(text):
    root = ET.fromstring(text)
    suite = root.find("testsuite") if root.tag != "testsuite" else root
    return {
        "tests": int(root.attrib.get("tests", suite.attrib.get("tests", 0))),
        "failures": int(root.attrib.get("failures", 0)),
        "errors": int(root.attrib.get("errors", 0)),
        "skipped": int(root.attrib.get("skipped", 0)),
        "failure_nodes": len(root.findall(".//failure")),
        "error_nodes": len(root.findall(".//error")),
        "skipped_nodes": len(root.findall(".//skipped")),
        "xml": text,
    }


def main():
    init_db()
    with TestClient(app) as c:
        login = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}))
        h = {"Authorization": "Bearer " + login["token"]}
        pid = must(c.post("/api/projects", headers=h, json={"name": "review-r12"}), 201)["id"]
        env = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "env", "base_url": "http://127.0.0.1:9"}), 201)
        tok = must(c.post("/api/ci/service-tokens", headers=h, json={
            "project_id": pid, "name": "ci", "scopes": ["ci:trigger", "ci:read", "ci:report"]}), 201)["token"]
        ch = {"Authorization": "Bearer " + tok}

        variants = {
            "empty-if": [{"type": "if", "name": "empty-if", "condition": "False", "then": []}],
            "zero-loop": [{"type": "loop", "name": "zero-loop", "count": 0, "body": []}],
            "wait-only": [{"type": "wait", "name": "wait-only", "ms": 0}],
        }
        for name, steps in variants.items():
            case = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": name, "status": "enabled", "reviewed_by": "qa",
                "environment_id": env["id"], "steps": steps}), 201)
            trig = must(c.post("/api/ci/trigger", headers=ch, json={
                "project_id": pid, "case_ids": [case["id"]],
                "environment_id": env["id"]}), 202)
            ci = wait_ci(c, ch, trig["ci_run_id"])
            check(f"{name}: CI blocked/exit2/no_effective_tests",
                  ci["status"] == "blocked" and ci["exit_code"] == 2 and
                  ci["gate"]["reason_code"] == "no_effective_tests",
                  {"status": ci["status"], "exit": ci["exit_code"], "gate": ci["gate"]})
            jr = c.get(f"/api/ci/runs/{trig['ci_run_id']}/junit", headers=ch)
            counts = junit_counts(jr.text)
            check(f"{name}: JUnit tests>=1/errors>=1/error node，不能是无失败 passed",
                  counts["tests"] >= 1 and counts["errors"] >= 1 and
                  counts["error_nodes"] >= 1 and counts["failures"] == 0,
                  counts)

    print(f"\nP1 REVIEW R12 VERIFY: {PASS} passed, 0 failed")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
