"""用例自愈闭环 Agent（四期 4c-C2）—— 复用 Verifier 六分类，分流两条路径。

闭环：
1. 调 Verifier.classify 对失败用例做六分类（脚本错误 / 真实Bug / 环境问题 / 待确认）；
2. 判为「脚本错误-* / 用例幻觉」：把真实响应体 / 页面实际文案喂 LLM，产出
   「预期结果修订建议」draft（before/after/reason），走「失败分类」审批门；
   —— draft 只产出建议，绝不直接覆盖用例；人工 approve 后才由 web 层写回。
3. 判为「真实Bug-*」：产出缺陷条目，由 web 层调 knowledge.writeback 写回缺陷库；
4. 环境问题 / 待确认：不自愈、不写库，仅记录待人工处理。

设计约束：
- 纯函数 / 纯 Agent：本模块不碰 DB、不持有连接，只产出结构化建议；DB 收敛在 web 层；
- LLM 输出只作文本（before/after/reason），绝不 eval / 执行；
- LLM 不可用（无 key / mock / 报错）时走规则降级，保证离线可跑、可测。
"""
from __future__ import annotations

import json
from typing import Any

from core.llm import BaseLLM
from core.logging_setup import get_logger, set_agent_context
from agents.verifier import Verifier

logger = get_logger("selfheal")

# 自愈（预期/脚本漂移）前缀：这些类别的失败本质是「用例预期跟不上真实行为」
SELF_HEAL_PREFIXES = ("脚本错误",)
# 用例幻觉：LLM 生成了不存在的元素/字段/文案，同样按预期漂移处理
ILLUSION_MARKERS = ("幻觉", "不存在", "臆造")
# 真 Bug 前缀：这些是被测系统的问题，写缺陷库，不改用例
REAL_BUG_PREFIXES = ("真实Bug",)


def is_self_healable(category: str) -> bool:
    """该失败是否走「预期修订」自愈路径。"""
    c = category or ""
    if c.startswith(SELF_HEAL_PREFIXES):
        return True
    return any(m in c for m in ILLUSION_MARKERS)


def is_real_bug(category: str) -> bool:
    """该失败是否走「写缺陷库」路径。"""
    return (category or "").startswith(REAL_BUG_PREFIXES)


def _extract_actual(result: dict) -> str:
    """从失败结果里捞「真实发生了什么」（响应体 / 页面实际文案）。"""
    for key in ("actual", "response", "body", "response_body", "page_text",
                "actual_text", "message", "error"):
        v = result.get(key)
        if v:
            if isinstance(v, (dict, list)):
                try:
                    return json.dumps(v, ensure_ascii=False)[:1500]
                except Exception:  # noqa: BLE001
                    return str(v)[:1500]
            return str(v)[:1500]
    return ""


def _extract_expected(result: dict) -> str:
    for key in ("expected", "expect", "expected_text", "expect_status"):
        v = result.get(key)
        if v:
            return str(v)[:800]
    return ""


