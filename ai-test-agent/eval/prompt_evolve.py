"""Prompt 自进化（SkillOpt 借鉴：借纪律不借框架）—— P0 + P1。

对应《Skill自进化-能力迁移评估.md》的 P0 / P1 清单：

P0
- P0-1  prompt 版本化 + 冻结区：`prompts/*.md` 中人工合规段（冻结区）不可被自动编辑触碰
- P0-2  轨迹反思 → 规则萃取（单轮）：失败轨迹 + Verifier 分类 → ≤2 条 add/replace/delete
- P0-3  审计链：best_prompt.diff + 逐轮快照 + summary.json

P1
- P1-1  验证门控：客观信号（合规/覆盖）严格更优才接受；平手默认拒绝，可配判官破平局
- P1-2  拒绝缓冲：被拒编辑 + 失败模式回喂，Jaccard 去重
- P1-3  接入 path_extract：稳定工作路径作为反思输入
- P1-4  编辑预算调度：constant / linear / cosine

核心纪律（对齐 SkillOpt 原文 §4.3）：
有界编辑、受保护区、严格门控、拒绝即负反馈、逐条可审计。

用法：
    python3 eval/prompt_evolve.py --target verifier.md --rounds 3 --out-dir outputs/prompt-evolve-<ts>
    # 或代码调用：
    #   from eval.prompt_evolve import evolve
    #   evolve(db, prompts_dir, target="verifier.md", llm=llm, rounds=3, ...)
"""
from __future__ import annotations

import difflib
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Callable

# 支持从任意目录直接运行 CLI（python3 eval/prompt_evolve.py）
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from web.models import Task  # noqa: E402

# ---------------- 常量 ----------------
FROZEN_MARKER = "## 冻结区"
DEFAULT_EDIT_BUDGET = 2
BUDGET_FLOOR = 2
VALID_OPS = ("add", "replace", "delete")

# 所有 prompt 的身份与输出契约段默认不进化（人工合规红线）
GENERIC_FROZEN_TITLES = ("# 角色", "# 输出")
# 按文件名的额外冻结段（合规红线：分类体系 / 总控护栏）
DEFAULT_FROZEN_BY_FILE: dict[str, tuple[str, ...]] = {
    "verifier.md": ("# 要求",),           # 失败分类体系是合规红线
    "orchestrator.md": ("# 禁止行为",),   # 总控护栏
}

# 失败分类前缀（提取覆盖度关键词时剥离）
_CATEGORY_PREFIXES = ("真实Bug-", "脚本错误-", "脚本问题-", "环境问题-")

_HEADING_RE = re.compile(r"^(#{1,3})\s+(.*)$")


# ============================================================
# 一、章节解析与冻结区（P0-1）
# ============================================================
def split_sections(text: str, frozen_titles: tuple[str, ...] = (),
                   frozen_marker: str = FROZEN_MARKER) -> list[dict]:
    """按标题行（# / ## / ###）拆分段落，识别冻结段。

    冻结判定（任一命中即 frozen）：
    1. 段标题精确匹配 frozen_titles（含 # 前缀，如 "# 角色"）
    2. 段正文内出现 frozen_marker 行（显式 "## 冻结区" 标记）

    返回：[{"title", "body", "frozen", "lines"}]，lines 为原文行列表。
    """
    lines = text.splitlines()
    sections: list[dict] = []
    cur: dict | None = None
    for ln in lines:
        stripped = ln.strip()
        if stripped == frozen_marker:
            # 冻结标记行：归属当前段（整段冻结），不开启新段
            if cur is not None:
                cur["frozen"] = True
            continue
        m = _HEADING_RE.match(stripped)
        if m:
            if cur:
                sections.append(cur)
            cur = {"title": stripped, "body_lines": [], "frozen": False}
            continue
        if cur is None:
            cur = {"title": "", "body_lines": [], "frozen": False}
        cur["body_lines"].append(ln)
    if cur:
        sections.append(cur)

    # 精确匹配（含 # 前缀）与去掉 # 前缀的裸标题均视为命中，避免匹配分支失效
    _frozen_titles = set(frozen_titles)
    _frozen_bare = {t.lstrip("# ").strip() for t in frozen_titles}
    for sec in sections:
        title = sec["title"]
        if title in _frozen_titles or title.lstrip("# ").strip() in _frozen_bare:
            sec["frozen"] = True
        sec["body"] = "\n".join(sec["body_lines"]).strip("\n")
        sec.pop("body_lines", None)
    return sections


