"""编译器确定性文本清洗与 RAG 噪声过滤原语（零 LLM、保底缓存安全）。"""

from __future__ import annotations

import re

_CJK_OCR_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_SUBSTANTIVE_CHAR_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")


def normalize_cjk_ocr_spaces(text: str) -> str:
    """折叠 OCR 文本中汉字之间的伪空格（仅作用于向量/FTS/图谱文本，不改动原始 raw_hash）。"""
    return _CJK_OCR_SPACE_RE.sub("", text or "")


def is_rag_noise_fragment(raw_text: str, *, doc_type: str = "") -> bool:
    """判断碎片是否属于 OCR 孤立页码（如 '> 18'）、纯标点或有效正文不足 6 字的噪声。"""
    stripped = _HTML_COMMENT_RE.sub(" ", raw_text or "").strip()
    chars = _SUBSTANTIVE_CHAR_RE.findall(stripped)
    if not chars:
        return True
    joined = "".join(chars)
    if joined.isdigit():
        return True
    if re.fullmatch(r"p\.?\s*\d+", joined, re.IGNORECASE):
        return True
    return bool(doc_type != "codex" and len(chars) < 6)
