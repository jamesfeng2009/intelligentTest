"""文档文本抽取（P1-1）：把上传的二进制文件按扩展名抽成纯文本，再交 chunking 分片。

支持：
- .md / .txt：直接按 UTF-8 解码（原路径，行为与手填 content 一致）
- .pdf：pdfminer.six 抽文本层（纯 Python，无系统依赖）
- .docx：python-docx 抽段落 + 表格单元格

设计要点：
- 文件损坏 / 扫描件（无文本层）/ 抽取结果为空时一律抛明确异常，
  不允许静默产出空内容进入分片与索引（否则会污染召回）。
- 未知扩展名抛 ValueError，由路由层转 422。
"""
from __future__ import annotations

from io import BytesIO
from pathlib import Path

SUPPORTED_EXTS = {".md", ".txt", ".pdf", ".docx"}


class DocumentExtractError(Exception):
    """文档抽取失败（损坏、不支持、无文本层等）。"""


def _decode_text(data: bytes) -> str:
    """纯文本文件解码：优先 UTF-8，回退 GBK，再不行用容错解码。"""
    for enc in ("utf-8", "utf-8-sig", "gbk", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _extract_pdf(data: bytes) -> str:
    from pdfminer.high_level import extract_text

    try:
        return extract_text(BytesIO(data)) or ""
    except Exception as e:  # noqa: BLE001  损坏 PDF / 加密 / 不支持的版本
        raise DocumentExtractError(f"PDF 解析失败（文件损坏或加密）：{e}") from e


def _extract_docx(data: bytes) -> str:
    import docx

    try:
        doc = docx.Document(BytesIO(data))
    except Exception as e:  # noqa: BLE001  损坏/非真正 docx
        raise DocumentExtractError(f"DOCX 解析失败（文件损坏或非 Word 文档）：{e}") from e

    parts: list[str] = []
    for p in doc.paragraphs:
        if p.text and p.text.strip():
            parts.append(p.text)
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def extract_text(filename: str, data: bytes) -> str:
    """按文件名扩展名抽取文本。空内容/损坏文件抛 DocumentExtractError。

    filename：上传文件名（用于判断扩展名，如 "需求.pdf"）。
    data：文件二进制内容。
    返回：抽取后的纯文本（已 strip）。
    """
    ext = Path(filename or "").suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise DocumentExtractError(
            f"不支持的文件类型 {ext or '(无扩展名)'}，支持：{sorted(SUPPORTED_EXTS)}"
        )
    if not data:
        raise DocumentExtractError("文件内容为空")

    if ext in (".md", ".txt"):
        text = _decode_text(data)
    elif ext == ".pdf":
        text = _extract_pdf(data)
    else:  # .docx
        text = _extract_docx(data)

    text = (text or "").strip()
    if not text:
        raise DocumentExtractError(
            "未能从文件中抽取到任何文本：可能是损坏文件、扫描件图片型 PDF 或空文档"
        )
    return text