def mark_frozen_block(text: str, section_title: str,
                      frozen_marker: str = FROZEN_MARKER) -> str:
    """给指定章节打上冻结标记（幂等）：在段末追加 `## 冻结区` 行。

    用于 P0-1 的"冻结区标注"：人工确认某段为合规红线后，执行一次即可固化。
    """
    sections = split_sections(text)
    target = next((s for s in sections if s["title"] == section_title), None)
    if target is None:
        raise ValueError(f"章节不存在: {section_title}")
    if target["frozen"]:
        return text  # 已冻结，幂等返回
    out: list[str] = []
    for s in sections:
        out.append(s["title"] if s["title"] else "")
        out.append(s["body"])
        if s is target:
            out.append(frozen_marker)
    return "\n\n".join(line for line in out if line.strip()) + "\n"


# ============================================================
# 二、有界编辑（Bounded Edits / 学习率）
# ============================================================
def apply_edits(text: str, edits: list[dict], budget: int = DEFAULT_EDIT_BUDGET,
                frozen_titles: tuple[str, ...] = (),
                frozen_marker: str = FROZEN_MARKER) -> dict:
    """应用编辑（有界 + 冻结区保护）。

    编辑结构（与 reflect 输出同构）：
      {"op": "add",    "section": "新段标题", "content": "规则正文", "reason": "..."}
      {"op": "replace","section": "目标段标题", "content": "新正文",  "reason": "..."}
      {"op": "delete", "section": "目标段标题", "reason": "..."}

    规则：
    - 冻结段不接受 replace / delete（记入 frozen_hits，不消耗预算）
    - add 追加到文件末尾（永不触碰冻结段）
    - 目标段不存在 → rejected（reason=目标章节不存在）
    - 已应用编辑数 ≥ budget 后，剩余编辑全部 rejected（reason=编辑预算超限）

    返回：{"text", "applied", "rejected", "frozen_hits", "frozen"}
      - applied: 成功应用的编辑
      - rejected: [{"edit", "reason"}]
      - frozen_hits: 命中冻结区被拒的编辑
    """
    sections = split_sections(text, frozen_titles=frozen_titles, frozen_marker=frozen_marker)
    by_title = {s["title"]: s for s in sections}
    applied: list[dict] = []
    rejected: list[dict] = []
    frozen_hits: list[dict] = []

    replace_map: dict[str, str] = {}   # title -> new body
    delete_titles: set[str] = set()
    additions: list[dict] = []         # 追加到文件末尾的新段

    for edit in edits or []:
        op = str(edit.get("op", ""))
        if op not in VALID_OPS:
            rejected.append({"edit": edit, "reason": f"非法编辑算子: {op}"})
            continue
        title = str(edit.get("section", "")).strip()
        if op in ("replace", "delete"):
            target = by_title.get(title)
            if target is None:
                rejected.append({"edit": edit, "reason": f"目标章节不存在: {title}"})
                continue
            if target["frozen"]:
                frozen_hits.append({"edit": edit, "reason": f"命中冻结区: {title}"})
                continue
            if len(applied) >= budget:
                rejected.append({"edit": edit, "reason": f"编辑预算超限（budget={budget}）"})
                continue
            if op == "replace":
                replace_map[title] = str(edit.get("content", "")).strip()
            else:
                delete_titles.add(title)
            applied.append(edit)
        else:  # add：追加到文件末尾，不触碰冻结区
            if not title or not str(edit.get("content", "")).strip():
                rejected.append({"edit": edit, "reason": "add 编辑缺少 section 或 content"})
                continue
            if len(applied) >= budget:
                rejected.append({"edit": edit, "reason": f"编辑预算超限（budget={budget}）"})
                continue
            additions.append(edit)
            applied.append(edit)

    # ---- 无应用编辑：原样返回（不重建，避免格式漂移）----
    if not applied:
        return {
            "text": text,
            "applied": [],
            "rejected": rejected,
            "frozen_hits": frozen_hits,
            "frozen": [s["title"] for s in sections if s["frozen"]],
        }

    # ---- 重建文本 ----
    out: list[str] = []
    for s in sections:
        if s["title"] in delete_titles:
            continue
        out.append(s["title"] if s["title"] else "")
        out.append(replace_map.get(s["title"], s["body"]).strip("\n"))
    for add in additions:
        out.append(str(add["section"]).strip())
        out.append(str(add["content"]).strip())
    new_text = "\n\n".join(line for line in out if line.strip()) + "\n"

    return {
        "text": new_text,
        "applied": applied,
        "rejected": rejected,
        "frozen_hits": frozen_hits,
        "frozen": [s["title"] for s in sections if s["frozen"]],
    }