class SelfHealer:
    """用例自愈编排器（纯函数，不写 DB）。"""

    def __init__(self, llm: BaseLLM, verifier: Verifier | None = None) -> None:
        self.llm = llm
        self.verifier = verifier or Verifier(llm)

    # ------------------------------------------------------------------
    def run(self, kind: str, failed_results: list[dict],
            cases: dict | None = None, approvals: Any = None) -> dict:
        """对一批失败用例跑自愈分流。

        参数：
            kind:            api / ui / whitebox
            failed_results: [{name, error, expected?, actual?, response?, ...}]
            cases:           可选 {name: {case_id, case_type, expected}} 当前用例现状，
                             用于填充 before（修订前快照）。
            approvals:       可选 ApprovalManager；对每条自愈建议走一次「失败分类」门。
                             - auto_approve → 建议标 gate=approved
                             - 回调拒绝    → 该建议转入 skipped（不产出 draft）
                             - 默认(无回调) → gate=pending（web 层落 draft 待人工）

        返回：
            {"revisions": [...], "defects": [...], "skipped": [...]}
            revisions 元素: {name, kind, category, case_id, case_type,
                             before, after, reason, gate}
            defects  元素: {name, category, classification, detail}
        """
        set_agent_context("selfheal")
        classifications = self.verifier.classify(kind, failed_results)
        cases = cases or {}

        revisions: list[dict] = []
        defects: list[dict] = []
        skipped: list[dict] = []

        for res, cls in zip(failed_results, classifications):
            name = res.get("name", "")
            category = cls.get("category", "待确认")
            cur = cases.get(name) or cases.get(cls.get("name", "")) or {}
            case_id = int(cur.get("case_id") or res.get("case_id") or 0)
            case_type = str(cur.get("case_type") or kind)

            if is_real_bug(category):
                defects.append(self._build_defect(kind, res, cls, case_id))
                continue

            if is_self_healable(category):
                proposal = self._propose_revision(kind, res, cls, case_id, case_type, cur)
                gate = self._gate(approvals, category, proposal)
                if gate == "rejected":
                    skipped.append({"name": name, "category": category,
                                    "reason": "审批门拒绝，不产出修订建议"})
                else:
                    proposal["gate"] = gate
                    revisions.append(proposal)
                continue

            # 环境问题 / 待确认：不自愈、不写库
            skipped.append({"name": name, "category": category,
                            "reason": f"{category}：不适用自愈，待人工/环境处理"})

        return {"revisions": revisions, "defects": defects, "skipped": skipped}

    # ------------------------------------------------------------------
    def _gate(self, approvals: Any, category: str, proposal: dict) -> str:
        """走一次「失败分类」审批门，返回 approved / pending / rejected。"""
        if approvals is None:
            return "pending"
        try:
            req = approvals.request("失败分类", {
                "category": category,
                "name": proposal.get("name", ""),
                "before": proposal.get("before"), "after": proposal.get("after"),
                "reason": proposal.get("reason", ""),
            })
            dec = getattr(req, "decision", None)
            if dec is None:
                return "pending"
            return "approved" if dec.value == "approved" else "rejected"
        except Exception:  # noqa: BLE001
            return "pending"

    # ------------------------------------------------------------------
    def _propose_revision(self, kind: str, result: dict, cls: dict,
                          case_id: int, case_type: str, cur: dict) -> dict:
        """把真实响应/实际文案喂 LLM，产出预期修订 draft（不覆盖）。"""
        name = result.get("name", "")
        before_expected = str(cur.get("expected") or _extract_expected(result) or "")
        actual = _extract_actual(result)

        after_expected, reason = self._llm_revise(kind, name, cls, before_expected, actual)

        return {
            "name": name,
            "kind": kind,
            "category": cls.get("category", ""),
            "case_id": case_id,
            "case_type": case_type,
            "before": {"expected": before_expected},
            "after": {"expected": after_expected},
            "reason": reason,
        }

    def _llm_revise(self, kind: str, name: str, cls: dict,
                    before_expected: str, actual: str) -> tuple[str, str]:
        """LLM 据「实际发生」反推「合理的新预期」。失败则规则降级。"""
        system = (
            "你是资深测试架构师。下面是一条被判定为「脚本错误/用例幻觉」的失败——"
            "即测试脚本/预期写错了，而非产品 Bug。请根据【实际发生的真实响应/页面文案】，"
            "给出一条【可执行的新预期结果】，用于修订这条用例的预期。"
            "只输出 JSON：{\"after_expected\": \"新预期结果(一句话)\", \"reason\": \"修订理由\"}。"
            "不要执行任何代码，只做文本修订。"
        )
        user = (f"测试类型: {kind}\n失败用例: {name}\n分类: {cls.get('category','')}\n"
                f"旧预期(错误/过时): {before_expected or '(无)'}\n"
                f"真实实际结果: {actual or '(未提供)'}")
        try:
            raw = self.llm.chat_json(system, user)
            after = str(raw.get("after_expected") or "").strip()
            reason = str(raw.get("reason") or "").strip()
            if not after:
                raise ValueError("LLM 未返回 after_expected")
            return after[:800], (reason or cls.get("reason", ""))[:800]
        except Exception as e:  # noqa: BLE001  无 key / mock / 报错 → 规则降级
            after = (f"按实际结果修订预期：{actual[:300]}" if actual else
                     "需人工补充新预期（自动降级，未提供实际结果）")
            reason = (f"自动降级修订（未成功调用 LLM：{type(e).__name__}）；"
                      f"分类={cls.get('category','')}")
            return after[:800], reason[:800]

    # ------------------------------------------------------------------
    def _build_defect(self, kind: str, result: dict, cls: dict, case_id: int) -> dict:
        """真 Bug → 缺陷条目（web 层再调 writeback 落库）。"""
        return {
            "name": result.get("name", ""),
            "kind": kind,
            "category": cls.get("category", "真实Bug"),
            "classification": cls.get("category", "真实Bug"),
            "case_id": case_id,
            "detail": {
                "case_name": result.get("name", ""),
                "expected": _extract_expected(result),
                "actual": _extract_actual(result),
                "root_cause": cls.get("reason", ""),
                "fix_suggestion": cls.get("action", ""),
                "failure_ref": f"{kind}#{case_id}" if case_id else result.get("name", ""),
            },
        }
