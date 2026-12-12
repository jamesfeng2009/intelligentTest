"""P0-01/P0-03 状态与门禁回归；直接断言真实汇总函数，不使用 mock 成功路径。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from web.execution import evaluate_gate, sanitize_error, summarize  # noqa: E402
from web.runner import _normalize_orchestrator_out, _normalize_tester_out  # noqa: E402
from core.models import TestTask  # noqa: E402

PASS = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS
    if not condition:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def main() -> int:
    print("== 状态计数 ==")
    rows = [
        {"name": "p", "status": "passed"},
        {"name": "f", "status": "failed", "error": "assert"},
        {"name": "e", "status": "error", "error": "connect"},
        {"name": "t", "status": "timeout", "error": "slow"},
        {"name": "s", "status": "skipped"},
        {"name": "b", "status": "blocked"},
    ]
    s = summarize(rows)
    check("六种状态计数", all(s[k] == 1 for k in ("passed", "failed", "error", "timeout", "skipped", "blocked")), str(s))
    check("total 不含 skipped/blocked", s["total"] == 4 and s["passed_rate"] == 25.0, str(s))
    check("error 优先决定 execution_status", s["execution_status"] == "timeout", s["execution_status"])
    check("任务 failed", s["status"] == "failed")

    for status in ("error", "timeout", "blocked"):
        n = _normalize_tester_out({"results": [{"name": "x", "status": status, "error": "boom"}]}, TestTask(requirement="x"))
        check(f"{status} 不假绿", n["status"] == "failed" and n[status] == 1 and not n["gate"]["passed"], str(n["gate"]))

    n = _normalize_tester_out({"results": []}, TestTask(requirement="x"))
    check("空结果阻断", n["status"] == "failed" and n["execution_status"] == "blocked" and n["gate"]["exit_code"] == 4)
    n = _normalize_tester_out({"summary": "ok", "results": [{"name": "x", "status": "passed"}]}, TestTask(requirement="x"))
    check("真实通过仍为 done", n["status"] == "done" and n["gate"]["exit_code"] == 0, str(n["gate"]))
    n = _normalize_tester_out({"results": [{"name": "x", "status": "skipped"}]}, TestTask(requirement="x"))
    check("全跳过阻断", n["status"] == "failed" and not n["gate"]["passed"])

    print("== Orchestrator 异常 ==")
    out = {"status": "DONE", "results": {
        "api": {"results": [{"name": "ok", "status": "passed"}]},
        "ui": {"summary": "崩溃", "results": [], "error": "ui exploded"},
    }}
    n = _normalize_orchestrator_out(out, TestTask(requirement="x"))
    check("子 Agent 异常合成 error", n["error"] == 1 and n["status"] == "failed", str(n))
    check("异常保留 Agent 名称", any(r.get("agent") == "ui" for r in _flatten(n["results"])), str(n["results"]))

    print("== 门禁不可豁免 ==")
    base = summarize([{"name": "p", "status": "passed"}, {"name": "e", "status": "error", "error": "x"}])
    g = evaluate_gate(base, min_pass_rate=0, max_failed=999)
    check("error 不被失败预算放行", not g["passed"] and g["exit_code"] == 2 and g["reason_code"] == "execution_error", str(g))
    base = summarize([{"name": "p", "status": "passed"}, {"name": "t", "status": "timeout", "error": "x"}])
    g = evaluate_gate(base, min_pass_rate=0, max_failed=999)
    check("timeout 不被阈值放行", not g["passed"] and g["exit_code"] == 3)
    base = summarize([{"name": "p", "status": "passed"}, {"name": "f", "status": "failed", "error": "x"}])
    g = evaluate_gate(base, min_pass_rate=0, max_failed=1)
    check("允许断言失败预算", g["passed"], str(g))
    g = evaluate_gate(base, min_pass_rate=100, max_failed=1)
    check("通过率阈值仍生效", not g["passed"] and g["exit_code"] == 1)
    g = evaluate_gate(summarize([]), min_pass_rate=100, max_failed=999, allow_skipped=True)
    check("空套件即使允许 skipped 也阻断", not g["passed"] and g["exit_code"] == 4)
    base = summarize([{"name": "critical-case", "status": "failed", "error": "x"}, {"name": "p", "status": "passed"}])
    g = evaluate_gate(base, min_pass_rate=0, max_failed=99, critical_names=["critical-case"])
    check("关键用例不可被预算放行", not g["passed"] and g["critical_failed"] == ["critical-case"])

    print("== 脱敏 ==")
    text = sanitize_error("Authorization: Bearer abcdefghijklmnop token=secret123 password='p@ss'", 500)
    check("凭证脱敏", "abcdefghijklmnop" not in text and "secret123" not in text and "p@ss" not in text, text)

    print(f"\nEXECUTION CONTRACT VERIFY: {PASS} passed, 0 failed")
    return 0


def _flatten(results):
    for v in results.values():
        if isinstance(v, dict):
            yield from v.get("results") or []


if __name__ == "__main__":
    raise SystemExit(main())
