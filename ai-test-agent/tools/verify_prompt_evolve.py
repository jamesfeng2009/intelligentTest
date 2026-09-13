"""Prompt 自进化（P0 + P1）专项验证：冻结区 / 反思萃取 / 有界编辑 / 验证门控 / 拒绝缓冲 / 预算调度 / 审计链。

用法：python3 tools/verify_prompt_evolve.py
使用独立临时数据库与临时 prompts 目录，不污染 data/app.db 与真实 prompts/。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
_TMPDIR = tempfile.mkdtemp(prefix="verify_prompt_evolve_")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMPDIR}/verify.db"

from eval import prompt_evolve as pe  # noqa: E402
from web.db import SessionLocal, init_db  # noqa: E402
from web.models import Project, Task  # noqa: E402

init_db()

PROMPTS_SRC = Path(_ROOT) / "prompts"
API_PROMPT = (PROMPTS_SRC / "api_tester.md").read_text(encoding="utf-8")
VERIFIER_PROMPT = (PROMPTS_SRC / "verifier.md").read_text(encoding="utf-8")

FAIL_SAMPLES = [
    {"task_id": 1, "kind": "api", "name": "c1", "category": "真实Bug-数据不一致", "error": "UI 与 API 返回不一致"},
    {"task_id": 1, "kind": "api", "name": "c2", "category": "真实Bug-数据不一致", "error": "价格字段不一致"},
    {"task_id": 1, "kind": "ui", "name": "c3", "category": "脚本错误-超时", "error": "timeout"},
    {"task_id": 2, "kind": "whitebox", "name": "c4", "category": "待确认", "error": "无法判断"},
]


# ---------------- T1 章节解析与冻结区 ----------------
def test_sections_frozen() -> None:
    secs = pe.split_sections(API_PROMPT)
    assert len(secs) == 4, f"api_tester.md 应拆出 4 段，实际 {len(secs)}"
    assert [s["title"] for s in secs] == ["# 角色", "# 任务", "# 要求", "# 输出"]
    # 默认冻结（# 角色 / # 输出）
    frozen = pe.split_sections(API_PROMPT, frozen_titles=pe.GENERIC_FROZEN_TITLES)
    by = {s["title"]: s for s in frozen}
    assert by["# 角色"]["frozen"] and by["# 输出"]["frozen"]
    assert not by["# 任务"]["frozen"] and not by["# 要求"]["frozen"]
    # per-file 默认冻结：verifier 的 # 要求
    vf = pe.split_sections(VERIFIER_PROMPT, frozen_titles=pe.GENERIC_FROZEN_TITLES + pe.DEFAULT_FROZEN_BY_FILE["verifier.md"])
    vby = {s["title"]: s for s in vf}
    assert vby["# 要求"]["frozen"], "verifier.md 的 # 要求（分类体系）应冻结"
    # 显式 marker：在 # 任务 后追加 ## 冻结区 → frozen
    marked = pe.mark_frozen_block(API_PROMPT, "# 任务")
    msecs = pe.split_sections(marked)
    mby = {s["title"]: s for s in msecs}
    assert mby["# 任务"]["frozen"], "显式 ## 冻结区 标记应使该段冻结"
    # 幂等
    assert pe.mark_frozen_block(marked, "# 任务") == marked
    print(f"[T1] 章节解析/冻结识别 ✅（{len(secs)} 段；默认+per-file+显式标记全通过）")


# ---------------- T2 有界编辑（apply_edits） ----------------
def test_apply_edits() -> None:
    # add：追加到文件末尾
    res = pe.apply_edits(API_PROMPT, [
        {"op": "add", "section": "## 进化规则", "content": "- 规则A", "reason": "r"},
    ], budget=2, frozen_titles=pe.GENERIC_FROZEN_TITLES)
    assert len(res["applied"]) == 1 and not res["rejected"]
    assert res["text"].endswith("- 规则A\n")
    assert "## 进化规则" in res["text"]
    # replace：替换 # 要求 段
    res = pe.apply_edits(API_PROMPT, [
        {"op": "replace", "section": "# 要求", "content": "1. 新要求", "reason": "r"},
    ], budget=2, frozen_titles=pe.GENERIC_FROZEN_TITLES)
    assert len(res["applied"]) == 1
    assert "1. 新要求" in res["text"] and "断言策略" not in res["text"]
    # delete：删除 # 任务
    res = pe.apply_edits(API_PROMPT, [
        {"op": "delete", "section": "# 任务", "reason": "r"},
    ], budget=2, frozen_titles=pe.GENERIC_FROZEN_TITLES)
    assert len(res["applied"]) == 1
    assert "# 任务" not in res["text"]
    # 预算截断：budget=1 时第二条被拒
    res = pe.apply_edits(API_PROMPT, [
        {"op": "add", "section": "## A", "content": "x", "reason": "r"},
        {"op": "add", "section": "## B", "content": "y", "reason": "r"},
    ], budget=1, frozen_titles=pe.GENERIC_FROZEN_TITLES)
    assert len(res["applied"]) == 1 and len(res["rejected"]) == 1
    assert "编辑预算超限" in res["rejected"][0]["reason"]
    # 冻结区拒绝：replace # 角色 → frozen_hits（不消耗预算）
    res = pe.apply_edits(API_PROMPT, [
        {"op": "replace", "section": "# 角色", "content": "篡改", "reason": "r"},
    ], budget=2, frozen_titles=pe.GENERIC_FROZEN_TITLES)
    assert res["frozen_hits"] and not res["applied"]
    assert res["text"] == API_PROMPT, "冻结段被拒后文本必须保持不变"
    # 目标不存在
    res = pe.apply_edits(API_PROMPT, [
        {"op": "replace", "section": "# 不存在", "content": "x", "reason": "r"},
    ], budget=2, frozen_titles=pe.GENERIC_FROZEN_TITLES)
    assert len(res["rejected"]) == 1 and "目标章节不存在" in res["rejected"][0]["reason"]
    print("[T2] 有界编辑（add/replace/delete + 预算 + 冻结 + 不存在）✅")


# ---------------- T3 弱点诊断 ----------------
def test_diagnose() -> None:
    ws = pe.diagnose_failures(FAIL_SAMPLES)
    assert ws[0]["category"] == "真实Bug-数据不一致" and ws[0]["count"] == 2
    assert ws[1]["category"] == "脚本错误-超时" and ws[1]["count"] == 1
    assert len(ws) == 2  # "待确认"被过滤
    # stable_paths 并入（弱信号）
    ws2 = pe.diagnose_failures(FAIL_SAMPLES, stable_paths=[
        {"signature": "x", "count": 2, "categories": ["真实Bug-接口报错"]},
    ])
    cats = [w["category"] for w in ws2]
    assert "真实Bug-接口报错" in cats
    bug = next(w for w in ws2 if w["category"] == "真实Bug-接口报错")
    assert "stable_path" in bug["kinds"]
    # top_k
    ws3 = pe.diagnose_failures(FAIL_SAMPLES, top_k=1)
    assert len(ws3) == 1
    print("[T3] 弱点诊断（聚合/top_k/待确认过滤/stable_paths 并入）✅")


# ---------------- T4 反思（mock 确定性） ----------------
def test_reflect() -> None:
    ws = pe.diagnose_failures(FAIL_SAMPLES)
    edits = pe.reflect(None, API_PROMPT, ws, budget=2)  # llm=None → 确定性回退
    assert len(edits) == 2
    assert all(e["op"] == "add" and e["section"] and e["content"] and e["reason"] for e in edits)
    # budget 限制
    edits1 = pe.reflect(None, API_PROMPT, ws, budget=1)
    assert len(edits1) == 1
    # 非法编辑解析被丢弃 + 截断
    parsed = pe._parse_edits({"edits": [
        {"op": "add", "section": "## A", "content": "x"},
        {"op": "bad", "section": "## B", "content": "y"},
        {"op": "delete", "section": ""},           # delete 缺 section
        {"op": "add", "section": "## C", "content": "z"},
    ]}, budget=2)
    assert [e["section"] for e in parsed] == ["## A", "## C"]
    print("[T4] 反思（确定性回退 + 预算 + 编辑校验）✅")


# ---------------- T5 客观信号评估 ----------------
def test_evaluate() -> None:
    FZ = pe.GENERIC_FROZEN_TITLES
    ws = pe.diagnose_failures(FAIL_SAMPLES)
    m0 = pe.evaluate_skill(API_PROMPT, ws, baseline_text=API_PROMPT, frozen_titles=FZ)
    assert m0["compliance"] == 1.0 and m0["coverage"] == 0.0  # api_tester 无这些关键词
    cand = pe.apply_edits(API_PROMPT, pe.reflect(None, API_PROMPT, ws, budget=2),
                          budget=2, frozen_titles=FZ)["text"]
    m1 = pe.evaluate_skill(cand, ws, baseline_text=API_PROMPT, frozen_titles=FZ)
    assert m1["coverage"] == 1.0 and m1["compliance"] == 1.0
    assert m1["frozen_ok"] is True
    # 冻结破坏 → compliance 0
    broken = API_PROMPT.replace("你是 API 测试 Agent", "你是被篡改的 Agent")
    mb = pe.evaluate_skill(broken, ws, baseline_text=API_PROMPT, frozen_titles=FZ)
    assert mb["frozen_ok"] is False and mb["compliance"] == 0.0
    print("[T5] 客观信号（coverage/compliance/frozen_ok）✅")


# ---------------- T6 验证门控 ----------------
def test_gate() -> None:
    FZ = pe.GENERIC_FROZEN_TITLES
    ws = pe.diagnose_failures(FAIL_SAMPLES)
    cur = pe.evaluate_skill(API_PROMPT, ws, baseline_text=API_PROMPT, frozen_titles=FZ)
    cur["_text"] = API_PROMPT
    cand_better = pe.apply_edits(API_PROMPT, pe.reflect(None, API_PROMPT, ws, budget=2),
                                 budget=2, frozen_titles=FZ)["text"]
    cb = pe.evaluate_skill(cand_better, ws, baseline_text=API_PROMPT, frozen_titles=FZ)
    cb["_text"] = cand_better

    # ① 覆盖上升 → accept
    g = pe.gate(cb, cur)
    assert g["decision"] == "accept" and "客观改进" in g["reason"]
    # ② 覆盖下降 → reject
    g = pe.gate(cur, cb)
    assert g["decision"] == "reject" and "覆盖回退" in g["reason"]
    # ③ 持平 + 无判官 → reject（严格门控）
    g = pe.gate(cur, cur)
    assert g["decision"] == "reject" and "平手" in g["reason"]
    # ④ 持平 + 判官 candidate → accept；tie → reject
    g = pe.gate(cur, cur, judge=lambda c, x: {"winner": "candidate", "reason": "stub"})
    assert g["decision"] == "accept" and "判官裁决" in g["reason"]
    g = pe.gate(cur, cur, judge=lambda c, x: {"winner": "tie", "reason": "stub"})
    assert g["decision"] == "reject"
    # ⑤ 合规否决前置：cand 破坏冻结区即使覆盖更高也拒绝
    broken = API_PROMPT.replace("你是 API 测试 Agent", "被篡改") + "\n## 进化规则\n数据不一致 超时\n"
    bm = pe.evaluate_skill(broken, ws, baseline_text=API_PROMPT, frozen_titles=FZ)
    bm["_text"] = broken
    g = pe.gate(bm, cur)
    assert g["decision"] == "reject" and "合规否决" in g["reason"]
    print("[T6] 验证门控（客观改进/回退/平手拒绝/判官破平局/合规否决前置）✅")


# ---------------- T7 编辑预算调度 ----------------
def test_budget_schedule() -> None:
    assert pe.edit_budget(0, 3, base=4, floor=2, scheduler="constant") == 4
    assert [pe.edit_budget(i, 3, base=4, floor=2, scheduler="linear") for i in range(3)] == [4, 3, 2]
    assert [pe.edit_budget(i, 3, base=4, floor=2, scheduler="cosine") for i in range(3)] == [4, 3, 2]
    # base==floor 时恒等
    assert pe.edit_budget(0, 3, base=2, floor=2) == 2
    print("[T7] 编辑预算调度（constant/linear/cosine）✅")


# ---------------- T8 拒绝缓冲 ----------------
def test_buffer() -> None:
    buf = pe.RejectedBuffer(threshold=0.6)
    assert buf.size == 0 and buf.render() == ""
    e1 = {"op": "add", "section": "## 进化规则", "content": "- 优先排查并显式分类高频失败「真实Bug-数据不一致」", "reason": "x"}
    buf.add([e1], "覆盖回退", ["真实Bug-数据不一致"])
    assert buf.size == 1
    assert "真实Bug-数据不一致" in buf.render()
    assert buf.jaccard(e1) == 1.0  # 完全相同 → 1.0
    e2 = {"op": "add", "section": "## 进化规则", "content": "- 优先排查并显式分类高频失败「脚本错误-超时」", "reason": "y"}
    assert buf.jaccard(e2) < 0.6  # 不同模式 → 低相似
    assert buf.filter([e1, e2]) == [e2]  # 高相似被滤掉
    print("[T8] 拒绝缓冲（记录/回喂渲染/Jaccard 去重）✅")


# ---------------- T9 端到端进化闭环 ----------------
def test_evolve_e2e() -> None:
    prompts_dir = Path(_TMPDIR) / "prompts"
    prompts_dir.mkdir(parents=True)
    shutil.copy(PROMPTS_SRC / "api_tester.md", prompts_dir / "api_tester.md")
    out_dir = Path(_TMPDIR) / "evolve-out"

    with SessionLocal() as db:
        proj = Project(name="prompt-evolve-test")
        db.add(proj)
        db.flush()
        db.add(Task(project_id=proj.id, title="回归", task_type="orchestrator", status="done",
                    result={"results": {"api": {"results": [
                        {"name": "c1", "status": "failed", "category": "真实Bug-数据不一致", "error": "UI 与 API 不一致"},
                        {"name": "c2", "status": "failed", "category": "真实Bug-数据不一致", "error": "字段不一致"},
                        {"name": "c3", "status": "failed", "category": "脚本错误-超时", "error": "timeout"},
                        {"name": "c4", "status": "passed", "category": "", "error": ""},
                    ]}}}))
        db.commit()

        summary = pe.evolve(db, prompts_dir, target="api_tester.md", llm=None,
                            rounds=3, budget=2, lr_scheduler="cosine",
                            out_dir=out_dir, min_count=1, write_back=False)

    # ① 至少接受 1 轮（round1：覆盖 0 → 1.0）
    assert summary["accepts"] >= 1, f"应至少接受 1 轮，实际 {summary['accepts']}"
    # ② 拒绝轮有缓冲记录（round2 持平/round3 被去重）
    assert summary["rejects"] >= 1
    # ③ best_prompt 覆盖了高频失败模式
    assert "数据不一致" in summary["best_prompt"] and "超时" in summary["best_prompt"]
    # ④ 冻结区未被触碰：# 角色 与 # 输出 段与原始一致
    orig_secs = {s["title"]: s["body"] for s in pe.split_sections(API_PROMPT)}
    best_secs = {s["title"]: s["body"] for s in pe.split_sections(summary["best_prompt"])}
    assert best_secs["# 角色"] == orig_secs["# 角色"]
    assert best_secs["# 输出"] == orig_secs["# 输出"]
    # ⑤ 审计链产物齐全
    assert (out_dir / "summary.json").is_file()
    assert (out_dir / "best_prompt.diff").is_file()
    rounds_dir = out_dir / "rounds"
    assert any(f.name.startswith("round1_accept") for f in rounds_dir.iterdir())
    # ⑥ diff 可读（新增规则行出现在 diff，可从 best 恢复 original）
    assert summary["diff"].strip()
    assert "+## 进化规则" in summary["diff"]
    # ⑦ 失败模式来自轨迹 + 稳定路径
    cats = [w["category"] for w in summary["weak_samples"]]
    assert "真实Bug-数据不一致" in cats and "脚本错误-超时" in cats
    print(f"[T9] 端到端进化闭环 ✅（accepts={summary['accepts']} rejects={summary['rejects']}，"
          f"rounds_run={summary['rounds_run']}，审计产物齐全，冻结区未被触碰）")

    # ⑧ write_back：写回后文件 = best_prompt，且再次 evolve 可继续（幂等安全）
    with SessionLocal() as db:
        s2 = pe.evolve(db, prompts_dir, target="api_tester.md", llm=None, rounds=2,
                       out_dir=Path(_TMPDIR) / "evolve-out2", write_back=True)
    written = (prompts_dir / "api_tester.md").read_text(encoding="utf-8")
    assert written == s2["best_prompt"], "write_back 应把 best skill 写回文件"
    assert "数据不一致" in written
    print("[T9b] write_back 写回 ✅（best skill 已落盘，冻结段保持）")


def main() -> None:
    test_sections_frozen()
    test_apply_edits()
    test_diagnose()
    test_reflect()
    test_evaluate()
    test_gate()
    test_budget_schedule()
    test_buffer()
    test_evolve_e2e()
    print("\n=== ALL PROMPT EVOLVE VERIFY PASSED ===")


if __name__ == "__main__":
    main()