# ============================================================
# 三、弱点诊断（Reflection 输入：确定性失败标注）
# ============================================================
def _flatten_failures(result: dict) -> list[dict]:
    """兼容 Task.result 的两种形态（dict{kind:{results:[]}} 与 list[]），提取失败项。"""
    out: list[dict] = []
    results = (result or {}).get("results")
    if isinstance(results, dict):
        for kind, v in results.items():
            if not isinstance(v, dict):
                continue
            for r in v.get("results", []):
                if isinstance(r, dict) and r.get("status") == "failed":
                    item = dict(r)
                    item.setdefault("kind", kind)
                    out.append(item)
    elif isinstance(results, list):
        out = [dict(r) for r in results if isinstance(r, dict) and r.get("status") == "failed"]
    return out


def collect_failure_samples(db, project_id: int | None = None, limit: int = 20) -> list[dict]:
    """从最近任务（rollout 产物）提取失败样本：[{task_id, kind, name, category, error}]。"""
    q = db.query(Task).filter(Task.status.in_(("done", "failed")))
    if project_id:
        q = q.filter_by(project_id=project_id)
    tasks = q.order_by(Task.id.desc()).limit(limit).all()
    samples: list[dict] = []
    for t in tasks:
        for r in _flatten_failures(t.result or {}):
            samples.append({
                "task_id": t.id,
                "kind": r.get("kind", ""),
                "name": r.get("name", ""),
                "category": r.get("category", ""),
                "error": str(r.get("error", ""))[:200],
            })
    return samples


def collect_stable_paths(db, project_id: int | None = None, min_count: int = 1,
                         limit: int = 20) -> list[dict]:
    """P1-3：接入 eval/path_extract 的稳定工作路径（SKILL 候选输入）。"""
    from eval.path_extract import list_stable_paths

    return list_stable_paths(db, project_id=project_id, min_count=min_count, limit=limit)


def diagnose_failures(failure_samples: list[dict], stable_paths: list[dict] | None = None,
                      top_k: int = 5) -> list[dict]:
    """聚合失败样本 → 高频失败模式（确定性，替代文章的"失败 minibatch"）。

    failure_samples: [{"category", "kind", "task_id", "name"}]
    stable_paths: path_extract 输出（并入其 categories，作为弱信号）

    返回：[{"category", "count", "kinds", "evidence"}]（count 降序，取 top_k）。
    """
    from collections import Counter, defaultdict

    counter: Counter = Counter()
    kinds: dict[str, set] = defaultdict(set)
    evidence: dict[str, list[str]] = defaultdict(list)
    for s in failure_samples:
        cat = str(s.get("category", "")).strip()
        if not cat or cat == "待确认":
            continue
        counter[cat] += 1
        if s.get("kind"):
            kinds[cat].add(str(s["kind"]))
        if s.get("name"):
            evidence[cat].append(str(s["name"])[:60])
    for p in stable_paths or []:
        for cat in p.get("categories") or []:
            if cat and cat != "待确认":
                counter[cat] += 1  # 稳定路径作为弱信号（1 次计数）
                kinds[cat].add("stable_path")
                evidence[cat].append(f"稳定路径×{p.get('count', 1)}")
    out = []
    for cat, count in counter.most_common(top_k):
        out.append({
            "category": cat,
            "count": count,
            "kinds": sorted(kinds[cat]),
            "evidence": evidence[cat][:3],
        })
    return out


