"""文本分块工具。

策略按来源区分：短知识整条一个 chunk，长文本按段落累加，
单段超长时按字符窗口滑动切分，并可给每个 chunk 加标题前缀提升召回。
"""
from __future__ import annotations

import re
from typing import Iterable, List, Optional

DEFAULT_MAX_CHARS = 400
DEFAULT_OVERLAP = 60


def normalize_text(text: str) -> str:
    """清洗常见噪声：零宽字符、过多空行、首尾空白。"""
    value = str(text or "")
    value = value.replace("\u200b", "").replace("\ufeff", "")
    value = re.sub(r"[ \t]+\n", "\n", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


def split_text(
    text: str,
    max_chars: int = DEFAULT_MAX_CHARS,
    overlap: int = DEFAULT_OVERLAP,
    prefix: Optional[str] = None,
) -> List[str]:
    """按段落聚合成不超过 max_chars 的 chunk 列表。"""
    cleaned = normalize_text(text)
    if not cleaned:
        return []

    max_chars = max(100, int(max_chars))
    overlap = max(0, min(int(overlap), max_chars // 2))
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", cleaned) if p.strip()]
    if not paragraphs:
        return []

    chunks: List[str] = []
    buffer = ""
    for paragraph in paragraphs:
        if len(paragraph) > max_chars:
            if buffer:
                chunks.append(buffer)
                buffer = ""
            chunks.extend(_hard_split(paragraph, max_chars, overlap))
            continue

        candidate = f"{buffer}\n\n{paragraph}" if buffer else paragraph
        if len(candidate) <= max_chars:
            buffer = candidate
        else:
            chunks.append(buffer)
            buffer = paragraph

    if buffer:
        chunks.append(buffer)

    if prefix:
        chunks = [f"{prefix}\n{chunk}" for chunk in chunks]
    return [chunk for chunk in chunks if chunk.strip()]


def _hard_split(text: str, max_chars: int, overlap: int) -> List[str]:
    """单段超长文本按字符窗口切分。"""
    chunks: List[str] = []
    step = max(1, max_chars - overlap)
    for start in range(0, len(text), step):
        piece = text[start:start + max_chars].strip()
        if piece:
            chunks.append(piece)
        if start + max_chars >= len(text):
            break
    return chunks


def build_rows_chunks(
    rows: Iterable[str],
    max_chars: int = DEFAULT_MAX_CHARS,
    overlap: int = DEFAULT_OVERLAP,
    prefix: Optional[str] = None,
) -> List[str]:
    """表格类数据：一行一个 chunk，超长行再切分。"""
    chunks: List[str] = []
    for row in rows:
        text = normalize_text(row)
        if not text:
            continue
        if len(text) <= max_chars:
            chunks.append(f"{prefix}\n{text}" if prefix else text)
        else:
            chunks.extend(split_text(text, max_chars, overlap, prefix))
    return chunks
