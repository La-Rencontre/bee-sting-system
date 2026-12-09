"""只读分裂实体自动等价映射层（加载 config/entity_equivalences.yaml，零修改官方卡带）。"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


def _norm_key(text: str) -> str:
    return re.sub(r"[\s·・\-_\"'“”‘’]+", "", text).lower()


@dataclass(slots=True)
class EquivalenceGroup:
    group_id: str
    canonical_entity_id: str
    canonical_name_cn: str
    member_entity_ids: tuple[str, ...]
    extra_aliases: tuple[str, ...] = ()
    note: str = ""


@dataclass(slots=True)
class EntityEquivalenceMap:
    """只读实体等价并联图：支持单侧 ID/别名自动展开为双侧等价实体集合。"""

    groups: list[EquivalenceGroup] = field(default_factory=list)
    category_overrides: dict[str, str] = field(default_factory=dict)
    alias_supplements: dict[str, list[str]] = field(default_factory=dict)
    _eid_to_group: dict[str, EquivalenceGroup] = field(default_factory=dict, repr=False)
    _norm_to_eids: dict[str, list[str]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._rebuild_indices()

    def _rebuild_indices(self) -> None:
        self._eid_to_group = {}
        n2e: dict[str, list[str]] = defaultdict(list)
        for grp in self.groups:
            for mid in grp.member_entity_ids:
                self._eid_to_group[mid] = grp
            for al in (*grp.extra_aliases, grp.canonical_name_cn):
                nk = _norm_key(al)
                if nk and grp.canonical_entity_id not in n2e[nk]:
                    n2e[nk].append(grp.canonical_entity_id)
        for eid, al_list in self.alias_supplements.items():
            for al in al_list:
                nk = _norm_key(al)
                canon = self.canonical_for(eid)
                if nk and canon not in n2e[nk]:
                    n2e[nk].append(canon)
        self._norm_to_eids = dict(n2e)

    @classmethod
    def empty(cls) -> EntityEquivalenceMap:
        return cls()

    @classmethod
    def from_yaml(cls, path: Path | None) -> EntityEquivalenceMap:
        if path is None or not path.exists():
            return cls.empty()
        raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        groups: list[EquivalenceGroup] = []
        for item in raw.get("groups") or []:
            if not isinstance(item, dict):
                continue
            ceid = str(item.get("canonical_entity_id") or "").strip()
            members = tuple(str(m).strip() for m in (item.get("member_entity_ids") or []) if m)
            if not ceid or not members:
                continue
            groups.append(
                EquivalenceGroup(
                    group_id=str(item.get("group_id") or ceid),
                    canonical_entity_id=ceid,
                    canonical_name_cn=str(item.get("canonical_name_cn") or ceid),
                    member_entity_ids=members,
                    extra_aliases=tuple(
                        str(a).strip() for a in (item.get("extra_aliases") or []) if str(a).strip()
                    ),
                    note=str(item.get("note") or ""),
                )
            )
        cat_ov = {str(k): str(v) for k, v in (raw.get("category_overrides") or {}).items()}
        al_sup = {
            str(k): [str(x).strip() for x in (v or []) if str(x).strip()]
            for k, v in (raw.get("alias_supplements") or {}).items()
            if isinstance(v, list)
        }
        return cls(groups=groups, category_overrides=cat_ov, alias_supplements=al_sup)

    def equivalent_group_for(self, eid: str) -> EquivalenceGroup | None:
        return self._eid_to_group.get(eid)

    def canonical_for(self, eid: str) -> str:
        grp = self._eid_to_group.get(eid)
        return grp.canonical_entity_id if grp else eid

    def expand_entity_ids(self, eids: list[str] | tuple[str, ...] | set[str]) -> list[str]:
        """将任意单侧 entity_id 列表无损展开为包含所有等价成员的去重列表（规范 ID 置前）。"""
        out: list[str] = []
        seen: set[str] = set()
        for eid in eids:
            s = str(eid).strip()
            if not s:
                continue
            grp = self._eid_to_group.get(s)
            if grp:
                for mid in grp.member_entity_ids:
                    if mid not in seen:
                        out.append(mid)
                        seen.add(mid)
            if s not in seen:
                out.append(s)
                seen.add(s)
        return out

    def lookup_alias_entity_ids(self, norm_key: str) -> list[str]:
        return list(self._norm_to_eids.get(norm_key, ()))

    def extra_aliases_for(self, eid: str) -> list[str]:
        out: list[str] = []
        grp = self._eid_to_group.get(eid)
        if grp:
            out.extend(grp.extra_aliases)
            for mid in grp.member_entity_ids:
                out.extend(self.alias_supplements.get(mid, ()))
        else:
            out.extend(self.alias_supplements.get(eid, ()))
        return list(dict.fromkeys(a for a in out if a))

    def category_override_for(self, eid: str) -> str | None:
        return self.category_overrides.get(eid)

    def canonicalize_query(self, query: str) -> tuple[str, list[str]]:
        """将查询中任意单侧跨作分裂实体确定性地规范为双侧等价标准形式，确保全链路对称。"""
        if not query or not self.groups:
            return query, []

        tokens = re.split(r"([\s/|,，、?？!！()（）]+)", query)
        matched_eids: list[str] = []
        out_tokens: list[str] = []
        changed = False
        for tok in tokens:
            if not tok or re.fullmatch(r"[\s/|,，、?？!！()（）]+", tok):
                out_tokens.append(tok)
                continue
            nk = _norm_key(tok)
            eids = self._norm_to_eids.get(nk)
            grp = self._eid_to_group.get(eids[0]) if eids else None
            if grp is not None:
                primary_code = next(
                    (
                        a
                        for a in grp.extra_aliases
                        if _norm_key(a) != _norm_key(grp.canonical_name_cn)
                    ),
                    "",
                )
                canon_surface = (
                    f"{grp.canonical_name_cn}({primary_code})"
                    if primary_code
                    else grp.canonical_name_cn
                )
                out_tokens.append(canon_surface)
                for mid in grp.member_entity_ids:
                    if mid not in matched_eids:
                        matched_eids.append(mid)
                changed = True
            else:
                out_tokens.append(tok)
        return ("".join(out_tokens) if changed else query, matched_eids)
