"""P0-03/P0-13 真实 CLI 退出码、JUnit、PR 评论一致性验收。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="p0_ci_gate_")
DB = f"{TMP}/ci.db"
os.environ["DATABASE_URL"] = f"sqlite:///{DB}"
sys.path.insert(0, str(ROOT))

from web.db import init_db, SessionLocal
from web import models as m
from web.execution import summarize, apply_gate, evaluate_gate

PASS = 0


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def make_task(db, name, rows, **thresholds):
    stats = summarize(rows)
    result = apply_gate(stats, evaluate_gate(stats, **thresholds))
    t = m.Task(project_id=1, title=name, task_type="api", status="done" if result["gate"]["passed"] else "failed",
               requirement="ci", result=result, created_at=datetime.now(), finished_at=datetime.now())
    db.add(t); db.commit(); db.refresh(t)
    return t


def run_cli(*args):
    env = dict(os.environ, DATABASE_URL=f"sqlite:///{DB}")
    p = subprocess.run([sys.executable, "-m", "ci.gate", "--database-url", f"sqlite:///{DB}", *args],
                       cwd=ROOT, env=env, text=True, capture_output=True, timeout=30)
    return p


def main():
    init_db()
    with SessionLocal() as db:
        db.add(m.Project(id=1, name="ci", owner_id=None)); db.commit()
        passing = make_task(db, "pass", [{"name": "ok", "status": "passed"}])
        failing = make_task(db, "assert", [{"name": "bad", "status": "failed", "error": "expected 200 got 500"}])
        error = make_task(db, "error", [{"name": "down", "status": "error", "error": "connect refused"}],
                          min_pass_rate=0, max_failed=999)
        timeout = make_task(db, "timeout", [{"name": "slow", "status": "timeout", "error": "deadline"}],
                            min_pass_rate=0, max_failed=999)
        empty = make_task(db, "empty", [])
        ids = {"pass": passing.id, "fail": failing.id, "error": error.id,
               "timeout": timeout.id, "empty": empty.id}
        skipped = make_task(db, "skipped", [{"name": "skip", "status": "skipped"}], allow_skipped=True)
        skipped_id = skipped.id
        passed_skipped = make_task(db, "passed_skipped", [
            {"name": "ok2", "status": "passed"}, {"name": "skip2", "status": "skipped"}],
            allow_skipped=True)
        passed_skipped_id = passed_skipped.id

    expected = {"pass": 0, "fail": 1, "error": 2, "timeout": 3, "empty": 4}
    for kind, task_id in ids.items():
        junit = Path(TMP) / f"{kind}.xml"
        p = run_cli("--task-id", str(task_id), "--junit", str(junit), "--json")
        check(f"CLI {kind} exit={expected[kind]}", p.returncode == expected[kind],
              f"rc={p.returncode} stdout={p.stdout[-1000:]} stderr={p.stderr[-1000:]}")
        payload = json.loads(p.stdout)
        check(f"CLI {kind} reason_code 非空", bool(payload["gate"].get("reason_code")))
        root = ET.parse(junit).getroot()
        check(f"JUnit {kind} 可解析且有门禁属性", root.tag == "testsuite" and
              json.loads(root.find("properties").find("property").attrib["value"])["exit_code"] == expected[kind])
        if kind == "fail":
            check("JUnit 断言失败写 failure", len(root.findall(".//failure")) == 1 and
                  len(root.findall(".//error")) == 0)
        if kind == "error":
            check("JUnit error 不写成通过", len(root.findall(".//error")) == 1)
        if kind == "timeout":
            error_node = root.find(".//testcase/error")
            check("JUnit timeout 写 error 而非 skipped", len(root.findall(".//error")) == 1 and
                  len(root.findall(".//skipped")) == 0 and error_node is not None and
                  error_node.attrib.get("type") == "timeout" and "deadline" in (error_node.text or ""),
                  ET.tostring(root, encoding="unicode"))

    skipped_junit = Path(TMP) / "skipped.xml"
    sp = run_cli("--task-id", str(skipped_id), "--junit", str(skipped_junit), "--json")
    # 全部跳过仍因 total=0 阻断（exit=4），但 JUnit 必须如实写 skipped，不能伪造成 error。
    check("全 skipped 即使允许跳过也因无有效执行阻断", sp.returncode == 4,
          f"rc={sp.returncode} out={sp.stdout[-500:]}")
    sroot = ET.parse(skipped_junit).getroot()
    check("JUnit skipped 节点与 timeout error 区分", len(sroot.findall(".//skipped")) == 1 and
          len(sroot.findall(".//error")) == 0)
    ps = run_cli("--task-id", str(passed_skipped_id), "--json")
    check("有真实 passed 且 allow_skipped 时普通 skipped 可放行", ps.returncode == 0,
          f"rc={ps.returncode} out={ps.stdout[-500:]}")

    comment_path = Path(TMP) / "comment.md"
    p = run_cli("--task-id", str(ids["error"]), "--pr-comment", str(comment_path))
    comment = comment_path.read_text()
    check("PR 评论展示 error 和阻断原因", "执行错误 1" in comment and "门禁原因" in comment and
          "down" in comment, comment[:1200])
    check("PR 评论与 CLI 同为不通过", p.returncode == 2 and "❌ 阻断/失败" in comment)

    p = run_cli("--task-id", "999999")
    check("不存在任务返回 CI 协议错误 5", p.returncode == 5)
    p = run_cli()
    check("缺少 ID 返回配置/协议非零", p.returncode in (4, 5))

    print(f"\nCI GATE VERIFY: {PASS} passed, 0 failed")


if __name__ == "__main__":
    main()
