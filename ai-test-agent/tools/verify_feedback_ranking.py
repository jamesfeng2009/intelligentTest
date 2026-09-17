"""P1-4 验证：检索负反馈降权 / 正反馈加权（KnowledgeFeedback + retriever 合并重排）。

用临时 SQLite + 临时 TF-IDF 词表，强制 db 向量后端：
1) 入库两篇内容（A=登录相关、B=支付相关），query 同时与两者弱相关、与 A 强相关；
2) 同一 query 三轮召回：
   - R0：无反馈，A 在 B 之前（A 更相关）；
   - 对 B 提交正反馈(+1) → R1：B 上升到 A 之前（正反馈加权）；
   - 对 A 提交负反馈(-1) → R2：A 下跌到 B 之后（负反馈降权）。
加权幅度（正 +1 / 负 -2）大于余弦分上限 1.0，故翻转确定，不依赖词表微调。

退出码 0 = 全绿。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP_DIR = tempfile.mkdtemp(prefix="p1_fb_verify_")
_TMP_DB = Path(_TMP_DIR) / "feedback.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB}"
os.environ["AI_TEST_VECTOR_STORE"] = "db"
os.environ["AI_TEST_TFIDF_VOCAB"] = str(Path(_TMP_DIR) / "vocab.json")

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m  # noqa: E402
from web.routers.knowledge import ingest_text  # noqa: E402
from knowledge.retriever import retrieve  # noqa: E402

Q = "登录失败怎么排查"

DOC_A = (
    "登录失败排查。用户在登录页面输入账号密码后提示登录失败。"
    "请先确认账号是否存在，再检查验证码是否正确。如果是 SSO 单点登录，请查看认证服务日志。"
    "登录超时也会导致失败，需要排查网络与域名解析。"
)
DOC_B = (
    "支付失败排查。用户在支付页面提交订单后提示支付失败。"
    "请先确认订单状态，再检查支付渠道是否可用。如果是退款流程，请查看支付网关日志。"
    "支付超时也会导致失败，需要排查网络与回调地址。"
)


def index_of(results: list[dict], marker: str) -> int:
    for i, r in enumerate(results):
        if marker in r["content"]:
            return i
    return -1


def main() -> int:
    results: list[tuple[str, bool, str]] = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        results.append((label, ok, detail))

    init_db()
    db = SessionLocal()
    try:
        proj = m.Project(name="p1-fb")
        db.add(proj)
        db.flush()
        pid = proj.id

        ingest_text(db, pid, "prd", "docA.md", DOC_A)
        ingest_text(db, pid, "prd", "docB.md", DOC_B)

        # R0：无反馈基线
        r0 = retrieve(db, pid, Q, top_k=5)
        posA0 = index_of(r0, "登录失败排查")
        posB0 = index_of(r0, "支付失败排查")
        check("R0 两篇都被召回", posA0 != -1 and posB0 != -1,
              f"A@{posA0} B@{posB0} 共{len(r0)}条")
        check("R0 A 在 B 之前（A 更相关）",
              posA0 != -1 and posB0 != -1 and posA0 < posB0,
              f"A@{posA0} < B@{posB0}")

        # 找到 B 的 chunk_id，提交正反馈
        r0_by_marker = {r["content"][:6]: r for r in r0}
        b_row = next(r for r in r0 if "支付失败排查" in r["content"])
        db.add(m.KnowledgeFeedback(chunk_id=b_row["chunk_id"], query=Q, user_id="tester", vote=1))
        db.commit()

        # R1：正反馈后，B 应上升到 A 之前
        r1 = retrieve(db, pid, Q, top_k=5)
        posA1 = index_of(r1, "登录失败排查")
        posB1 = index_of(r1, "支付失败排查")
        check("R1 正反馈后 B 上升", posB1 != -1 and posA1 != -1 and posB1 < posA1,
              f"B@{posB1} < A@{posA1}")

        # 对 A 提交负反馈
        a_row = next(r for r in r1 if "登录失败排查" in r["content"])
        db.add(m.KnowledgeFeedback(chunk_id=a_row["chunk_id"], query=Q, user_id="tester", vote=-1))
        db.commit()

        # R2：负反馈后，A 应下跌到 B 之后
        r2 = retrieve(db, pid, Q, top_k=5)
        posA2 = index_of(r2, "登录失败排查")
        posB2 = index_of(r2, "支付失败排查")
        check("R2 负反馈后 A 下跌", posA2 != -1 and posB2 != -1 and posA2 > posB2,
              f"A@{posA2} > B@{posB2}")

        # 分数自洽：R2 中 A 的分应低于 B 的分
        a_score = next(r["score"] for r in r2 if "登录失败排查" in r["content"])
        b_score = next(r["score"] for r in r2 if "支付失败排查" in r["content"])
        check("R2 A 调整分 < B 调整分", a_score < b_score,
              f"A={a_score} < B={b_score}")

        # 反馈已落库
        fb_cnt = db.query(m.KnowledgeFeedback).count()
        check("反馈已落库", fb_cnt == 2, f"feedback rows={fb_cnt}")
    finally:
        db.close()

    print("=" * 60)
    all_ok = True
    for label, ok, detail in results:
        mark = "✅" if ok else "❌"
        print(f"{mark} {label}  -> {detail}")
        if not ok:
            all_ok = False
    print("=" * 60)
    print(f"临时库: {_TMP_DB}")
    print("结果: " + ("全绿 ✅" if all_ok else "存在失败 ❌"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
