"""testcase-reviewer 评审技能（四期 A2）。

五维打分（满分 100，60 及格）：
    逻辑 25 / 预期 20 / 前置 15 / PRD 覆盖 25 / 边界异常 15
评审必须先检索真实 PRD（knowledge.retriever）逐条对齐，输出：
    每条扣分项 + 对应 PRD 规则 + 未覆盖点；结论可回写记忆。
"""
from __future__ import annotations

from typing import Any

DIMENSIONS = [
    ("logic", "逻辑", 25),
    ("expected", "预期", 20),
    ("precondition", "前置", 15),
    ("prd_coverage", "PRD覆盖", 25),
    ("boundary", "边界异常", 15),
]
PASS_LINE = 60


def _case_text(c: dict) -> str:
    return " ".join(str(c.get(k, "")) for k in ("title", "description", "steps", "expected"))


def review_cases(cases: list[dict], prd_hits: list[dict]) -> dict[str, Any]:
    """对用例集合做五维打分。

    cases:    [{id/title/steps/expected/preconditions/category...}]
    prd_hits: search_knowledge 召回的 PRD 分片 [{content, source, score}]
    """
    findings: list[dict] = []
    totals = {d[0]: 0.0 for d in DIMENSIONS}
    n = max(1, len(cases))

    prd_text = "\n".join((h.get("parent_content") or h.get("content") or "") for h in prd_hits)
    prd_rules: list[str] = []
    for h in prd_hits:
        content = (h.get("parent_content") or h.get("content") or "").strip().splitlines()
        for ln in content:
            ln = ln.strip()
            if len(ln) >= 8 and ("应" in ln or "必须" in ln or "不得" in ln or "返回" in ln):
                prd_rules.append(f"{ln}（{h.get('source','')}）")
    prd_rules = prd_rules[:12]

    for c in cases:
        cid = str(c.get("id") or c.get("name") or "?")
        text = _case_text(c).lower()
        dim_score = {d[0]: float(d[2]) for d in DIMENSIONS}

        # 逻辑 25
        steps = c.get("steps") or []
        if isinstance(steps, str):
            steps = [s for s in steps.splitlines() if s.strip()]
        if len(steps) < 2:
            dim_score["logic"] -= 8
            findings.append({"case_id": cid, "dim": "逻辑", "deduct": 8,
                             "issue": "操作步骤少于 2 步，执行路径不闭环"})

        # 预期 20
        expected = str(c.get("expected", "")).strip()
        if not expected:
            dim_score["expected"] -= 20
            findings.append({"case_id": cid, "dim": "预期", "deduct": 20,
                             "issue": "缺少明确预期结果（状态码/字段/业务状态）"})
        elif not any(k in expected for k in ("200", "201", "401", "403", "404", "422", "成功", "失败", "返回")):
            dim_score["expected"] -= 8
            findings.append({"case_id": cid, "dim": "预期", "deduct": 8,
                             "issue": "预期结果未量化（缺状态码/字段断言）"})

        # 前置 15
        if not str(c.get("preconditions") or c.get("precondition", "")).strip():
            dim_score["precondition"] -= 10
            findings.append({"case_id": cid, "dim": "前置", "deduct": 10,
                             "issue": "未声明前置条件（登录态/数据准备）"})

        # 边界异常 15
        cat = str(c.get("category", "")).lower()
        if not any(k in cat for k in ("boundary", "negative", "边界", "异常")) and "null" not in text:
            dim_score["boundary"] -= 8
            findings.append({"case_id": cid, "dim": "边界异常", "deduct": 8,
                             "issue": "未覆盖边界/异常输入（空值、超长、非法参数）"})

        # PRD 覆盖 25：逐条对齐召回规则
        covered = [r for r in prd_rules if any(k in _case_text(c) for k in r.split("，")[0][:12].split())]
        if prd_rules:
            hit = sum(1 for r in prd_rules if any(k in text for k in [r[:6], r[4:10]]))
            if hit == 0:
                dim_score["prd_coverage"] -= 15
                findings.append({"case_id": cid, "dim": "PRD覆盖", "deduct": 15,
                                 "issue": "未对齐任何召回 PRD 规则",
                                 "prd_rules": prd_rules[:3]})
            elif hit < max(1, len(prd_rules) // 2):
                dim_score["prd_coverage"] -= 7
                findings.append({"case_id": cid, "dim": "PRD覆盖", "deduct": 7,
                                 "issue": "仅部分对齐 PRD 规则",
                                 "prd_rules": prd_rules[:3]})

        for d, _, _ in DIMENSIONS:
            dim_score[d] = max(0.0, dim_score[d])
            totals[d] += dim_score[d]

    avg = {d: round(totals[d] / n, 1) for d, _, _ in DIMENSIONS}
    total = round(sum(avg.values()), 1)
    passed = total >= PASS_LINE

    # 未覆盖的 PRD 规则（没有任何用例命中）
    uncovered = []
    for r in prd_rules:
        head = r[:10]
        if not any(head in _case_text(c) for c in cases):
            uncovered.append(r)

    return {
        "total": total, "passed": passed, "pass_line": PASS_LINE,
        "dimensions": avg,
        "findings": findings,
        "prd_rules_aligned": prd_rules,
        "uncovered_prd": uncovered[:8],
        "summary": f"评审 {len(cases)} 条用例：总分 {total}/100（及格线 {PASS_LINE}），"
                   f"{'通过' if passed else '未通过'}；{len(findings)} 条扣分项，{len(uncovered)} 条 PRD 未覆盖。",
    }
