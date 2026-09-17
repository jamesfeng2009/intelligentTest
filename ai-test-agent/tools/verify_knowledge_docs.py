"""P1-1 验证：知识上传 .md/.txt/.pdf/.docx 抽取 → 分片 → 入库。

用临时 SQLite + 临时 TF-IDF 词表，强制 db 向量后端，验证：
1) 四类文件（.md/.txt/.pdf/.docx）都能抽出文本且命中关键词；
2) 走 ingest_text 入库后 doc.status=ready、chunk_count>0、子块落库；
3) 损坏/空/扫描件型 PDF、损坏/伪 docx、空文件、未知扩展名均抛 DocumentExtractError（不静默空入库）。

运行时用字节构造最小合法 PDF，用 python-docx 构造最小合法 DOCX。
退出码 0 = 全绿。
"""
from __future__ import annotations

import io
import os
import sys
import tempfile
from pathlib import Path

# 必须在 import web.db 之前定好 DATABASE_URL（engine 在 import 期创建）
_TMP_DIR = tempfile.mkdtemp(prefix="p1_docs_verify_")
_TMP_DB = Path(_TMP_DIR) / "docs.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB}"
os.environ["AI_TEST_VECTOR_STORE"] = "db"            # 强制 DB 后端，确定性、不碰 chroma
os.environ["AI_TEST_TFIDF_VOCAB"] = str(Path(_TMP_DIR) / "vocab.json")

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m  # noqa: E402
from knowledge.extract import DocumentExtractError, extract_text  # noqa: E402
from web.routers.knowledge import ingest_text  # noqa: E402


def make_pdf(text: str) -> bytes:
    """字节构造一个最小合法 PDF（含正确 xref 偏移），供 pdfminer 解析。"""
    content = f"BT /F1 14 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref_pos = len(out)
    out += b"xref\n0 %d\n" % (len(objs) + 1)
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref_pos)
    return out


def make_docx(paragraphs: list[str]) -> bytes:
    """用 python-docx 在内存里造一个最小合法 docx。"""
    import docx

    doc = docx.Document()
    for p in paragraphs:
        doc.add_paragraph(p)
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "接口路径"
    table.rows[0].cells[1].text = "/api/login"
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def main() -> int:
    results: list[tuple[str, bool, str]] = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        results.append((label, ok, detail))

    init_db()
    db = SessionLocal()
    try:
        proj = m.Project(name="p1-docs")
        db.add(proj)
        db.flush()
        pid = proj.id

        # ---- 1) 四类抽取 ----
        md_bytes = "# 登录接口\n登录失败时先查账号密码，再查验证码与 SSO 日志。".encode("utf-8")
        txt_bytes = "登录失败时先查账号密码，再查验证码与 SSO 日志。纯文本说明。".encode("utf-8")
        pdf_bytes = make_pdf("Login failure troubleshooting. Check account and captcha logs.")
        docx_bytes = make_docx(["登录接口说明", "登录失败排查：账号、验证码、SSO 日志。"])

        cases = [
            ("需求.md", md_bytes, "登录接口"),
            ("note.txt", txt_bytes, "登录失败"),
            ("spec.pdf", pdf_bytes, "Login failure"),
            ("需求.docx", docx_bytes, "登录接口说明"),
        ]
        extracted: dict[str, str] = {}
        for fname, data, kw in cases:
            try:
                text = extract_text(fname, data)
                extracted[fname] = text
                check(f"抽取 {fname}", bool(kw.lower() in text.lower()),
                      f"len={len(text)} 含关键词={kw!r}")
            except DocumentExtractError as e:
                check(f"抽取 {fname}", False, f"DocumentExtractError: {e}")

        # ---- 2) 走 ingest_text 入库（四类各一条） ----
        for fname, _data, kw in cases:
            try:
                doc = ingest_text(db, pid, "prd", fname, extracted[fname])
                check(f"入库 {fname}", doc.status == "ready" and doc.chunk_count > 0,
                      f"status={doc.status} chunks={doc.chunk_count}")
            except Exception as e:  # noqa: BLE001
                check(f"入库 {fname}", False, f"{type(e).__name__}: {e}")

        # ---- 3) 损坏/异常文件必须报错（不静默空入库） ----
        bad_cases = [
            ("corrupt.pdf", b"%PDF-1.4 not really a pdf body", "损坏 PDF"),
            ("corrupt.docx", b"PK\x03\x04 not a real docx", "损坏 docx"),
            ("empty.pdf", b"", "空 PDF"),
            ("empty.docx", b"", "空 docx"),
            ("photo.pdf", b"\x89PNG\r\n\x1a\n fake image bytes", "图片型/扫描件 PDF"),
            ("slide.ppt", b"some ppt bytes", "未知扩展名"),
        ]
        for fname, data, desc in bad_cases:
            try:
                extract_text(fname, data)
                check(f"报错 {desc}", False, "应抛 DocumentExtractError 但静默通过")
            except DocumentExtractError as e:
                check(f"报错 {desc}", True, str(e)[:60])
            except Exception as e:  # noqa: BLE001
                check(f"报错 {desc}", False, f"异常类型不符: {type(e).__name__}: {e}")

        db.commit()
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