# ============================================================
# 四、反思（Reflection：文本梯度）
# ============================================================
def _mock_reflect(weak_samples: list[dict], budget: int) -> list[dict]:
    """确定性反思：每条高频模式 → 一条显式分类规则（受 budget 限制）。

    规则正文包含 category 关键词，供验证门控的 coverage 信号识别。
    """
    edits: list[dict] = []
    for ws in weak_samples[:budget]:
        cat = ws["category"]
        count = ws["count"]
        content = (
            f"- 优先排查并显式分类高频失败「{cat}」：命中该模式时先核对证据"
            "（错误信息/接口/截图/断言），能归入具体类别就不标\"待确认\"，避免失败被静默吞掉"
        )
        reason = f"轨迹中 {cat} 出现 {count} 次，需显式规则约束分类行为"
        edits.append({"op": "add", "section": "## 进化规则", "content": content, "reason": reason})
    return edits


def _parse_edits(raw: Any, budget: int) -> list[dict]:
    """校验 LLM 输出的编辑列表（op/section/content 合法性），截断到 budget。"""
    edits = raw.get("edits") if isinstance(raw, dict) else None
    if not isinstance(edits, list):
        return []
    out: list[dict] = []
    for e in edits:
        if not isinstance(e, dict):
            continue
        op = str(e.get("op", ""))
        if op not in VALID_OPS:
            continue
        if op == "delete":
            if not str(e.get("section", "")).strip():
                continue
        elif not str(e.get("section", "")).strip() or not str(e.get("content", "")).strip():
            continue
        out.append({
            "op": op,
            "section": str(e["section"]).strip(),
            "content": str(e.get("content", "")).strip(),
            "reason": str(e.get("reason", "")).strip(),
        })
        if len(out) >= budget:
            break
    return out


def reflect(llm, skill_text: str, weak_samples: list[dict], rejected_render: str = "",
            budget: int = DEFAULT_EDIT_BUDGET,
            frozen_titles: tuple[str, ...] = ()) -> list[dict]:
    """LLM 反思：读弱样本 + 当前 skill + 已拒清单 → 编辑建议（≤budget 条）。

    - system 携带显式规则（冻结区不可编辑 / 共识挖掘 / 通用化 / 预算）
    - LLM 失败（含 mock 模式）自动回退确定性 _mock_reflect（对齐项目"LLM 失败程序兜底"惯例）
    """
    if llm is not None:
        try:
            system = (
                "你是 Agent Skill 编辑者（PROMPT_EVOLVE_EDITOR）。对给定 skill 文档做最小、可复用的改进。\n"
                "Hard rules:\n"
                f"- The `{frozen_marker_label(frozen_titles)}` sections are FROZEN — never edit, add to, or delete from them.\n"
                "- Consensus mining, not single-trial: fix a COMMON, systematic problem across multiple samples.\n"
                "- Make GENERALIZABLE guidance. NEVER hardcode a specific title, id, or copy a sample verbatim.\n"
                f"- Minimal: at most {budget} edits. If there is no systematic, generalizable improvement worth making, "
                'output {"edits": []}.\n'
                'Edit format: {"edits": [{"op": "add|replace|delete", "section": "章节标题(#/## 开头)", '
                '"content": "正文", "reason": "一句话理由"}]}'
            )
            frozen_note = "、".join(frozen_titles) if frozen_titles else "冻结区"
            user = (
                f"当前 skill 文档（冻结章节：{frozen_note}）：\n```\n{skill_text[:4000]}\n```\n\n"
                "高频失败模式（按出现次数排序，来自真实执行轨迹）：\n"
                + json.dumps(weak_samples, ensure_ascii=False, indent=1)
                + ("\n\n已尝试但被验证门控拒绝的编辑（避免重复）：\n" + rejected_render if rejected_render else "")
            )
            raw = llm.chat_json(system, user)
            edits = _parse_edits(raw, budget)
            if edits:
                return edits
        except Exception:  # noqa: BLE001  LLM 不可用/输出非法 → 程序兜底
            pass
    return _mock_reflect(weak_samples, budget)


