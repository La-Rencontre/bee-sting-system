"""《少女前线》只读专有术语表加载与查询归一化/双语扩展器（config/gfl_glossary.yaml）。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


def _norm_key(text: str) -> str:
    return re.sub(r"[\s·・\-_\"'“”‘’]+", "", text).lower()


@dataclass(slots=True)
class GlossaryTerm:
    term_id: str
    canonical_cn: str
    category: str
    aliases: tuple[str, ...]
    summary_cn: str = ""
    sources: tuple[str, ...] = ()


@dataclass(slots=True)
class GlossaryIndex:
    """只读专有术语对照表索引，支持外文/缩写归一及 cross_lingual 双向扩展。"""

    terms: list[GlossaryTerm] = field(default_factory=list)
    _norm_to_terms: dict[str, list[GlossaryTerm]] = field(default_factory=dict, repr=False)
    _searchable_pairs: list[tuple[str, str, GlossaryTerm]] = field(default_factory=list, repr=False)

    def __post_init__(self) -> None:
        n2t: dict[str, list[GlossaryTerm]] = {}
        pairs: list[tuple[str, str, GlossaryTerm]] = []
        for term in self.terms:
            forms = [term.canonical_cn, *term.aliases]
            for f in forms:
                cf = f.strip()
                if len(cf) < 2:
                    continue
                nk = _norm_key(cf)
                if nk:
                    n2t.setdefault(nk, [])
                    if term not in n2t[nk]:
                        n2t[nk].append(term)
                    pairs.append((cf.lower(), nk, term))
        self._norm_to_terms = n2t
        self._searchable_pairs = pairs

    @classmethod
    def empty(cls) -> GlossaryIndex:
        return cls()

    @classmethod
    def from_yaml(cls, path: Path | None) -> GlossaryIndex:
        if path is None or not path.exists():
            return cls.empty()
        raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        items: list[GlossaryTerm] = []
        for item in raw.get("terms") or []:
            if not isinstance(item, dict):
                continue
            cn = str(item.get("canonical_cn") or "").strip()
            if not cn:
                continue
            items.append(
                GlossaryTerm(
                    term_id=str(item.get("term_id") or cn),
                    canonical_cn=cn,
                    category=str(item.get("category") or "lore_term"),
                    aliases=tuple(
                        str(a).strip() for a in (item.get("aliases") or []) if str(a).strip()
                    ),
                    summary_cn=str(item.get("summary_cn") or ""),
                    sources=tuple(str(s) for s in (item.get("sources") or [])),
                )
            )
        return cls(terms=items)

    def match_query_terms(self, query: str) -> list[GlossaryTerm]:
        q_low = query.lower()
        q_norm = _norm_key(query)
        matched: list[GlossaryTerm] = []
        seen_ids: set[str] = set()

        # 先尝试英文/数字 token 词边界精确匹配，避免短词误触发（如 "au" 误匹配 "because"）
        tokens = [t.lower() for t in re.split(r"[\s/|,，、?？!！()（）\[\]]+", query) if t.strip()]
        tok_norms = {_norm_key(t) for t in tokens if _norm_key(t)}
        for nk in tok_norms:
            for term in self._norm_to_terms.get(nk, ()):
                if term.term_id not in seen_ids:
                    matched.append(term)
                    seen_ids.add(term.term_id)

        # 对长度 >= 3 的中文或复合专名进行子串扫描（避免 2 字符英文词误匹配）
        for raw_low, nk, term in self._searchable_pairs:
            if term.term_id in seen_ids:
                continue
            is_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in raw_low)
            if (
                is_cjk
                and len(raw_low) >= 2
                and raw_low in q_low
                or not is_cjk
                and len(nk) >= 4
                and (raw_low in q_low or nk in q_norm)
            ):
                matched.append(term)
                seen_ids.add(term.term_id)
        return matched

    def expand_query_terms(
        self,
        query: str,
        *,
        cross_lingual: bool = False,
        max_terms: int = 8,
    ) -> list[str]:
        """根据只读术语表提取规范中文及跨语种等价词。"""
        matched = self.match_query_terms(query)
        if not matched:
            return []
        q_low = query.lower()
        expansions: list[str] = []
        seen_low: set[str] = set()

        def _is_cn_or_en(tok: str) -> bool:
            if any("\u4e00" <= ch <= "\u9fff" for ch in tok):
                return not any(
                    ("\u3040" <= ch <= "\u30ff") or ("\uac00" <= ch <= "\ud7af") for ch in tok
                )
            return tok.isascii()

        def _push(tok: str) -> None:
            st = tok.strip()
            if not st or len(st) < 2 or not _is_cn_or_en(st):
                return
            if st.endswith("变体") and len(st) <= 10:
                return
            sl = st.lower()
            if sl in seen_low or sl == q_low:
                return
            seen_low.add(sl)
            expansions.append(st)

        for term in matched:
            # 总是补入中文标准词与核心中文/英文等价词，跳过小语种噪声翻译
            _push(term.canonical_cn)
            if cross_lingual:
                for al in term.aliases[:5]:
                    _push(al)
            else:
                for al in term.aliases[:3]:
                    _push(al)
            if len(expansions) >= max_terms:
                break
        return expansions[:max_terms]
