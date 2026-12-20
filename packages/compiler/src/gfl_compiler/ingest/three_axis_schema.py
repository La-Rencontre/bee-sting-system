"""阶段 2B-1：三轴元数据 LLM 协作契约（ThreeAxisEnrichmentProposal）、确定性校验与审签落盘。

涵盖三轴元数据：
1. 作品 / 来源 / 权威层轴（work / doc_type / canon_tier / display_order / retcon_links）
2. 实体 / 别名 / 等价 / 术语轴（entities / entity_aliases / equivalences / glossary / jieba）
3. 时间线 / 叙事顺序 / 编年摘要轴（story_year / timeline_refs / prev-next / summary）
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from gfl_compiler.db.sqlite_store import append_changelog, init_ledger_db, utc_now_iso
from gfl_compiler.extractors.elmo_scripts import _normalize_alias_key
from gfl_engine.ingest.incremental_p1 import (
    apply_ledger_and_p1_delta,
    resolve_space_index_p1_path,
)
from gfl_engine.ingest.schema import (
    FLEXIBLE_DOC_TYPES,
    STRICT_DOC_TYPES,
    IngestMutation,
    IngestTagAssertion,
)

VALID_WORKS: frozenset[str] = frozenset(
    {"gfl1", "nc", "gfl2", "rc", "artbook", "bakery_legacy", "fc", "leak", "cross_work"}
)
_ALL_DOC_TYPES: frozenset[str] = STRICT_DOC_TYPES | FLEXIBLE_DOC_TYPES
_CHUNK_ID_KEY_NAMES: frozenset[str] = frozenset({"chunk_id", "chunk_ids"})
_CHUNK_ID_VAL_RE = re.compile(r":c\d{3,4}(?:$|:)")


def _open_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{Path(path).resolve().as_posix()}?mode=ro", uri=True)


def _scan_forbidden_chunk_keys(obj: Any, path: str = "$") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).strip().lower()
            if kl in _CHUNK_ID_KEY_NAMES:
                raise ValueError(f"严禁持久化 chunk_id 字段（位置: {path}.{k}）")
            _scan_forbidden_chunk_keys(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _scan_forbidden_chunk_keys(item, f"{path}[{idx}]")


def _assert_not_chunk_id_value(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    if _CHUNK_ID_VAL_RE.search(v):
        raise ValueError(f"字段 {field_name} 严禁引用易失 chunk_id: {v!r}")
    return v


class RetconLinkPatch(BaseModel):
    """官方吃书 / 修订映射补丁。"""

    retcon_id: str
    topic: str
    old_record_id: str
    new_record_id: str
    related_new_record_ids: list[str] = Field(default_factory=list)
    old_canon_tier: int = 25
    new_canon_tier: int = 10
    summary: str = ""
    status: Literal["confirmed", "suspected", "pending_resolution"] = "confirmed"
    keywords: list[str] = Field(default_factory=list)

    @field_validator("old_record_id", "new_record_id")
    @classmethod
    def _check_anchor(cls, value: str) -> str:
        res = _assert_not_chunk_id_value(value, "record_id")
        if not res:
            raise ValueError("retcon_link 必须提供非空 record_id")
        return res

    @field_validator("related_new_record_ids")
    @classmethod
    def _check_related(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        for v in values:
            res = _assert_not_chunk_id_value(v, "related_new_record_ids")
            if res:
                out.append(res)
        return out


class WorkSourceAxisPatch(BaseModel):
    """轴 1：作品 / 来源 / 权威层 / 排序元数据补丁。"""

    doc_id: str
    work: str | None = None
    doc_type: str | None = None
    canon_tier: int | None = None
    category: str | None = None
    display_order: int | float | None = None
    canonical_cluster_id: str | None = None
    title_cn: str | None = None
    tag_assertions: list[IngestTagAssertion] = Field(default_factory=list)
    retcon_links: list[RetconLinkPatch] = Field(default_factory=list)

    @field_validator("doc_id")
    @classmethod
    def _check_doc_id(cls, value: str) -> str:
        res = _assert_not_chunk_id_value(value, "doc_id")
        if not res:
            raise ValueError("doc_id 不能为空")
        return res

    @field_validator("work")
    @classmethod
    def _check_work(cls, value: str | None) -> str | None:
        if value is None:
            return None
        v = value.strip()
        if v not in VALID_WORKS:
            raise ValueError(f"非法 work={v!r}，允许: {sorted(VALID_WORKS)}")
        return v

    @field_validator("doc_type")
    @classmethod
    def _check_doc_type(cls, value: str | None) -> str | None:
        if value is None:
            return None
        v = value.strip()
        if v not in _ALL_DOC_TYPES:
            raise ValueError(f"非法 doc_type={v!r}，允许: {sorted(_ALL_DOC_TYPES)}")
        return v

    @field_validator("canon_tier")
    @classmethod
    def _check_tier(cls, value: int | None) -> int | None:
        if value is None:
            return None
        if not (10 <= int(value) <= 50):
            raise ValueError(f"canon_tier 必须在 [10, 50] 区间内，收到: {value}")
        return int(value)


class EntityDefinitionPatch(BaseModel):
    """轴 2：新增或补全实体定义。"""

    entity_id: str
    category: str = "character"
    canonical_name_cn: str
    names: dict[str, str] = Field(default_factory=dict)
    attributes: dict[str, Any] = Field(default_factory=dict)
    merged_into_entity_id: str | None = None
    aliases: list[str] = Field(default_factory=list)
    lang: str = "zh"

    @field_validator("entity_id", "canonical_name_cn")
    @classmethod
    def _check_non_empty(cls, value: str) -> str:
        v = value.strip()
        if not v:
            raise ValueError("entity_id 与 canonical_name_cn 不能为空")
        return v


class EntityAliasPatch(BaseModel):
    """轴 2：增量别名映射。"""

    entity_id: str
    alias_text: str
    lang: str = "zh"
    source: str = "three_axis_llm"

    @field_validator("entity_id", "alias_text")
    @classmethod
    def _check_non_empty(cls, value: str) -> str:
        v = value.strip()
        if not v:
            raise ValueError("entity_id 与 alias_text 不能为空")
        return v


class EntityEquivalencePatch(BaseModel):
    """轴 2：跨作等价组增量补丁（同步至 config/entity_equivalences.yaml）。"""

    group_id: str
    canonical_entity_id: str
    canonical_name_cn: str
    member_entity_ids: list[str]
    extra_aliases: list[str] = Field(default_factory=list)
    note: str = ""

    @model_validator(mode="after")
    def _check_members(self) -> EntityEquivalencePatch:
        if not self.member_entity_ids:
            raise ValueError("entity_equivalences 必须至少包含 1 个 member_entity_ids")
        if self.canonical_entity_id not in self.member_entity_ids:
            self.member_entity_ids = [self.canonical_entity_id, *self.member_entity_ids]
        return self


class GlossaryTermPatch(BaseModel):
    """轴 2：专名术语词表增量补丁（同步至 config/gfl_glossary.yaml & jieba_gfl_dict.txt）。"""

    term_id: str
    canonical_cn: str
    category: str = "lore_term"
    aliases: list[str] = Field(default_factory=list)
    summary_cn: str = ""
    sources: list[str] = Field(default_factory=list)
    add_to_jieba: bool = True
    jieba_freq: int = 500
    jieba_pos: str = "nz"


class TimelineNarrativePatch(BaseModel):
    """轴 3：时间线 / 叙事顺序 / 编年摘要补丁。"""

    doc_id: str
    story_year_min: int | None = None
    story_year_max: int | None = None
    year_evidence: str = ""
    precision_status: Literal["confirmed", "approx", "estimated", "undated"] = "confirmed"
    timeline_ref_id: str | None = None
    timeline_title: str = ""
    event_type: str = "campaign"
    prev_doc_id: str | None = None
    next_doc_id: str | None = None
    chronicle_summary_cn: str = ""

    @field_validator("doc_id")
    @classmethod
    def _check_doc_id(cls, value: str) -> str:
        res = _assert_not_chunk_id_value(value, "doc_id")
        if not res:
            raise ValueError("doc_id 不能为空")
        return res

    @field_validator("prev_doc_id", "next_doc_id")
    @classmethod
    def _check_neighbors(cls, value: str | None) -> str | None:
        return _assert_not_chunk_id_value(value, "prev_doc_id/next_doc_id")

    @model_validator(mode="after")
    def _check_years(self) -> TimelineNarrativePatch:
        for y in (self.story_year_min, self.story_year_max):
            if y is not None and not (1900 <= int(y) <= 2200):
                raise ValueError(f"年份超出合法范围 [1900, 2200]: {y}")
        if (
            self.story_year_min is not None
            and self.story_year_max is not None
            and self.story_year_min > self.story_year_max
        ):
            raise ValueError(
                f"story_year_min ({self.story_year_min}) 不能大于 "
                f"story_year_max ({self.story_year_max})"
            )
        return self


class MediaAnchorPatch(BaseModel):
    """孤儿媒体人工锚点补丁（同步至 config/media_manual_anchors.yaml）。"""

    source_archive: str
    doc_ids: list[str] = Field(default_factory=list)
    entity_names: list[str] = Field(default_factory=list)
    asset_role: str = "story_cg"
    paired_caption: str = ""
    note: str = ""


class ThreeAxisEnrichmentProposal(BaseModel):
    """静态入库三轴元数据 LLM 提案契约（双轨产出，统一确定性校验后落盘）。"""

    schema_version: str = "1.0"
    run_id: str = ""
    author: str = "llm_agent"
    rationale: str = ""
    work_source_patches: list[WorkSourceAxisPatch] = Field(default_factory=list)
    entities: list[EntityDefinitionPatch] = Field(default_factory=list)
    entity_aliases: list[EntityAliasPatch] = Field(default_factory=list)
    entity_equivalences: list[EntityEquivalencePatch] = Field(default_factory=list)
    glossary_terms: list[GlossaryTermPatch] = Field(default_factory=list)
    jieba_extra_words: list[str] = Field(default_factory=list)
    timeline_patches: list[TimelineNarrativePatch] = Field(default_factory=list)
    retcon_links: list[RetconLinkPatch] = Field(default_factory=list)
    media_anchors: list[MediaAnchorPatch] = Field(default_factory=list)
    extra_tag_assertions: list[IngestTagAssertion] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _reject_chunk_id_keys(cls, raw: Any) -> Any:
        _scan_forbidden_chunk_keys(raw)
        return raw

    @model_validator(mode="after")
    def _validate_target_ids(self) -> ThreeAxisEnrichmentProposal:
        for ta in self.extra_tag_assertions:
            _assert_not_chunk_id_value(ta.target_id, "extra_tag_assertions.target_id")
        for wp in self.work_source_patches:
            for ta in wp.tag_assertions:
                _assert_not_chunk_id_value(ta.target_id, "work_source_patches.tag_assertions")
        return self

    def all_retcon_links(self) -> list[RetconLinkPatch]:
        out = list(self.retcon_links)
        for wp in self.work_source_patches:
            out.extend(wp.retcon_links)
        return out


def _detect_merge_cycles(merge_map: dict[str, str | None]) -> list[str]:
    errors: list[str] = []
    visited: set[str] = set()
    for start in sorted(merge_map.keys()):
        if start in visited:
            continue
        trail: list[str] = []
        trail_idx: dict[str, int] = {}
        cur: str | None = start
        while cur is not None:
            if cur in trail_idx:
                cycle = [*trail[trail_idx[cur] :], cur]
                errors.append(f"merged_into_cycle: {' -> '.join(cycle)}")
                break
            if cur in visited:
                break
            trail_idx[cur] = len(trail)
            trail.append(cur)
            cur = merge_map.get(cur)
        visited.update(trail)
    return errors


def _canonical_root(entity_id: str, merge_map: dict[str, str | None]) -> str:
    seen: set[str] = set()
    cur = entity_id
    while cur not in seen:
        seen.add(cur)
        nxt = merge_map.get(cur)
        if not nxt:
            return cur
        cur = nxt
    return entity_id


def validate_three_axis_proposal(
    proposal: ThreeAxisEnrichmentProposal,
    *,
    ledger_db_path: Path,
    candidates_by_doc_id: dict[str, IngestMutation] | None = None,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    """确定性校验三轴提案：零写盘，检查 doc_id/实体环路/别名冲突/吃书锚点/标签域。"""
    errors: list[str] = []
    warnings: list[str] = []
    cand_map = candidates_by_doc_id or {}

    known_doc_ids: set[str] = set(cand_map.keys())
    known_unit_ids: set[str] = set()
    for mut in cand_map.values():
        for sec in mut.sections:
            for u in sec.units:
                if u.record_id:
                    known_unit_ids.add(u.record_id)

    merge_map: dict[str, str | None] = {}
    existing_entities: set[str] = set()
    alias_to_entities: dict[str, set[str]] = defaultdict(set)
    tag_allowed: dict[str, set[Any]] = {}

    if Path(ledger_db_path).exists():
        with contextlib.closing(_open_ro(Path(ledger_db_path))) as conn:
            for (did,) in conn.execute("SELECT doc_id FROM documents").fetchall():
                known_doc_ids.add(str(did))
            for (rid,) in conn.execute("SELECT record_id FROM raw_units").fetchall():
                known_unit_ids.add(str(rid))
            for eid, merged in conn.execute(
                "SELECT entity_id, merged_into_entity_id FROM entities"
            ).fetchall():
                e_str = str(eid)
                existing_entities.add(e_str)
                merge_map[e_str] = str(merged) if merged else None
            for al, eid in conn.execute(
                "SELECT alias_text, entity_id FROM entity_aliases"
            ).fetchall():
                nk = _normalize_alias_key(str(al or ""))
                if nk:
                    alias_to_entities[nk].add(str(eid))
            has_tr = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_registry'"
                ).fetchone()
                is not None
            )
            if has_tr:
                tr_cols = {
                    str(r[1]) for r in conn.execute("PRAGMA table_info(tag_registry)").fetchall()
                }
                if "allowed_values_json" in tr_cols:
                    for tname, av_raw in conn.execute(
                        "SELECT tag_name, allowed_values_json FROM tag_registry"
                    ).fetchall():
                        try:
                            av = json.loads(av_raw or "[]")
                        except json.JSONDecodeError:
                            av = []
                        if isinstance(av, list) and av:
                            tag_allowed[str(tname)] = set(av)

    # 1) 合并提案实体定义并检测 merged_into 环路
    proposal_entities: set[str] = set()
    for ent in proposal.entities:
        proposal_entities.add(ent.entity_id)
        merge_map[ent.entity_id] = ent.merged_into_entity_id
    all_entities = existing_entities | proposal_entities

    for ent in proposal.entities:
        if ent.merged_into_entity_id and ent.merged_into_entity_id not in all_entities:
            errors.append(
                f"unknown_merged_target: {ent.entity_id} -> {ent.merged_into_entity_id}"
            )
    errors.extend(_detect_merge_cycles(merge_map))

    # 等价组内的成员共享别名不视为冲突
    eq_groups: dict[str, set[str]] = defaultdict(set)
    if config_dir and (Path(config_dir) / "entity_equivalences.yaml").is_file():
        eq_doc = (
            yaml.safe_load(
                (Path(config_dir) / "entity_equivalences.yaml").read_text(encoding="utf-8")
            )
            or {}
        )
        for g in eq_doc.get("groups") or []:
            if isinstance(g, dict):
                members = {str(m) for m in (g.get("member_entity_ids") or [])}
                for m in members:
                    eq_groups[m].update(members)
    for eqp in proposal.entity_equivalences:
        members = set(eqp.member_entity_ids)
        for m in members:
            eq_groups[m].update(members)

    # 2) 检测提案别名冲突与未知目标实体
    proposed_alias_pairs: list[tuple[str, str]] = []
    for ent in proposal.entities:
        for al in ent.aliases:
            proposed_alias_pairs.append((ent.entity_id, al))
    for ap in proposal.entity_aliases:
        proposed_alias_pairs.append((ap.entity_id, ap.alias_text))

    proposed_by_key: dict[str, set[str]] = defaultdict(set)
    for eid, al in proposed_alias_pairs:
        if eid not in all_entities:
            errors.append(f"unknown_alias_entity: alias={al!r} -> {eid}")
            continue
        nk = _normalize_alias_key(al)
        if not nk:
            continue
        root = _canonical_root(eid, merge_map)
        proposed_by_key[nk].add(root)
        # 检查与既有未合并、非等价组实体的别名冲突
        existing_roots = {
            _canonical_root(e, merge_map) for e in alias_to_entities.get(nk, set())
        }
        for eroot in sorted(existing_roots):
            if eroot == root:
                continue
            if eroot in eq_groups.get(root, set()) or root in eq_groups.get(eroot, set()):
                continue
            errors.append(
                f"alias_collision: alias={al!r} 拟绑定 {eid}({root})，但底账已绑定 {eroot}"
            )

    for nk, roots in sorted(proposed_by_key.items()):
        if len(roots) > 1:
            rlist = sorted(roots)
            if not all(r in eq_groups.get(rlist[0], set()) or r == rlist[0] for r in rlist):
                errors.append(f"alias_collision_in_proposal: key={nk!r} -> {rlist}")

    # 3) 校验 doc_id 引用有效性
    for wp in proposal.work_source_patches:
        if wp.doc_id not in known_doc_ids:
            errors.append(f"unknown_doc_id(work_source_patches): {wp.doc_id}")
        for ta in wp.tag_assertions:
            if ta.tag_name in tag_allowed and ta.value not in tag_allowed[ta.tag_name]:
                errors.append(
                    f"disallowed_tag_value: {ta.tag_name}={ta.value!r} "
                    f"(allowed={sorted(tag_allowed[ta.tag_name])})"
                )

    for tp in proposal.timeline_patches:
        if tp.doc_id not in known_doc_ids:
            errors.append(f"unknown_doc_id(timeline_patches): {tp.doc_id}")
        if tp.prev_doc_id and tp.prev_doc_id not in known_doc_ids:
            errors.append(f"unknown_prev_doc_id: {tp.doc_id} prev={tp.prev_doc_id}")
        if tp.next_doc_id and tp.next_doc_id not in known_doc_ids:
            errors.append(f"unknown_next_doc_id: {tp.doc_id} next={tp.next_doc_id}")

    for ma in proposal.media_anchors:
        for did in ma.doc_ids:
            if did not in known_doc_ids:
                errors.append(f"unknown_media_anchor_doc_id: {ma.source_archive} -> {did}")

    for ta in proposal.extra_tag_assertions:
        if ta.tag_name in tag_allowed and ta.value not in tag_allowed[ta.tag_name]:
            errors.append(
                f"disallowed_tag_value: {ta.tag_name}={ta.value!r} "
                f"(allowed={sorted(tag_allowed[ta.tag_name])})"
            )

    # 4) 校验 retcon_links 锚点存在性
    for rl in proposal.all_retcon_links():
        for label, rid in (
            ("old_record_id", rl.old_record_id),
            ("new_record_id", rl.new_record_id),
        ):
            if ":pending_ocr" in rid:
                warnings.append(f"retcon_pending_resolution: {rl.retcon_id} {label}={rid}")
            elif known_unit_ids and rid not in known_unit_ids:
                errors.append(f"missing_retcon_anchor: {rl.retcon_id} {label}={rid}")

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "summary": {
            "work_source_patches": len(proposal.work_source_patches),
            "entities": len(proposal.entities),
            "entity_aliases": len(proposal.entity_aliases),
            "entity_equivalences": len(proposal.entity_equivalences),
            "glossary_terms": len(proposal.glossary_terms),
            "timeline_patches": len(proposal.timeline_patches),
            "retcon_links": len(proposal.all_retcon_links()),
            "media_anchors": len(proposal.media_anchors),
            "extra_tag_assertions": len(proposal.extra_tag_assertions),
        },
    }


def _is_official_canon_path(path: Path) -> bool:
    parts = [p.lower() for p in Path(path).resolve().parts]
    for i in range(len(parts) - 1):
        if parts[i] == "cartridges" and parts[i + 1] == "official_canon":
            return True
    return False


def _backup_files(files: list[Path], backups_root: Path) -> Path:
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    bdir = Path(backups_root) / f"static_ingest_{ts}"
    bdir.mkdir(parents=True, exist_ok=True)
    for fp in files:
        if fp.is_file():
            shutil.copy2(fp, bdir / fp.name)
    return bdir


def _patch_yaml_list_idempotent(
    yaml_path: Path,
    *,
    list_key: str,
    id_field: str,
    new_items: list[dict[str, Any]],
    count_key: str | None = None,
    default_header: dict[str, Any] | None = None,
) -> int:
    if not new_items:
        return 0
    if yaml_path.is_file():
        doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    else:
        doc = dict(default_header or {"schema_version": "1.0"})
    items = list(doc.get(list_key) or [])
    idx_by_id = {
        str(it.get(id_field)): i
        for i, it in enumerate(items)
        if isinstance(it, dict) and it.get(id_field)
    }
    added_or_updated = 0
    for item in new_items:
        key = str(item.get(id_field) or "")
        if not key:
            continue
        if key in idx_by_id:
            items[idx_by_id[key]] = item
        else:
            idx_by_id[key] = len(items)
            items.append(item)
        added_or_updated += 1
    doc[list_key] = items
    if count_key:
        doc[count_key] = len(items)
    yaml_path.parent.mkdir(parents=True, exist_ok=True)
    yaml_path.write_text(
        yaml.safe_dump(doc, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return added_or_updated


def _append_jieba_words_idempotent(
    jieba_path: Path, entries: list[tuple[str, int, str]]
) -> int:
    if not entries:
        return 0
    existing: set[str] = set()
    lines: list[str] = []
    if jieba_path.is_file():
        lines = jieba_path.read_text(encoding="utf-8").splitlines()
        for ln in lines:
            tok = ln.strip().split()[0] if ln.strip() else ""
            if tok:
                existing.add(tok)
    added = 0
    for word, freq, pos in entries:
        w = word.strip()
        if not w or w in existing:
            continue
        existing.add(w)
        lines.append(f"{w} {freq} {pos}")
        added += 1
    if added:
        jieba_path.parent.mkdir(parents=True, exist_ok=True)
        jieba_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return added


def apply_three_axis_and_stage(
    *,
    run_dir: Path,
    proposal: ThreeAxisEnrichmentProposal,
    workspace_dir: Path,
    index_p1_path: Path | None = None,
    config_dir: Path | None = None,
    approve: bool = False,
    allow_official_canon: bool = False,
    backups_root: Path | None = None,
    space_id: str = "official_canon",
) -> dict[str, Any]:
    """三轴提案审签与工作态落盘。

    默认 approve=False 严格干跑（零写盘）；仅 approve=True 且确定性校验全绿时才执行：
    前向原子备份 → 工作态 ledger/index_p1 增量合入 → 幂等配置补丁 → 输出 delta_manifest.json。
    """
    rdir = Path(run_dir).resolve()
    wdir = Path(workspace_dir).resolve()
    if _is_official_canon_path(wdir) and not allow_official_canon:
        raise PermissionError(
            f"禁止直接写入只读官方卡带目录: {wdir}（请使用工作态目录或显式 --allow-official-canon）"
        )

    ledger_path = wdir / "ledger.db"
    index_path = resolve_space_index_p1_path(wdir, index_p1_path)
    if _is_official_canon_path(index_path.parent) and not allow_official_canon:
        raise PermissionError(
            f"禁止直接写入只读官方卡带索引: {index_path}"
            "（请使用工作态路径或显式 --allow-official-canon）"
        )

    # 加载 scan 阶段导出的 candidates.json 与 diff_report.json
    candidates_path = rdir / "candidates.json"
    candidates: list[IngestMutation] = []
    if candidates_path.is_file():
        raw_cands = json.loads(candidates_path.read_text(encoding="utf-8"))
        for item in raw_cands:
            candidates.append(IngestMutation.model_validate(item))
    candidates_by_id: dict[str, IngestMutation] = {m.doc_id: m for m in candidates}

    # 筛选差量中 NEW / MODIFIED 的文档
    diff_path = rdir / "diff_report.json"
    delta_doc_ids: set[str] = set()
    if diff_path.is_file():
        diff_raw = json.loads(diff_path.read_text(encoding="utf-8"))
        for d in diff_raw.get("docs") or []:
            if d.get("bucket") in {"NEW", "MODIFIED"}:
                delta_doc_ids.add(str(d["doc_id"]))
    else:
        delta_doc_ids = set(candidates_by_id.keys())

    validation = validate_three_axis_proposal(
        proposal,
        ledger_db_path=ledger_path,
        candidates_by_doc_id=candidates_by_id,
        config_dir=config_dir,
    )

    work_patch_by_doc = {p.doc_id: p for p in proposal.work_source_patches}
    time_patch_by_doc = {p.doc_id: p for p in proposal.timeline_patches}
    touched_doc_ids = sorted(
        delta_doc_ids | set(work_patch_by_doc.keys()) | set(time_patch_by_doc.keys())
    )

    diff_preview = {
        "workspace_dir": str(wdir),
        "ledger_path": str(ledger_path),
        "index_p1_path": str(index_path),
        "config_dir": str(Path(config_dir).resolve()) if config_dir else None,
        "staged_doc_ids": touched_doc_ids,
        "entities_to_upsert": [e.entity_id for e in proposal.entities],
        "aliases_to_upsert": len(proposal.entity_aliases)
        + sum(len(e.aliases) for e in proposal.entities),
        "equivalences_to_patch": [g.group_id for g in proposal.entity_equivalences],
        "glossary_terms_to_patch": [t.term_id for t in proposal.glossary_terms],
        "timeline_refs_to_upsert": [
            tp.doc_id
            for tp in proposal.timeline_patches
            if tp.story_year_min is not None or tp.timeline_ref_id or tp.chronicle_summary_cn
        ],
        "retcon_links_to_upsert": [r.retcon_id for r in proposal.all_retcon_links()],
        "media_anchors_to_patch": [m.source_archive for m in proposal.media_anchors],
    }

    if not approve:
        return {
            "approved": False,
            "dry_run": True,
            "validation": validation,
            "diff_preview": diff_preview,
        }

    if not validation["ok"]:
        raise ValueError(
            "三轴提案未通过确定性校验，拒绝落盘: " + "; ".join(validation["errors"])
        )

    # 1) 前向原子备份（先备份，再写入）
    files_to_backup = [ledger_path, index_path]
    cdir = Path(config_dir).resolve() if config_dir else None
    if cdir is not None:
        for fname in (
            "entity_equivalences.yaml",
            "gfl_glossary.yaml",
            "jieba_gfl_dict.txt",
            "known_retcons.yaml",
            "media_manual_anchors.yaml",
        ):
            files_to_backup.append(cdir / fname)
    broot = Path(backups_root) if backups_root else (rdir / "backups")
    backup_dir = _backup_files(files_to_backup, broot)

    # 2) 将三轴补丁合并到待落盘 IngestMutation（含新建/更新候选 + 既有文档 patch_doc）
    mutations_to_apply: list[IngestMutation] = []
    for doc_id in touched_doc_ids:
        wp = work_patch_by_doc.get(doc_id)
        tp = time_patch_by_doc.get(doc_id)

        if doc_id in candidates_by_id:
            data = candidates_by_id[doc_id].model_dump(mode="python")
            meta = dict(data.get("meta") or {})
            assertions = list(data.get("tag_assertions") or [])

            if wp is not None:
                if wp.work is not None:
                    data["work"] = wp.work
                if wp.doc_type is not None:
                    data["doc_type"] = wp.doc_type
                if wp.canon_tier is not None:
                    data["canon_tier"] = wp.canon_tier
                if wp.title_cn is not None:
                    data["title_cn"] = wp.title_cn
                if wp.category is not None:
                    meta["category"] = wp.category
                if wp.display_order is not None:
                    meta["display_order"] = wp.display_order
                    meta["order"] = wp.display_order
                if wp.canonical_cluster_id is not None:
                    meta["canonical_cluster_id"] = wp.canonical_cluster_id
                assertions.extend(a.model_dump(mode="python") for a in wp.tag_assertions)

            if tp is not None:
                if tp.story_year_min is not None:
                    data["story_year_min"] = tp.story_year_min
                if tp.story_year_max is not None:
                    data["story_year_max"] = tp.story_year_max
                if tp.year_evidence:
                    meta["year_evidence"] = tp.year_evidence
                if tp.prev_doc_id:
                    meta["prev_doc_id"] = tp.prev_doc_id
                if tp.next_doc_id:
                    meta["next_doc_id"] = tp.next_doc_id
                if tp.chronicle_summary_cn:
                    meta["chronicle_summary_cn"] = tp.chronicle_summary_cn

            data["meta"] = meta
            data["tag_assertions"] = assertions
            data["space_id"] = space_id
            mutations_to_apply.append(IngestMutation.model_validate(data))
        else:
            # 仅针对底账已有文档的三轴元数据 patch_doc
            patch_meta: dict[str, Any] = {}
            patch_assertions: list[IngestTagAssertion] = []
            patch_kwargs: dict[str, Any] = {
                "op": "patch_doc",
                "doc_id": doc_id,
                "space_id": space_id,
                "validation_mode": "strict" if space_id == "official_canon" else "flexible",
            }
            if wp is not None:
                if wp.work is not None:
                    patch_kwargs["work"] = wp.work
                if wp.doc_type is not None:
                    patch_kwargs["doc_type"] = wp.doc_type
                if wp.canon_tier is not None:
                    patch_kwargs["canon_tier"] = wp.canon_tier
                if wp.title_cn is not None:
                    patch_kwargs["title_cn"] = wp.title_cn
                if wp.category is not None:
                    patch_meta["category"] = wp.category
                if wp.display_order is not None:
                    patch_meta["display_order"] = wp.display_order
                    patch_meta["order"] = wp.display_order
                if wp.canonical_cluster_id is not None:
                    patch_meta["canonical_cluster_id"] = wp.canonical_cluster_id
                patch_assertions.extend(wp.tag_assertions)
            if tp is not None:
                if tp.story_year_min is not None:
                    patch_kwargs["story_year_min"] = tp.story_year_min
                if tp.story_year_max is not None:
                    patch_kwargs["story_year_max"] = tp.story_year_max
                if tp.year_evidence:
                    patch_meta["year_evidence"] = tp.year_evidence
                if tp.prev_doc_id:
                    patch_meta["prev_doc_id"] = tp.prev_doc_id
                if tp.next_doc_id:
                    patch_meta["next_doc_id"] = tp.next_doc_id
                if tp.chronicle_summary_cn:
                    patch_meta["chronicle_summary_cn"] = tp.chronicle_summary_cn
            patch_kwargs["meta"] = patch_meta
            patch_kwargs["tag_assertions"] = patch_assertions
            mutations_to_apply.append(IngestMutation.model_validate(patch_kwargs))

    # 3) 先确保 workspace ledger 存在，再写入 entities / aliases / timeline_refs / retcon_links
    wdir.mkdir(parents=True, exist_ok=True)
    lconn = init_ledger_db(ledger_path)
    entities_written = 0
    aliases_written = 0
    timeline_written = 0
    retcons_written = 0
    try:
        for ent in proposal.entities:
            lconn.execute(
                """
                INSERT INTO entities (
                    entity_id, category, canonical_name_cn, names_json,
                    attributes_json, merged_into_entity_id
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(entity_id) DO UPDATE SET
                    category = excluded.category,
                    canonical_name_cn = excluded.canonical_name_cn,
                    names_json = excluded.names_json,
                    attributes_json = excluded.attributes_json,
                    merged_into_entity_id = excluded.merged_into_entity_id
                """,
                (
                    ent.entity_id,
                    ent.category,
                    ent.canonical_name_cn,
                    json.dumps(ent.names, ensure_ascii=False),
                    json.dumps(ent.attributes, ensure_ascii=False),
                    ent.merged_into_entity_id,
                ),
            )
            entities_written += 1
            for al in ent.aliases:
                lconn.execute(
                    """
                    INSERT OR IGNORE INTO entity_aliases (
                        alias_text, lang, entity_id, source, attested_count
                    ) VALUES (?, ?, ?, ?, 1)
                    """,
                    (al.strip(), ent.lang, ent.entity_id, "three_axis_llm"),
                )
                aliases_written += 1

        for ap in proposal.entity_aliases:
            lconn.execute(
                """
                INSERT OR IGNORE INTO entity_aliases (
                    alias_text, lang, entity_id, source, attested_count
                ) VALUES (?, ?, ?, ?, 1)
                """,
                (ap.alias_text.strip(), ap.lang, ap.entity_id, ap.source),
            )
            aliases_written += 1

        for tp in proposal.timeline_patches:
            if tp.story_year_min is None and not tp.timeline_ref_id and not tp.chronicle_summary_cn:
                continue
            ref_id = tp.timeline_ref_id or f"tl:three_axis:{tp.doc_id}"
            title = tp.timeline_title or tp.doc_id
            lconn.execute(
                """
                INSERT INTO timeline_refs (
                    ref_id, ref_source, event_type, title,
                    start_time, end_time, start_year, end_year,
                    time_precision, precision_status, description,
                    linked_doc_ids_json, index_in_rag
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(ref_id) DO UPDATE SET
                    title = excluded.title,
                    start_year = excluded.start_year,
                    end_year = excluded.end_year,
                    precision_status = excluded.precision_status,
                    description = excluded.description,
                    linked_doc_ids_json = excluded.linked_doc_ids_json
                """,
                (
                    ref_id,
                    "three_axis_llm",
                    tp.event_type,
                    title,
                    str(tp.story_year_min) if tp.story_year_min is not None else None,
                    str(tp.story_year_max) if tp.story_year_max is not None else None,
                    tp.story_year_min,
                    tp.story_year_max or tp.story_year_min,
                    "year" if tp.story_year_min is not None else None,
                    tp.precision_status,
                    tp.chronicle_summary_cn or tp.year_evidence,
                    json.dumps([tp.doc_id], ensure_ascii=False),
                ),
            )
            timeline_written += 1

        for rl in proposal.all_retcon_links():
            meta_obj = {
                "keywords": rl.keywords,
                "related_new_record_ids": rl.related_new_record_ids,
                "anchor_resolution_status": (
                    "pending_resolution"
                    if ":pending_ocr" in rl.old_record_id or ":pending_ocr" in rl.new_record_id
                    else "resolved"
                ),
            }
            lconn.execute(
                """
                INSERT OR REPLACE INTO retcon_links (
                    retcon_id, topic, old_record_id, new_record_id,
                    old_canon_tier, new_canon_tier, summary, status, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rl.retcon_id,
                    rl.topic,
                    rl.old_record_id,
                    rl.new_record_id,
                    rl.old_canon_tier,
                    rl.new_canon_tier,
                    rl.summary,
                    rl.status,
                    json.dumps(meta_obj, ensure_ascii=False),
                ),
            )
            retcons_written += 1

        if entities_written or aliases_written or timeline_written or retcons_written:
            append_changelog(lconn, "three_axis", proposal.run_id or "manual", "upsert")
        lconn.commit()
    finally:
        lconn.close()

    # 若存在独立 extra_tag_assertions，挂入对应文档 patch_doc（或已有 mutation）
    extra_by_doc: dict[str, list[IngestTagAssertion]] = defaultdict(list)
    for ta in proposal.extra_tag_assertions:
        if ta.target_table == "documents" and ta.target_id:
            extra_by_doc[ta.target_id].append(ta)
    if extra_by_doc:
        mut_idx = {m.doc_id: i for i, m in enumerate(mutations_to_apply)}
        for did, ta_list in extra_by_doc.items():
            if did in mut_idx:
                m_cur = mutations_to_apply[mut_idx[did]]
                m_data = m_cur.model_dump(mode="python")
                m_data["tag_assertions"] = [
                    *list(m_data.get("tag_assertions") or []),
                    *[a.model_dump(mode="python") for a in ta_list],
                ]
                mutations_to_apply[mut_idx[did]] = IngestMutation.model_validate(m_data)
            else:
                mutations_to_apply.append(
                    IngestMutation(
                        op="patch_doc",
                        doc_id=did,
                        space_id=space_id,
                        validation_mode="strict" if space_id == "official_canon" else "flexible",
                        tag_assertions=ta_list,
                    )
                )

    # 4) 幂等更新 config 词表（先更新 jieba，以便后续 P1 投影即刻生效）
    config_stats: dict[str, int] = {
        "entity_equivalences": 0,
        "gfl_glossary": 0,
        "jieba_words": 0,
        "known_retcons": 0,
        "media_manual_anchors": 0,
    }
    jieba_path: Path | None = None
    tag_registry_path: Path | None = None
    if cdir is not None:
        jieba_path = cdir / "jieba_gfl_dict.txt"
        tag_registry_path = cdir / "tag_registry.yaml"

        config_stats["entity_equivalences"] = _patch_yaml_list_idempotent(
            cdir / "entity_equivalences.yaml",
            list_key="groups",
            id_field="group_id",
            count_key="group_count",
            new_items=[g.model_dump(mode="json") for g in proposal.entity_equivalences],
            default_header={"schema_version": "1.0", "read_only_overlay": True},
        )
        config_stats["gfl_glossary"] = _patch_yaml_list_idempotent(
            cdir / "gfl_glossary.yaml",
            list_key="terms",
            id_field="term_id",
            count_key="term_count",
            new_items=[
                {
                    "term_id": t.term_id,
                    "canonical_cn": t.canonical_cn,
                    "category": t.category,
                    "aliases": t.aliases,
                    "summary_cn": t.summary_cn,
                    "sources": t.sources,
                }
                for t in proposal.glossary_terms
            ],
            default_header={"schema_version": "1.0", "read_only": True},
        )
        jieba_entries: list[tuple[str, int, str]] = []
        for t in proposal.glossary_terms:
            if t.add_to_jieba:
                jieba_entries.append((t.canonical_cn, t.jieba_freq, t.jieba_pos))
                for al in t.aliases:
                    if len(al.strip()) >= 2:
                        jieba_entries.append((al.strip(), t.jieba_freq, t.jieba_pos))
        for w in proposal.jieba_extra_words:
            if w.strip():
                jieba_entries.append((w.strip(), 500, "nz"))
        config_stats["jieba_words"] = _append_jieba_words_idempotent(jieba_path, jieba_entries)

        config_stats["known_retcons"] = _patch_yaml_list_idempotent(
            cdir / "known_retcons.yaml",
            list_key="entries",
            id_field="retcon_id",
            new_items=[r.model_dump(mode="json") for r in proposal.all_retcon_links()],
            default_header={"schema_version": "1.0"},
        )
        config_stats["media_manual_anchors"] = _patch_yaml_list_idempotent(
            cdir / "media_manual_anchors.yaml",
            list_key="anchors",
            id_field="source_archive",
            new_items=[m.model_dump(mode="json") for m in proposal.media_anchors],
            default_header={"schema_version": "1.0"},
        )

    # 5) 执行工作态 ledger + index_p1 增量合入
    manifest = apply_ledger_and_p1_delta(
        wdir,
        mutations_to_apply,
        space_id=space_id,
        jieba_dict_path=jieba_path if (jieba_path and jieba_path.exists()) else None,
        tag_registry_path=(
            tag_registry_path if (tag_registry_path and tag_registry_path.exists()) else None
        ),
        index_p1_path=index_path,
        force=False,
    )

    # 写回 canonical_cluster_id（若补丁指定）
    cluster_patches = [
        (wp.canonical_cluster_id, wp.doc_id)
        for wp in proposal.work_source_patches
        if wp.canonical_cluster_id is not None
    ]
    if cluster_patches:
        with contextlib.closing(sqlite3.connect(str(ledger_path))) as lconn2:
            lconn2.executemany(
                "UPDATE documents SET canonical_cluster_id = ? WHERE doc_id = ?",
                cluster_patches,
            )
            lconn2.commit()

    # 6) 输出标准 delta_manifest.json 供阶段 2B-2 M3 / Colab 衔接
    manifest_payload = {
        "schema_version": "1.0",
        "generated_at": utc_now_iso(),
        "run_id": proposal.run_id,
        "workspace_dir": str(wdir),
        "ledger_path": str(ledger_path),
        "index_p1_path": str(index_path),
        "backup_dir": str(backup_dir),
        "delta": manifest.model_dump(mode="json"),
        "three_axis_applied": {
            "entities_written": entities_written,
            "aliases_written": aliases_written,
            "timeline_written": timeline_written,
            "retcons_written": retcons_written,
            "config_stats": config_stats,
        },
        "validation_warnings": validation["warnings"],
    }
    manifest_path = rdir / "delta_manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(manifest_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {
        "approved": True,
        "dry_run": False,
        "backup_dir": str(backup_dir),
        "delta_manifest_path": str(manifest_path),
        "delta": manifest.model_dump(mode="json"),
        "three_axis_applied": manifest_payload["three_axis_applied"],
        "validation": validation,
    }