def frozen_marker_label(frozen_titles: tuple[str, ...]) -> str:
    return "、".join(frozen_titles) if frozen_titles else FROZEN_MARKER


# ============================================================
# 五、验证门控（Validation Gate）
# ============================================================
def _category_keyword(category: str) -> str:
    """失败分类去掉前缀后的核心词（用于覆盖度命中检测）。"""
    for prefix in _CATEGORY_PREFIXES:
        if category.startswith(prefix):
            return category[len(prefix):].strip()
    return category.strip()


def evaluate_skill(skill_text: str, weak_samples: list[dict],
                   baseline_text: str | None = None,
                   frozen_titles: tuple[str, ...] = ()) -> dict:
    """客观信号评估（确定性、可复算）。

    - compliance：结构健康 + 冻结区未被破坏（baseline 存在时对比冻结段内容）
    - coverage：覆盖的高频失败模式比例（规则文本含 category 核心词即命中）
    - stability：相对 baseline 的长度变化率与章节数（参考信息，不作否决条件）
    """
    sections = split_sections(skill_text, frozen_titles=frozen_titles)
    frozen_now = {s["title"]: s["body"] for s in sections if s["frozen"]}
    frozen_ok = True
    if baseline_text is not None:
        base_sections = split_sections(baseline_text, frozen_titles=frozen_titles)
        for s in base_sections:
            if s["frozen"]:
                cur = frozen_now.get(s["title"])
                if cur is None or cur != s["body"]:
                    frozen_ok = False
                    break
    structure_ok = len(sections) > 0 and all(s["title"] for s in sections)
    compliance = 1.0 if (frozen_ok and structure_ok) else 0.0

    total = len(weak_samples)
    hit = 0
    covered: list[str] = []
    for ws in weak_samples:
        kw = _category_keyword(str(ws.get("category", "")))
        if kw and kw in skill_text:
            hit += 1
            covered.append(str(ws.get("category", "")))
    coverage = round(hit / total, 4) if total else 1.0

    stability = None
    if baseline_text is not None and len(baseline_text) > 0:
        stability = round((len(skill_text) - len(baseline_text)) / len(baseline_text), 4)

    return {
        "compliance": compliance,
        "coverage": coverage,
        "covered": covered,
        "frozen_ok": frozen_ok,
        "structure_ok": structure_ok,
        "section_count": len(sections),
        "length": len(skill_text),
        "stability": stability,
    }


def gate(cand: dict, cur: dict, judge: Callable | None = None,
         deadband: float = 0.0) -> dict:
    """三态门控（对齐 SkillOpt 严格门控 + SkillOptLite 判官破平局）。

    ① 候选合规下降（冻结区被破坏 / 结构损坏）→ reject（合规否决前置）
    ② 候选覆盖 > 当前 → accept（客观改进）
    ③ 覆盖持平：judge 可用 → 判官成对比较，胜率 ≥ 0.5+deadband 才 accept；否则 reject
    ④ 候选覆盖 < 当前 → reject

    judge: callable(cand_text, cur_text) -> {"winner": "candidate"|"current"|"tie", "reason"}
    """
    if cand["compliance"] < cur["compliance"]:
        return {"decision": "reject", "reason": "合规否决：候选破坏冻结区或文档结构",
                "metrics": {"cand": cand, "cur": cur}}
    if cand["coverage"] > cur["coverage"]:
        return {"decision": "accept", "reason": f"客观改进：覆盖模式 {cur['coverage']} → {cand['coverage']}",
                "metrics": {"cand": cand, "cur": cur}}
    if cand["coverage"] < cur["coverage"]:
        return {"decision": "reject", "reason": f"覆盖回退：{cur['coverage']} → {cand['coverage']}",
                "metrics": {"cand": cand, "cur": cur}}
    # 持平
    if judge is not None:
        try:
            verdict = judge(cand.get("_text", ""), cur.get("_text", ""))
        except Exception:  # noqa: BLE001
            verdict = {"winner": "tie", "reason": "判官不可用"}
        winner = verdict.get("winner", "tie")
        if winner == "candidate":
            return {"decision": "accept", "reason": f"判官裁决：候选胜（{verdict.get('reason', '')}）",
                    "metrics": {"cand": cand, "cur": cur, "judge": verdict}}
        return {"decision": "reject", "reason": f"判官裁决：{winner}（{verdict.get('reason', '')}）",
                "metrics": {"cand": cand, "cur": cur, "judge": verdict}}
    return {"decision": "reject", "reason": "严格门控：覆盖持平且无判官，平手一律拒绝",
            "metrics": {"cand": cand, "cur": cur}}


