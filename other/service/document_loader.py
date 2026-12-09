"""文档加载器：按扩展名解析并清洗为纯文本段落。

只依赖项目已有依赖（pandas / python-docx / pypdf），
扫描版 PDF 没有文本层，会被显式拒绝。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from service.chunker import normalize_text
from utils.logger_loguru import get_logger

logger = get_logger("DocumentLoader")

SUPPORTED_EXTENSIONS = {".xlsx", ".xls", ".csv", ".docx", ".pdf", ".txt", ".md"}
_ENCODINGS = ("utf-8-sig", "utf-8", "gbk", "gb18030")


class UnsupportedDocumentError(ValueError):
    """不支持或无法解析的文档格式。"""


@dataclass
class LoadedSection:
    text: str
    heading_path: str = ""
    page: Optional[int] = None
    row: Optional[int] = None


@dataclass
class LoadedDocument:
    file_type: str
    sections: List[LoadedSection] = field(default_factory=list)


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def load_file(path: str) -> LoadedDocument:
    file_path = Path(path)
    ext = file_path.suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise UnsupportedDocumentError(f"不支持的文件格式: {ext}")

    if ext in {".xlsx", ".xls"}:
        return LoadedDocument("excel", _load_table(file_path, excel=True))
    if ext == ".csv":
        return LoadedDocument("csv", _load_table(file_path, excel=False))
    if ext == ".docx":
        return LoadedDocument("docx", _load_docx(file_path))
    if ext == ".pdf":
        return LoadedDocument("pdf", _load_pdf(file_path))
    if ext == ".md":
        return LoadedDocument("markdown", _load_markdown(file_path))
    return LoadedDocument("text", _load_text(file_path))


def _read_text(path: Path) -> str:
    last_error: Optional[Exception] = None
    for encoding in _ENCODINGS:
        try:
            return path.read_text(encoding=encoding)
        except (UnicodeDecodeError, LookupError) as exc:
            last_error = exc
    raise UnsupportedDocumentError(f"无法识别文件编码: {path.name}") from last_error


def _load_table(path: Path, *, excel: bool) -> List[LoadedSection]:
    import pandas as pd

    if excel:
        frame = pd.read_excel(path, header=0, dtype=str)
    else:
        frame = None
        last_error: Optional[Exception] = None
        for encoding in _ENCODINGS:
            try:
                frame = pd.read_csv(path, header=0, dtype=str, encoding=encoding)
                break
            except (UnicodeDecodeError, LookupError) as exc:
                last_error = exc
        if frame is None:
            raise UnsupportedDocumentError(f"CSV 编码无法识别: {path.name}") from last_error

    frame = frame.where(pd.notna(frame), None)
    columns = [str(column).strip() for column in frame.columns]
    sections: List[LoadedSection] = []
    for index, values in enumerate(frame.itertuples(index=False, name=None), start=2):
        parts = []
        for column, value in zip(columns, values):
            text = normalize_text("" if value is None else str(value))
            if text and column:
                parts.append(f"{column}: {text}")
        if parts:
            sections.append(LoadedSection(text="；".join(parts), row=index))
    return sections


def _load_docx(path: Path) -> List[LoadedSection]:
    from docx import Document

    document = Document(str(path))
    sections: List[LoadedSection] = []
    heading_stack: List[str] = []

    for paragraph in document.paragraphs:
        text = normalize_text(paragraph.text)
        if not text:
            continue
        style_name = (paragraph.style.name or "").strip()
        level = _heading_level(style_name)
        if level:
            heading_stack = heading_stack[: level - 1]
            heading_stack.append(text)
            continue
        sections.append(
            LoadedSection(text=text, heading_path=" > ".join(heading_stack))
        )

    for table_index, table in enumerate(document.tables, start=1):
        rows = []
        for row in table.rows:
            cells = [normalize_text(cell.text) for cell in row.cells]
            cells = [cell for cell in cells if cell]
            if cells:
                rows.append("；".join(cells))
        if rows:
            sections.append(
                LoadedSection(
                    text="\n".join(rows),
                    heading_path=" > ".join(heading_stack + [f"表格{table_index}"]),
                )
            )
    return sections


def _heading_level(style_name: str) -> int:
    match = re.search(r"(\d+)$", style_name)
    lowered = style_name.lower()
    if lowered.startswith("heading") or "标题" in style_name:
        return int(match.group(1)) if match else 1
    return 0


def _load_pdf(path: Path) -> List[LoadedSection]:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    sections: List[LoadedSection] = []
    for page_number, page in enumerate(reader.pages, start=1):
        try:
            text = page.extract_text() or ""
        except Exception as exc:  # 单个页面解析失败不应中断整份文档
            logger.warning(
                f"PDF 页面解析失败: file={path.name}, page={page_number}, "
                f"error_type={type(exc).__name__}"
            )
            continue
        text = normalize_text(text)
        if text:
            sections.append(LoadedSection(text=text, page=page_number))

    if not sections:
        raise UnsupportedDocumentError(
            f"PDF 没有可提取的文本层（可能是扫描件）: {path.name}"
        )
    return sections


def _load_text(path: Path) -> List[LoadedSection]:
    text = normalize_text(_read_text(path))
    return [LoadedSection(text=text)] if text else []


def _load_markdown(path: Path) -> List[LoadedSection]:
    lines = _read_text(path).splitlines()
    heading_stack: List[str] = []
    buffer: List[str] = []
    sections: List[LoadedSection] = []

    def flush() -> None:
        content = normalize_text("\n".join(buffer))
        if content:
            sections.append(
                LoadedSection(text=content, heading_path=" > ".join(heading_stack))
            )

    for line in lines:
        match = re.match(r"^(#{1,6})\s+(.*)$", line)
        if match:
            flush()
            buffer = []
            level = len(match.group(1))
            heading_stack = heading_stack[: level - 1]
            heading_stack.append(match.group(2).strip())
        else:
            buffer.append(line)
    flush()
    return sections
