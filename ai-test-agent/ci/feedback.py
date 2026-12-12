"""结果回流（T51）：测试结果写回 PR 评论 / 消息通知。

- 生成 PR 评论 Markdown：关键结论 + 报告链接 + 失败明细
- 提供 message 通知模板（可对接 IM/邮件）
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from web.models import Report, Task


def build_ci_run_comment(db: Session, run, report_url: str = "") -> str:
    """CI 批次评论：复用统一 gate/counts，并列出失败目标与用例。"""
    gate = run.gate or {}
    counts = gate.get("counts") or {}
    decision = "✅ 通过" if gate.get("passed") else "❌ 阻断/失败"
    lines = [f"## 🤖 AI 测试智能体 · CI Run #{run.id}", "",
             f"- **状态**：{run.status} / {decision}",
             f"- **退出码**：{gate.get('exit_code')}（{gate.get('reason_code') or run.status}）",
             f"- **用例计数**：total={counts.get('total', 0)} passed={counts.get('passed', 0)} "
             f"failed={counts.get('failed', 0)} error={counts.get('error', 0)} "
             f"timeout={counts.get('timeout', 0)} skipped={counts.get('skipped', 0)} "
             f"blocked={counts.get('blocked', 0)}"]
    if run.target_commit:
        lines.append(f"- **Commit**：`{run.target_commit[:40]}`")
    for reason in (gate.get("reasons") or [])[:5]:
        lines.append(f"- 阻断原因：{reason}")
    failed = []
    from web.models import CiRunItem
    for item in db.query(CiRunItem).filter_by(ci_run_id=run.id).order_by(CiRunItem.id).all():
        for case in (item.result or {}).get("cases") or []:
            if case.get("status") in ("failed", "error", "timeout", "blocked", "skipped"):
                failed.append(f"- [{case.get('status')}] {case.get('name') or case.get('case_id')}"
                              f"：{str(case.get('error') or '')[:180]}")
    if failed:
        lines.extend(["", "### 失败/未执行用例", *failed[:20]])
    lines.append("")
    if report_url:
        lines.append(f"完整报告（需 CI 授权）：{report_url}")
    else:
        lines.append(f"报告路径（需 CI 授权）：/api/ci/runs/{run.id}/report")
    lines.append("本评论不包含访问令牌。")
    return "\n".join(lines)


def build_pr_comment(db: Session, task_id: int) -> str:
    """根据任务结果生成 PR 评论（关键结论 + 报告链接 + 失败明细）。"""
    task = db.get(Task, task_id)
    if task is None:
        return "（任务不存在）"
    result = task.result or {}
    passed = result.get("passed", 0)
    failed = result.get("failed", 0)
    errors = result.get("error", 0)
    timeouts = result.get("timeout", 0)
    skipped = result.get("skipped", 0)
    blocked = result.get("blocked", 0)
    total = result.get("total", 0)
    rate = result.get("passed_rate", 0.0)
    gate = result.get("gate") or {}
    gate_passed = gate.get("passed") if isinstance(gate, dict) else None
    if gate_passed is None:
        from web.execution import evaluate_gate
        gate = evaluate_gate(result)
        gate_passed = gate["passed"]
    decision_text = "✅ 通过" if gate_passed else "❌ 阻断/失败"
    reasons = gate.get("reasons") or []

    lines = [
        f"## 🤖 AI 测试智能体 · 回归结果（{task.task_type}）",
        "",
        f"- **任务**：{task.title}",
        f"- **通过率**：{passed}/{total}（{rate}%）",
        f"- **结果计数**：断言失败 {failed} / 执行错误 {errors} / 超时 {timeouts} / 跳过 {skipped} / 阻断 {blocked}",
        f"- **状态**：{decision_text}",
    ]
    if reasons:
        lines.append(f"- **门禁原因**：{'；'.join(reasons[:5])}")
    lines.append("")
    if not gate_passed:
        lines.append("### 失败/异常明细")
        from web.execution import flatten_rows
        for r in flatten_rows(result.get("results")):
            if r.get("status") not in ("failed", "error", "timeout", "blocked"):
                continue
            icon = {"failed": "❌", "error": "🔥", "timeout": "⏱️", "blocked": "⛔"}.get(r.get("status"), "❌")
            lines.append(f"- {icon} [{r.get('status')}] {r.get('name')}：{r.get('error', '')[:160]}（分类：{r.get('category', r.get('status'))}）")
        lines.append("")
    lines.append(f"> 报告产物：`{result.get('artifacts_dir', '')}`")
    lines.append("> 由 AI 测试智能体自动生成，失败分类建议人工复核。")
    return "\n".join(lines)


def feedback_message(db: Session, task_id: int) -> dict:
    """生成通知消息（可对接 IM/邮件/PR API）。"""
    comment = build_pr_comment(db, task_id)
    task = db.get(Task, task_id)
    result = task.result or {} if task else {}
    return {
        "task_id": task_id,
        "type": "pr_comment" if (task and (task.meta or {}).get("trigger")) else "task_finished",
        "content": comment,
        "passed": result.get("passed", 0),
        "failed": result.get("failed", 0),
    }