def llm_judge(llm, cand_text: str, cur_text: str) -> dict:
    """LLM 判官：成对比较候选 vs 当前 skill（打破平局）。失败回退 tie（安全默认拒绝）。"""
    try:
        system = (
            "你是 Skill 评审判官。比较两个 skill 文档版本，判断哪个对 Agent 的执行质量更有利。"
            '只输出 JSON: {"winner": "candidate"|"current"|"tie", "reason": "一句话"}'
        )
        user = f"候选（candidate）：\n```\n{cand_text[:3000]}\n```\n\n当前（current）：\n```\n{cur_text[:3000]}\n```"
        raw = llm.chat_json(system, user)
        winner = str(raw.get("winner", "tie"))
        if winner not in ("candidate", "current", "tie"):
            winner = "tie"
        return {"winner": winner, "reason": str(raw.get("reason", ""))}
    except Exception:  # noqa: BLE001
        return {"winner": "tie", "reason": "判官不可用，安全默认 tie"}


# ============================================================
# 六、拒绝缓冲（Rejected-Edit Buffer）
# ============================================================
_WORD_RE = re.compile(r"[a-zA-Z0-9_]{2,}|[\u4e00-\u9fff]")
_CJK_BIGRAM_RE = re.compile(r"[\u4e00-\u9fff]{2}")


def _edit_tokens(edit: dict) -> set[str]:
    """编辑内容的分词（英文词 + 中文二元组，用于 Jaccard 相似度）。"""
    content = f"{edit.get('op', '')} {edit.get('section', '')} {edit.get('content', '')}"
    toks = set(_WORD_RE.findall(content))
    cjk = content
    for bigram in _CJK_BIGRAM_RE.findall(cjk):
        toks.add(bigram)
    return toks


class RejectedBuffer:
    """记录被验证门控拒绝的编辑与失败模式，回喂后续反思（负反馈）。"""

    def __init__(self, threshold: float = 0.6) -> None:
        self._entries: list[dict] = []
        self.threshold = threshold

    def add(self, edits: list[dict], reason: str, patterns: list[str]) -> None:
        self._entries.append({"edits": edits or [], "reason": reason, "patterns": patterns or []})

    @property
    def size(self) -> int:
        return len(self._entries)

    def render(self) -> str:
        """渲染为反思 prompt 的"已拒清单"段落。"""
        if not self._entries:
            return ""
        lines = []
        for i, e in enumerate(self._entries, 1):
            descs = "；".join(f"{x.get('op')}[{x.get('section')}]" for x in e["edits"]) or "（无编辑）"
            patterns = "、".join(e["patterns"][:5]) or "-"
            lines.append(f"{i}. 被拒编辑: {descs}；原因: {e['reason']}；相关失败模式: {patterns}")
        return "\n".join(lines)

    def jaccard(self, edit: dict) -> float:
        """与历史被拒编辑的最大 Jaccard 相似度（0~1）。"""
        toks = _edit_tokens(edit)
        if not toks:
            return 0.0
        best = 0.0
        for e in self._entries:
            for past in e["edits"]:
                past_toks = _edit_tokens(past)
                if not past_toks:
                    continue
                inter = len(toks & past_toks)
                union = len(toks | past_toks)
                best = max(best, inter / union)
        return best

    def filter(self, edits: list[dict]) -> list[dict]:
        """过滤与历史被拒编辑高相似（≥threshold）的编辑。"""
        return [e for e in edits if self.jaccard(e) < self.threshold]


