"""4c-C2「用例自愈闭环」离线断言脚本。

不连真实 LLM / 不起服务，用临时 SQLite + MockLLM 覆盖：
1. Verifier 六分类 → SelfHealer 分流到「自愈 draft」/「写缺陷库」两条路径；
2. draft 落库后不直接覆盖用例预期；
3. approve 后 status=approved 且新预期写回用例；
4. reject 后 status=rejected 且用例预期不变；
5. 真 Bug 经 wire_selfheal 写回缺陷库（KnowledgeDoc/Chunk）；
6. writeback 在 db=None / embedder 缺失时静默降级、不崩。

退出码 0 = 全绿。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# 在 import web.db 前把 DATABASE_URL 指向临时 SQLite（engine 在 import 期创建）
_TMP_DIR = tempfile.mkdtemp(prefix="selfheal_verify_")
os.environ["DATABASE_URL"] = f"sqlite:///{Path(_TMP_DIR) / 'verify.db'}"

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from core.llm import MockLLM  # noqa: E402
from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m  # noqa: E402
from agents.verifier import Verifier  # noqa: E402
from agents.selfheal import SelfHealer, is_self_healable, is_real_bug  # noqa: E402
from knowledge.writeback import add_failure_entry  # noqa: E402
from web.routers.selfheal import (  # noqa: E402
    create_revision_draft, approve_revision, reject_revision, wire_selfheal,
)


def main() -> int:
    init_db()
    results: list[tuple[str, bool, str]] = []

    def check(label: str, cond: bool, detail: str = "") -> None:
        results.append((label, bool(cond), detail))

    db = SessionLocal()
    try:
        proj = m.Project(name="selfheal-proj"); db.add(proj); db.flush()
        pid = proj.id

        # 一条待自愈的用例：当前预期是旧值
        case = m.TestCase(project_id=pid, case_type="api", title="登录用例",
                          expected="HTTP 200")
        db.add(case); db.flush()
        case_id = case.id

        healer = SelfHealer(MockLLM(), Verifier(MockLLM()))

        # ---------- 1) 六分类 → 两条路径分流 ----------
        script_err = [{"name": "login_timeout", "error": "operation timeout 超时 waiting",
                       "expected": "200", "actual": "实际返回 token=abc123"}]
        real_bug = [{"name": "login_500", "error": "Internal Server Error, 500 server error",
                     "expected": "200", "actual": "500 body={oops}"}]
        cases_map = {
            "login_timeout": {"case_id": case_id, "case_type": "api", "expected": "HTTP 200"},
        }
        r1 = healer.run("api", script_err, cases=cases_map)
        check("脚本错误→产生自愈 revision draft",
              len(r1["revisions"]) == 1 and r1["revisions"][0]["after"]["expected"],
              f"revisions={len(r1['revisions'])}")
        check("脚本错误→不进缺陷库", r1["defects"] == [], f"defects={len(r1['defects'])}")

        r2 = healer.run("api", real_bug, cases=cases_map)
        check("真实Bug→产生 defect 条目",
              len(r2["defects"]) == 1 and r2["defects"][0]["detail"]["actual"],
              f"defects={len(r2['defects'])}")
        check("真实Bug→不产生自愈 draft", r2["revisions"] == [],
              f"revisions={len(r2['revisions'])}")

        # 纯函数映射表直接断言
        check("is_self_healable(脚本错误-超时)=True", is_self_healable("脚本错误-超时"))
        check("is_self_healable(脚本错误-定位失败)=True", is_self_healable("脚本错误-定位失败"))
        check("is_real_bug(真实Bug-断言失败)=True", is_real_bug("真实Bug-断言失败"))
        check("is_real_bug(环境问题-服务不可达)=False", not is_real_bug("环境问题-服务不可达"))
        check("环境问题/待确认 两不靠",
              not is_self_healable("环境问题-服务不可达") and not is_real_bug("待确认"))

        # ---------- 2) draft 不直接覆盖用例 ----------
        prop = r1["revisions"][0]
        draft = create_revision_draft(
            db, case_id=case_id, case_type="api", kind=prop["category"],
            before=prop["before"], after=prop["after"], reason=prop["reason"])
        db.flush()
        db.refresh(case)
        check("draft 落库后用例预期仍为旧值", case.expected == "HTTP 200",
              f"expected={case.expected!r}")
        check("draft 状态=draft", draft.status == "draft")

        # ---------- 3) approve 才覆盖 ----------
        out = approve_revision(db, draft.id)
        db.refresh(case)
        check("approve 后 status=approved", out["status"] == "approved")
        check("approve 后新预期写回用例", case.expected == out["after"]["expected"] and case.expected != "HTTP 200",
              f"expected={case.expected!r}")
        check("approve 返回 applied_to_case=True", out.get("applied_to_case") is True)

        # ---------- 4) reject 不覆盖 ----------
        # 再造一条 draft 用于驳回
        draft2 = create_revision_draft(
            db, case_id=case_id, case_type="api", kind="脚本错误-超时",
            before={"expected": case.expected},
            after={"expected": "绝不该被写回的新值"}, reason="测试驳回")
        db.flush()
        before_reject = case.expected
        out2 = reject_revision(db, draft2.id)
        db.refresh(case)
        check("reject 后 status=rejected", out2["status"] == "rejected")
        check("reject 不改动用例预期", case.expected == before_reject,
              f"expected={case.expected!r}")

        # ---------- 5) 真 Bug 经 wire_selfheal 写回缺陷库 ----------
        db.expire_all()
        n_docs_before = db.query(m.KnowledgeDoc).filter_by(doc_type="defects").count()
        wire_out = wire_selfheal(
            db, project_id=pid, kind="api",
            failed_results=real_bug,
            cases={"login_500": {"case_id": case_id, "case_type": "api", "expected": "200"}})
        db.flush()
        n_docs_after = db.query(m.KnowledgeDoc).filter_by(doc_type="defects").count()
        check("wire_selfheal 产生 defect 且 writeback_ok>=1",
              wire_out["writeback_ok"] >= 1, f"writeback_ok={wire_out['writeback_ok']}")
        check("缺陷库新增 KnowledgeDoc(defects)", n_docs_after == n_docs_before + 1,
              f"{n_docs_before}→{n_docs_after}")
        new_doc = db.query(m.KnowledgeDoc).filter_by(doc_type="defects").order_by(
            m.KnowledgeDoc.id.desc()).first()
        check("缺陷文档含 Chunk", new_doc is not None and len(new_doc.chunks) >= 1)
        check("缺陷 chunk 正文为文本(含 actual)",
              new_doc is not None and "实际" in (new_doc.chunks[0].content or "")
              or (new_doc is not None and "500" in (new_doc.chunks[0].content or "")))

        # ---------- 6) writeback 静默降级不崩 ----------
        deg = add_failure_entry(None, pid, 1, "真实Bug-断言失败", {"root_cause": "x"})
        check("db=None 时 writeback 降级返回 degraded=True",
              deg["degraded"] is True and deg["ok"] is False, deg.get("message", ""))
        deg2 = add_failure_entry(db, pid, 1, "真实Bug-接口报错", {},
                                 embedder=_BoomEmbedder())
        check("embedder 抛错时仍落库/降级不崩",
              deg2["ok"] is True or deg2["degraded"] is True, deg2.get("message", ""))

        db.commit()
    finally:
        db.close()

    print("=" * 60)
    all_ok = True
    for label, ok, detail in results:
        mark = "OK " if ok else "FAIL"
        print(f"[{mark}] {label}" + (f"  -> {detail}" if detail else ""))
        if not ok:
            all_ok = False
    print("=" * 60)
    print(f"临时库目录: {_TMP_DIR}")
    print("结果: " + ("全绿 OK" if all_ok else "存在失败 FAIL"))
    return 0 if all_ok else 1


class _BoomEmbedder:
    name = "boom"

    def embed(self, texts):  # noqa: D401
        raise RuntimeError("embedder down")


if __name__ == "__main__":
    raise SystemExit(main())