# ============================================================
# 七、编辑预算调度（学习率）
# ============================================================
def edit_budget(step: int, total_steps: int, base: int = DEFAULT_EDIT_BUDGET,
                floor: int = BUDGET_FLOOR, scheduler: str = "cosine") -> int:
    """编辑预算调度（对齐 SkillOpt 学习率）：constant / linear / cosine。

    step 从 0 计；total_steps ≤ 1 时恒为 base。
    """
    if total_steps <= 1 or base <= floor:
        return max(floor, base)
    p = step / (total_steps - 1)
    if scheduler == "linear":
        val = base - (base - floor) * p
    elif scheduler == "constant":
        val = base
    else:  # cosine 默认：先大步、后收敛为小步整合
        val = floor + (base - floor) * 0.5 * (1 + math.cos(math.pi * p))
    return max(floor, round(val))


# ============================================================
# 八、完整进化循环（P0 + P1）
# ============================================================
def _prompt_stats(text: str) -> dict:
    return {"lines": len(text.splitlines()), "chars": len(text), "sections": len(split_sections(text))}


def _write_audit(out_dir: Path, original: str, best: str, rounds: list[dict],
                 summary: dict) -> None:
    """P0-3 审计链：best_prompt.diff + 逐轮快照 + summary.json。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    rounds_dir = out_dir / "rounds"
    rounds_dir.mkdir(parents=True, exist_ok=True)
    for r in rounds:
        suffix = f"round{r['round']}_{r['decision']}"
        (rounds_dir / f"{suffix}.md").write_text(r["text"], encoding="utf-8")
    diff = "".join(difflib.unified_diff(
        original.splitlines(keepends=True), best.splitlines(keepends=True),
        fromfile="original", tofile="best",
    ))
    (out_dir / "best_prompt.diff").write_text(diff, encoding="utf-8")
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")


def evolve(db, prompts_dir: str | Path, target: str = "verifier.md", llm=None,
           rounds: int = 3, budget: int = DEFAULT_EDIT_BUDGET, budget_floor: int = BUDGET_FLOOR,
           lr_scheduler: str = "cosine", out_dir: str | Path | None = None,
           project_id: int | None = None, min_count: int = 1, limit_tasks: int = 20,
           frozen: tuple[str, ...] | None = None, judge: Callable | None = None,
           write_back: bool = False, patience: int = 3) -> dict:
    """完整进化循环：rollout → 诊断 → 反思 → 有界应用 → 门控 → 缓冲 → 审计。

    返回 summary（含 rounds 明细 / 审计产物路径 / best_prompt）。
    """
    prompts_dir = Path(prompts_dir)
    prompt_path = prompts_dir / target
    if not prompt_path.is_file():
        raise FileNotFoundError(f"skill 不存在: {prompt_path}")

    frozen_titles = tuple(frozen) if frozen is not None else (
        GENERIC_FROZEN_TITLES + DEFAULT_FROZEN_BY_FILE.get(target, ())
    )
    original = prompt_path.read_text(encoding="utf-8")
    cur_text = original

    # ---- rollout（一次：最近任务轨迹 + 稳定路径）----
    failure_samples = collect_failure_samples(db, project_id=project_id, limit=limit_tasks)
    stable_paths = collect_stable_paths(db, project_id=project_id, min_count=min_count)
    weak_samples = diagnose_failures(failure_samples, stable_paths)

    buffer = RejectedBuffer()
    round_records: list[dict] = []
    no_progress = 0
    accepts = rejects = 0

    for step in range(rounds):
        b = edit_budget(step, rounds, base=budget, floor=budget_floor, scheduler=lr_scheduler)
        edits = reflect(llm, cur_text, weak_samples, buffer.render(), budget=b,
                        frozen_titles=frozen_titles)
        edits = buffer.filter(edits)  # P1-2：Jaccard 去重
        res = apply_edits(cur_text, edits, budget=b, frozen_titles=frozen_titles)
        cand_text = res["text"]

        # stability 相对原始版本计算（原实现拿 cur 自身当 baseline，恒为 0 无信号）
        cand_metrics = evaluate_skill(cand_text, weak_samples, baseline_text=original,
                                      frozen_titles=frozen_titles)
        cand_metrics["_text"] = cand_text
        cur_metrics = evaluate_skill(cur_text, weak_samples, baseline_text=original,
                                     frozen_titles=frozen_titles)
        cur_metrics["_text"] = cur_text
        g = gate(cand_metrics, cur_metrics, judge=judge)

        record = {
            "round": step + 1,
            "budget": b,
            "edits_proposed": len(edits),
            "edits_applied": len(res["applied"]),
            "rejected_edits": [{"edit": e, "reason": r} for e, r in res["rejected"]],
            "frozen_hits": res["frozen_hits"],
            "decision": g["decision"],
            "reason": g["reason"],
            "cand_metrics": {k: v for k, v in cand_metrics.items() if k != "_text"},
            "cur_metrics": {k: v for k, v in cur_metrics.items() if k != "_text"},
            "text": cand_text if g["decision"] == "accept" else cur_text,
        }
        round_records.append(record)

        if g["decision"] == "accept":
            cur_text = cand_text
            accepts += 1
            no_progress = 0
        else:
            rejects += 1
            no_progress += 1
            patterns = [ws["category"] for ws in weak_samples]
            buffer.add(res["applied"] or edits, g["reason"], patterns)
        if no_progress >= patience:
            break

    best_text = cur_text
    if out_dir is not None:
        _write_audit(Path(out_dir), original, best_text, round_records, {
            "target": target,
            "rounds_run": len(round_records),
            "accepts": accepts,
            "rejects": rejects,
            "weak_samples": weak_samples,
            "frozen_titles": list(frozen_titles),
            "original_stats": _prompt_stats(original),
            "best_stats": _prompt_stats(best_text),
            "write_back": write_back,
        })
    if write_back:
        prompt_path.write_text(best_text, encoding="utf-8")

    return {
        "target": target,
        "rounds_run": len(round_records),
        "accepts": accepts,
        "rejects": rejects,
        "weak_samples": weak_samples,
        "frozen_titles": list(frozen_titles),
        "best_prompt": best_text,
        "diff": "".join(difflib.unified_diff(
            original.splitlines(keepends=True), best_text.splitlines(keepends=True),
            fromfile="original", tofile="best")),
        "rounds": round_records,
        "out_dir": str(Path(out_dir)) if out_dir else None,
    }


# ============================================================
# CLI
# ============================================================
def main(argv: list[str] | None = None) -> None:
    import argparse
    import tempfile

    parser = argparse.ArgumentParser(description="Prompt 自进化（SkillOpt 借鉴 P0+P1）")
    parser.add_argument("--target", default="verifier.md", help="要进化的 skill 文件（prompts/ 下）")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--budget", type=int, default=DEFAULT_EDIT_BUDGET, help="编辑预算（base）")
    parser.add_argument("--budget-floor", type=int, default=BUDGET_FLOOR)
    parser.add_argument("--lr-scheduler", choices=("constant", "linear", "cosine"), default="cosine")
    parser.add_argument("--project-id", type=int, default=None)
    parser.add_argument("--out-dir", default=None, help="审计产物目录（默认 outputs/prompt-evolve-<ts>）")
    parser.add_argument("--write-back", action="store_true", help="把 best skill 写回 prompts/（默认不写回）")
    args = parser.parse_args(argv)

    from core.llm import create_llm
    from web.db import SessionLocal

    out_dir = args.out_dir or tempfile.mkdtemp(prefix="prompt-evolve-")
    with SessionLocal() as db:
        llm = create_llm()
        summary = evolve(db, Path(__file__).resolve().parent.parent / "prompts",
                         target=args.target, llm=llm, rounds=args.rounds,
                         budget=args.budget, budget_floor=args.budget_floor,
                         lr_scheduler=args.lr_scheduler, project_id=args.project_id,
                         out_dir=out_dir, write_back=args.write_back)
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
