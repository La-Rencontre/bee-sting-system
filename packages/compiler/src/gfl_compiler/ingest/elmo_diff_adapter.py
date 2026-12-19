"""WO-13 艾莫号图书馆严格差量审计器：只读对照 ledger.db，四桶分类 + 异常门禁 + 人工审批单。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from gfl_compiler.db.sqlite_store import (
    WarningLogger,
    extract_first_json,
    init_staging_db,
    utc_now_iso,
)
from gfl_compiler.extractors.elmo_scripts import (
    PRIMARY_SLOT_ORDER,
    SLOT_LANGS,
    _lang_iso,
    _load_book_payload,
    _load_confirmed_year_hints,
    _load_tw_overrides,
    _normalize_alias_key,
    _slugify,
)
from gfl_compiler.ingest.adapters import _is_hidden, _iter_json_items
from gfl_compiler.ingest.schema import IngestMutation, IngestSection, IngestUnit
from gfl_compiler.media_packager import APPROVED_FULL_DIRS, IMAGE_EXTS

Bucket = Literal["NEW", "MODIFIED", "REMOVED", "UNCHANGED"]

_NOISE_STEMS = frozenset({"manifest", "index", "timeline", "lib", "lib_nc", "lib_rc", "package"})
_CHARS_PER_CHUNK = 800
_DROP_RATIO = 0.7
_SPEAKER_OLD_MIN = 0.3
_LEGACY_SOURCES = {"elmolibrary": "elmo_lib"}


class ElmoDocDiff(BaseModel):
    """单文档差量审计结果。"""

    doc_id: str
    bucket: Bucket
    title_cn: str = ""
    old_units: int = 0
    new_units: int = 0
    old_chars: int = 0
    new_chars: int = 0
    est_chunks: int = 0
    content_hash: str = ""
    anomalies: list[str] = Field(default_factory=list)
    requires_manual_override: bool = False
    note: str = ""
    mutation: IngestMutation | None = None


class ElmoDiffReport(BaseModel):
    """差量审计总报告。"""

    source_name: str = "elmolibrary"
    docs: list[ElmoDocDiff] = Field(default_factory=list)

    def by_bucket(self, bucket: Bucket) -> list[ElmoDocDiff]:
        return [d for d in self.docs if d.bucket == bucket]

    @property
    def counts(self) -> dict[str, int]:
        out = {"NEW": 0, "MODIFIED": 0, "REMOVED": 0, "UNCHANGED": 0}
        for d in self.docs:
            out[d.bucket] += 1
        return out

    @property
    def blocked(self) -> list[ElmoDocDiff]:
        return [d for d in self.docs if d.requires_manual_override]


def _open_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{Path(path).resolve().as_posix()}?mode=ro", uri=True)


def _content_hash(title: str, pairs: list[tuple[str, str]]) -> str:
    h = hashlib.sha256()
    h.update(title.strip().encode("utf-8"))
    for speaker, text in pairs:
        h.update(b"\x1f")
        h.update(speaker.strip().encode("utf-8"))
        h.update(b"\x1e")
        h.update(text.strip().encode("utf-8"))
    return h.hexdigest()


def _candidate_pairs(mut: IngestMutation) -> list[tuple[str, str]]:
    secs = sorted(mut.sections, key=lambda s: s.section_order)
    return [
        ((u.speaker_raw or ""), u.text_primary)
        for s in secs
        for u in s.units
        if u.text_primary.strip()
    ]


def _ledger_doc_state(
    conn: sqlite3.Connection, doc_id: str
) -> tuple[str, str, list[tuple[str, str]]] | None:
    row = conn.execute(
        "SELECT title_cn, doc_type FROM documents WHERE doc_id = ?", (doc_id,)
    ).fetchone()
    if row is None:
        return None
    units = conn.execute(
        "SELECT COALESCE(speaker_raw, ''), text_primary FROM raw_units "
        "WHERE doc_id = ? AND status = 'active' AND TRIM(text_primary) != '' "
        "ORDER BY section_id, unit_order",
        (doc_id,),
    ).fetchall()
    return str(row[0]), str(row[1]), [(str(s), str(t)) for s, t in units]


def _speaker_ratio(pairs: list[tuple[str, str]]) -> float:
    if not pairs:
        return 0.0
    return sum(1 for s, _ in pairs if s.strip()) / len(pairs)


def diff_elmo_candidates(
    ledger_db_path: Path,
    candidates: list[IngestMutation],
    *,
    source_name: str = "elmolibrary",
    known_doc_ids: set[str] | None = None,
) -> ElmoDiffReport:
    """纯函数式只读审计：把上游候选分入 NEW / MODIFIED / REMOVED / UNCHANGED 四桶。

    ``known_doc_ids``：除 ``external_id_map`` 同来源集合外，额外纳入“消失检测”范围的主库 doc_id。
    """
    docs: list[ElmoDocDiff] = []
    seen: set[str] = set()

    with contextlib.closing(_open_ro(ledger_db_path)) as conn:
        for mut in candidates:
            if mut.op != "upsert_doc" or mut.doc_id in seen:
                continue
            seen.add(mut.doc_id)
            pairs = _candidate_pairs(mut)
            title = (mut.title_cn or "").strip()
            new_chars = sum(len(t) for _, t in pairs)
            new_units = len(pairs)
            chash = _content_hash(title, pairs)
            anomalies: list[str] = []
            if not pairs or not title:
                anomalies.append("empty_content")

            state = _ledger_doc_state(conn, mut.doc_id)
            if state is None:
                bucket: Bucket = "NEW"
                old_units = old_chars = 0
            else:
                old_title, old_type, old_pairs = state
                old_units = len(old_pairs)
                old_chars = sum(len(t) for _, t in old_pairs)
                if _content_hash(old_title, old_pairs) == chash:
                    bucket = "UNCHANGED"
                else:
                    bucket = "MODIFIED"
                    if old_units and (
                        new_chars < old_chars * _DROP_RATIO or new_units < old_units * _DROP_RATIO
                    ):
                        anomalies.append("suspected_truncation")
                    if (
                        old_type == "script"
                        and _speaker_ratio(old_pairs) >= _SPEAKER_OLD_MIN
                        and _speaker_ratio(pairs) == 0.0
                    ):
                        anomalies.append("speaker_structure_lost")

            if bucket == "UNCHANGED":
                anomalies = []
            docs.append(
                ElmoDocDiff(
                    doc_id=mut.doc_id,
                    bucket=bucket,
                    title_cn=title,
                    old_units=old_units,
                    new_units=new_units,
                    old_chars=old_chars,
                    new_chars=new_chars,
                    est_chunks=(new_chars // _CHARS_PER_CHUNK + 1) if new_chars else 0,
                    content_hash=chash,
                    anomalies=anomalies,
                    requires_manual_override=bool(anomalies),
                    mutation=mut,
                )
            )

        # 消失检测：只标红，绝不生成删除提案
        ext_sources = {source_name}
        if source_name in _LEGACY_SOURCES:
            ext_sources.add(_LEGACY_SOURCES[source_name])
        ph = ",".join("?" for _ in ext_sources)
        mapped = {
            str(r[0])
            for r in conn.execute(
                f"SELECT internal_id FROM external_id_map "
                f"WHERE internal_table = 'documents' AND external_source IN ({ph})",
                tuple(ext_sources),
            ).fetchall()
        }
        scope = mapped | set(known_doc_ids or ())
        for doc_id in sorted(scope - seen):
            row = conn.execute(
                "SELECT title_cn, status FROM documents WHERE doc_id = ?", (doc_id,)
            ).fetchone()
            if row is None or str(row[1]) != "active":
                continue
            cnt = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(LENGTH(text_primary)), 0) FROM raw_units "
                "WHERE doc_id = ? AND status = 'active'",
                (doc_id,),
            ).fetchone()
            docs.append(
                ElmoDocDiff(
                    doc_id=doc_id,
                    bucket="REMOVED",
                    title_cn=str(row[0]),
                    old_units=int(cnt[0]),
                    old_chars=int(cnt[1]),
                    anomalies=["upstream_removed_manual_review"],
                    requires_manual_override=True,
                    note="上游快照中已消失；严禁自动删除，仅供人工裁决。",
                )
            )

    return ElmoDiffReport(source_name=source_name, docs=docs)


def load_elmo_snapshot_candidates(snapshot_dir: Path) -> list[IngestMutation]:
    """读取标准化 Elmo 增量目录/JSON 快照（.json/.jsonl），过滤噪声与非正文条目。"""
    snapshot_dir = Path(snapshot_dir)
    if snapshot_dir.is_file():
        files = [(snapshot_dir, snapshot_dir.parent)]
    elif snapshot_dir.is_dir():
        files = [
            (p, snapshot_dir)
            for p in sorted(
                snapshot_dir.rglob("*"), key=lambda p: p.relative_to(snapshot_dir).as_posix()
            )
            if p.is_file()
            and p.suffix.lower() in (".json", ".jsonl")
            and not _is_hidden(p, snapshot_dir)
            and p.stem.lower() not in _NOISE_STEMS
            and not p.name.lower().endswith(".min.json")
        ]
    else:
        raise FileNotFoundError(f"快照目录不存在: {snapshot_dir}")

    out: list[IngestMutation] = []
    for fpath, _root in files:
        text = fpath.read_text(encoding="utf-8-sig")
        raw_items: list[dict[str, Any]] = []
        if fpath.suffix.lower() == ".jsonl":
            for ln in text.splitlines():
                if ln.strip():
                    raw_items.extend(_iter_json_items(json.loads(ln)))
        elif text.strip():
            raw_items.extend(_iter_json_items(json.loads(text)))
        for item in raw_items:
            if not item.get("doc_id"):
                continue
            if not (item.get("sections") or item.get("units") or item.get("text")):
                continue
            data = dict(item)
            data.setdefault("op", "upsert_doc")
            data.setdefault("space_id", "official_canon")
            data.setdefault("validation_mode", "flexible")
            data.setdefault("source_path", str(fpath.resolve()))
            out.append(IngestMutation.model_validate(data))
    return out


def write_elmo_review_report(report: ElmoDiffReport, out_path: Path) -> Path:
    """输出人类可读的 review_report.md。"""
    c = report.counts
    lines = [
        f"# 艾莫号图书馆差量审阅报告（来源：{report.source_name}）",
        "",
        "## 总览",
        "",
        f"- NEW：{c['NEW']}",
        f"- MODIFIED：{c['MODIFIED']}",
        f"- REMOVED（仅人工复核，不自动删除）：{c['REMOVED']}",
        f"- UNCHANGED：{c['UNCHANGED']}",
        f"- 阻断/需人工覆盖：{len(report.blocked)}",
        "",
    ]
    for bucket in ("NEW", "MODIFIED", "REMOVED"):
        items = report.by_bucket(bucket)  # type: ignore[arg-type]
        lines.append(f"## {bucket}（{len(items)}）")
        lines.append("")
        if not items:
            lines.append("_无_")
            lines.append("")
            continue
        for d in items:
            lines.append(f"### `{d.doc_id}` {d.title_cn}")
            lines.append(f"- 单元数：{d.old_units} -> {d.new_units}")
            lines.append(f"- 字数：{d.old_chars} -> {d.new_chars}")
            lines.append(f"- 预估切片数：{d.est_chunks}")
            if d.note:
                lines.append(f"- 备注：{d.note}")
            if d.anomalies:
                lines.append(f"- 告警：{', '.join(d.anomalies)}")
            lines.append("")
    lines.append("## 阻断告警明细")
    lines.append("")
    if report.blocked:
        for d in report.blocked:
            lines.append(f"- `{d.doc_id}` [{d.bucket}] {', '.join(d.anomalies)}（需人工覆盖）")
    else:
        lines.append("_无_")
    lines.append("")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


def stage_elmo_diff_proposals(staging_db_path: Path, report: ElmoDiffReport) -> dict[str, int]:
    """按单文档粒度把 NEW / MODIFIED / REMOVED(复核) 写入 staging.db，状态固定 pending。"""
    stats = {"inserted": 0, "duplicate_ignored": 0, "flagged": 0}
    conn = init_staging_db(Path(staging_db_path))
    try:
        for d in report.docs:
            if d.bucket == "UNCHANGED":
                continue
            if d.bucket == "REMOVED":
                op_type = "ELMO_REVIEW_UPSTREAM_REMOVED"
                payload: dict[str, Any] = {"doc_id": d.doc_id, "title_cn": d.title_cn}
                rationale = f"[{report.source_name}] 上游快照消失，仅人工复核，禁止自动删除"
            else:
                if d.mutation is None:
                    continue
                op_type = f"ELMO_{d.bucket}_DOC"
                payload = {"mutation": d.mutation.model_dump(mode="json")}
                rationale = f"[{report.source_name}] 差量审计 {d.bucket}：{d.title_cn}"
            key = f"elmo:{report.source_name}:{d.bucket}:{d.doc_id}:{d.content_hash or 'na'}"
            audit = {
                "bucket": d.bucket,
                "old_units": d.old_units,
                "new_units": d.new_units,
                "old_chars": d.old_chars,
                "new_chars": d.new_chars,
                "est_chunks": d.est_chunks,
                "anomalies": d.anomalies,
                "requires_manual_override": d.requires_manual_override,
            }
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO mutation_proposals (
                    idempotency_key, op_type, target_store, payload_json,
                    rationale, audit_diff_json, review_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    key,
                    op_type,
                    "official_canon",
                    json.dumps(payload, ensure_ascii=False),
                    rationale,
                    json.dumps(audit, ensure_ascii=False),
                    utc_now_iso(),
                ),
            )
            if cur.rowcount:
                stats["inserted"] += 1
                if d.requires_manual_override:
                    stats["flagged"] += 1
            else:
                stats["duplicate_ignored"] += 1
        conn.commit()
    finally:
        conn.close()
    return stats


_NUMERIC_SHARD_RE = re.compile(r"(\d+)")
_BRACKET_TERM_RE = re.compile(r"[「『《【]([^「」『』《》【】\s]{2,18})[」』》】]")
_LATIN_ACRONYM_RE = re.compile(r"\b([A-Z][A-Z0-9.\-]{2,15})\b")
_GENERIC_SPEAKER_NOISE = frozenset(
    {
        "?",
        "??",
        "???",
        "？",
        "？？",
        "？？？",
        "...",
        "……",
        "系统",
        "旁白",
        "广播",
        "通讯",
        "通信",
        "声音",
        "神秘声音",
        "未知",
        "士兵",
        "路人",
        "群众",
        "众人",
        "npc",
        "system",
        "narrator",
        "unknown",
    }
)
_GENERIC_ACRONYM_NOISE = frozenset(
    {
        "THE",
        "AND",
        "FOR",
        "NOT",
        "YOU",
        "ARE",
        "THIS",
        "THAT",
        "WITH",
        "FROM",
        "HTTP",
        "HTTPS",
        "HTML",
        "JSON",
        "UTF",
        "NULL",
        "TRUE",
        "FALSE",
    }
)


def _natural_rel_key(path: Path, root: Path) -> tuple[Any, ...]:
    rel = path.relative_to(root).as_posix()
    parts = _NUMERIC_SHARD_RE.split(rel)
    return tuple(int(p) if p.isdigit() else p.lower() for p in parts)


def _is_ignored_scan_path(path: Path, root: Path) -> bool:
    if _is_hidden(path, root):
        return True
    rel_parts = [p.lower() for p in path.relative_to(root).parts]
    return "node_modules" in rel_parts or "__pycache__" in rel_parts


def discover_elmo_sources(elmo_data_dir: Path) -> dict[str, Any]:
    """动态发现新版本 ElmoLibrary/site/data 下的全部目录、剧本、语音分片、时间线与媒体目录。

    消除对固定文件名白名单（如 lib.js/lib_nc.js/lib_rc.js）与 100 分片上限的硬编码依赖。
    """
    data_root = Path(elmo_data_dir).resolve()
    if not data_root.is_dir():
        raise FileNotFoundError(f"ElmoLibrary data 目录不存在: {data_root}")

    lib_catalogs: list[str] = []
    book_files: list[str] = []
    book_part_dirs: list[str] = []
    dolls_files: list[str] = []
    voice_files: list[str] = []
    g1v_shards: list[str] = []
    nc_voice_shards: list[str] = []
    timeline_files: list[str] = []
    glossary_files: list[str] = []
    gallery_files: list[str] = []

    all_files = sorted(
        (
            p
            for p in data_root.rglob("*")
            if p.is_file() and not _is_ignored_scan_path(p, data_root)
        ),
        key=lambda p: _natural_rel_key(p, data_root),
    )

    for fp in all_files:
        rel = fp.relative_to(data_root).as_posix()
        rel_l = rel.lower()
        name_l = fp.name.lower()
        stem_l = fp.stem.lower()
        suffix_l = fp.suffix.lower()

        if suffix_l == ".js" and (name_l == "lib.js" or name_l.startswith("lib_")):
            lib_catalogs.append(rel)
            continue

        if rel_l.startswith("b/") and suffix_l == ".js":
            rel_parts = fp.relative_to(data_root).parts
            if len(rel_parts) == 2:
                book_files.append(rel)
            continue

        if re.fullmatch(r"g1v/b\d+\.json", rel_l):
            g1v_shards.append(rel)
            voice_files.append(rel)
            continue

        if re.fullmatch(r"nc/p/s\d+\.json", rel_l):
            nc_voice_shards.append(rel)
            voice_files.append(rel)
            continue

        if suffix_l in {".js", ".json"}:
            if "voice" in stem_l:
                voice_files.append(rel)
            if "doll" in stem_l:
                dolls_files.append(rel)
            if "timeline" in stem_l:
                timeline_files.append(rel)
            if "glossary" in stem_l:
                glossary_files.append(rel)
            if "gallery" in stem_l:
                gallery_files.append(rel)

    b_dir = data_root / "b"
    if b_dir.is_dir():
        for child in sorted(b_dir.iterdir(), key=lambda p: p.name.lower()):
            if child.is_dir() and not _is_ignored_scan_path(child, data_root):
                book_part_dirs.append(child.relative_to(data_root).as_posix())

    # 动态发现媒体叶目录（若 data_root 位于 site/data，则扫描 site 根）
    site_root = data_root.parent if data_root.name.lower() == "data" else data_root
    approved_norm = {d.strip("/").lower() for d in APPROVED_FULL_DIRS}
    media_dir_counts: Counter[str] = Counter()
    for fp in site_root.rglob("*"):
        if not fp.is_file() or _is_ignored_scan_path(fp, site_root):
            continue
        if fp.suffix.lower() in IMAGE_EXTS:
            rel_dir = fp.parent.relative_to(site_root).as_posix()
            prefixed = (
                f"site/{rel_dir}"
                if site_root.name.lower() == "site" and rel_dir != "."
                else rel_dir
            )
            media_dir_counts[prefixed] += 1

    all_media_dirs = sorted(media_dir_counts.keys())
    new_media_dirs = [
        {"dir": d, "image_count": media_dir_counts[d]}
        for d in all_media_dirs
        if d.strip("/").lower() not in approved_norm
    ]

    return {
        "elmo_data_dir": str(data_root),
        "lib_catalogs": lib_catalogs,
        "book_files_count": len(book_files),
        "book_files": book_files,
        "book_part_dirs": book_part_dirs,
        "dolls_files": dolls_files,
        "voice_files": voice_files,
        "g1v_shard_count": len(g1v_shards),
        "nc_voice_shard_count": len(nc_voice_shards),
        "timeline_files": timeline_files,
        "glossary_files": glossary_files,
        "gallery_files": gallery_files,
        "all_media_dirs": all_media_dirs,
        "new_media_dirs": new_media_dirs,
    }


def _load_extra_timeline_year_hints(
    elmo_data_dir: Path, timeline_rels: list[str]
) -> dict[str, int]:
    hints = _load_confirmed_year_hints(elmo_data_dir)
    for rel in timeline_rels:
        if rel.lower() == "timeline.js":
            continue
        tp = elmo_data_dir / rel
        if not tp.is_file():
            continue
        try:
            raw = tp.read_text(encoding="utf-8")
            parsed = extract_first_json(raw)
        except Exception:
            continue
        if isinstance(parsed, list):
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                bid = item.get("b")
                yr = item.get("year")
                if (
                    bid
                    and item.get("status") == "confirmed"
                    and not item.get("approx", False)
                    and isinstance(yr, int)
                ):
                    hints[str(bid)] = yr
    return hints


def _load_unambiguous_aliases_from_ledger(ledger_db_path: Path | None) -> dict[str, str]:
    if ledger_db_path is None or not Path(ledger_db_path).exists():
        return {}
    by_key: dict[str, set[str]] = defaultdict(set)
    with contextlib.closing(_open_ro(Path(ledger_db_path))) as conn:
        for alias_text, entity_id in conn.execute(
            "SELECT ea.alias_text, COALESCE(e.merged_into_entity_id, ea.entity_id) "
            "FROM entity_aliases ea LEFT JOIN entities e ON e.entity_id = ea.entity_id"
        ).fetchall():
            k = _normalize_alias_key(str(alias_text or ""))
            if k:
                by_key[k].add(str(entity_id))
    return {k: next(iter(v)) for k, v in by_key.items() if len(v) == 1}


def _collect_orphan_gallery_items(
    elmo_data_dir: Path, gallery_rels: list[str]
) -> list[dict[str, Any]]:
    orphans: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rel in gallery_rels:
        gp = elmo_data_dir / rel
        if not gp.is_file():
            continue
        try:
            parsed = extract_first_json(gp.read_text(encoding="utf-8"))
        except Exception:
            continue
        items: list[dict[str, Any]] = []
        if isinstance(parsed, list):
            items = [x for x in parsed if isinstance(x, dict)]
        elif isinstance(parsed, dict):
            for v in parsed.values():
                if isinstance(v, list):
                    items.extend(x for x in v if isinstance(x, dict))
                elif isinstance(v, dict):
                    items.append(v)
        for it in items:
            uses = it.get("uses")
            if uses:
                continue
            src = str(
                it.get("file") or it.get("src") or it.get("path") or it.get("id") or ""
            ).strip()
            if not src or src in seen:
                continue
            seen.add(src)
            orphans.append(
                {
                    "source_file": rel,
                    "media_ref": src,
                    "title": str(it.get("title") or it.get("name") or "").strip(),
                    "work": str(it.get("g") or it.get("work") or "").strip(),
                }
            )
    return orphans


def _collect_discovered_dolls(elmo_data_dir: Path, dolls_rels: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for rel in dolls_rels:
        dp = elmo_data_dir / rel
        if not dp.is_file():
            continue
        try:
            parsed = extract_first_json(dp.read_text(encoding="utf-8"))
        except Exception:
            continue
        entries: list[dict[str, Any]] = []
        if isinstance(parsed, list):
            entries = [x for x in parsed if isinstance(x, dict)]
        elif isinstance(parsed, dict):
            for k, v in parsed.items():
                if isinstance(v, dict):
                    row = dict(v)
                    row.setdefault("_key", str(k))
                    entries.append(row)
        for row in entries:
            names: list[str] = []
            for key in ("name", "cn", "en", "jp", "ja", "ko", "t", "title", "_key"):
                val = row.get(key)
                if isinstance(val, str) and val.strip():
                    names.append(val.strip())
                elif isinstance(val, list):
                    for sub in val:
                        if isinstance(sub, str) and sub.strip():
                            names.append(sub.strip())
            if names:
                out.append({"source_file": rel, "names": list(dict.fromkeys(names))})
    return out


def load_raw_elmo_book_candidates(
    elmo_data_dir: Path,
    *,
    ledger_db_path: Path | None = None,
) -> tuple[list[IngestMutation], dict[str, Any]]:
    """直接扫描原始 ElmoLibrary/site/data 目录，产出标准化 IngestMutation 候选与辅助元数据。"""
    data_root = Path(elmo_data_dir).resolve()
    discovered = discover_elmo_sources(data_root)
    year_hints = _load_extra_timeline_year_hints(data_root, discovered["timeline_files"])
    alias_map = _load_unambiguous_aliases_from_ledger(ledger_db_path)

    books_meta: list[dict[str, Any]] = []
    seen_book_ids: set[str] = set()
    scan_warnings: list[str] = []

    for cat_rel in discovered["lib_catalogs"]:
        cat_path = data_root / cat_rel
        try:
            items = extract_first_json(cat_path.read_text(encoding="utf-8"))
        except Exception as exc:
            scan_warnings.append(f"解析目录 {cat_rel} 失败: {exc}")
            continue
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            bid = str(item["id"])
            if bid in seen_book_ids:
                continue
            seen_book_ids.add(bid)
            row = dict(item)
            row["_catalog_file"] = cat_rel
            books_meta.append(row)

    unlisted_books = [
        rel
        for rel in discovered["book_files"]
        if Path(rel).stem not in seen_book_ids
    ]

    wlog = WarningLogger()
    mutations: list[IngestMutation] = []

    for book_idx, meta in enumerate(books_meta):
        book_id = str(meta["id"])
        work = str(meta.get("g", "gfl1"))
        category = str(meta.get("c", "main"))
        doc_type = "confidential_file" if book_id == "rc-secret" else "script"
        book_slug = _slugify(book_id)
        doc_id = f"{work}:{category}:{book_slug}"
        book_path = data_root / "b" / f"{book_id}.js"

        try:
            book_data = _load_book_payload(data_root, book_id, wlog)
        except FileNotFoundError as exc:
            scan_warnings.append(str(exc))
            continue
        except Exception as exc:
            scan_warnings.append(f"读取剧本 {book_id} 失败: {exc}")
            continue

        tw_map = _load_tw_overrides(data_root, book_id)
        t_arr = book_data.get("t") or meta.get("t") or [book_id]
        title_dict = {
            SLOT_LANGS[i]: t_arr[i]
            for i in range(min(len(t_arr), 4))
            if isinstance(t_arr[i], str) and t_arr[i].strip()
        }
        title_cn = title_dict.get("cn") or title_dict.get("en") or book_id
        doc_lang_primary = "zh" if "cn" in title_dict else "en"
        year_hint = year_hints.get(book_id)

        sections: list[IngestSection] = []
        for ci, ch in enumerate(book_data.get("ch", [])):
            if not isinstance(ch, dict):
                continue
            ch_t = ch.get("t") or [f"Chapter {ci + 1}"]
            ch_titles = {
                SLOT_LANGS[i]: ch_t[i]
                for i in range(min(len(ch_t), 4))
                if isinstance(ch_t[i], str) and ch_t[i].strip()
            }
            ch_title_cn = ch_titles.get("cn") or ch_titles.get("en") or f"Chapter {ci + 1}"
            sec_id = f"{doc_id}:ch{ci:03d}"

            sp_table: list[list[str]] = ch.get("sp") or []
            tw_ch = tw_map.get(str(ci), {}) if isinstance(tw_map, dict) else {}
            units: list[IngestUnit] = []

            for li, row in enumerate(ch.get("l") or []):
                if not isinstance(row, list) or len(row) < 4:
                    continue
                sp_idx = row[0]
                flag = int(row[1]) if len(row) > 1 and row[1] is not None else 0
                speaker_raw: str | None = None
                entity_id: str | None = None
                if isinstance(sp_idx, int) and 0 <= sp_idx < len(sp_table):
                    sp_entry = sp_table[sp_idx]
                    if isinstance(sp_entry, list):
                        for s_slot in PRIMARY_SLOT_ORDER:
                            if s_slot < len(sp_entry) and (sp_entry[s_slot] or "").strip():
                                speaker_raw = str(sp_entry[s_slot]).strip()
                                break
                        for cand in sp_entry:
                            if isinstance(cand, str) and cand.strip():
                                eid = alias_map.get(_normalize_alias_key(cand))
                                if eid:
                                    entity_id = eid
                                    break

                if flag == 1:
                    unit_type = "choice"
                elif flag == 2:
                    unit_type = "battle"
                elif sp_idx == -1:
                    unit_type = "narration"
                else:
                    unit_type = "dialogue"

                slot_texts: dict[str, str] = {}
                for offset, lc in enumerate(SLOT_LANGS):
                    col = 2 + offset
                    if col < len(row) and isinstance(row[col], str) and row[col] != "":
                        slot_texts[lc] = row[col]
                if not slot_texts:
                    continue

                p_lc = next(
                    (SLOT_LANGS[s] for s in PRIMARY_SLOT_ORDER if SLOT_LANGS[s] in slot_texts),
                    next(iter(slot_texts.keys())),
                )
                text_primary = slot_texts[p_lc]
                translations = {lc: val for lc, val in slot_texts.items() if lc != p_lc}
                if isinstance(tw_ch, dict) and str(li) in tw_ch and tw_ch[str(li)]:
                    translations["tw"] = str(tw_ch[str(li)])

                units.append(
                    IngestUnit(
                        record_id=f"{work}:{category}:{book_slug}:ch{ci:03d}:u{li:05d}",
                        unit_order=li + 1,
                        unit_type=unit_type,
                        speaker_raw=speaker_raw,
                        entity_id=entity_id,
                        text_primary=text_primary,
                        lang_primary=_lang_iso(p_lc),
                        translations=translations,
                        story_year_hint=year_hint,
                        index_in_rag=1,
                    )
                )

            sections.append(
                IngestSection(
                    section_id=sec_id,
                    section_order=ci + 1,
                    section_title_cn=ch_title_cn,
                    units=units,
                )
            )

        doc_meta = {
            "elmo_book_id": book_id,
            "category": category,
            "order": meta.get("o"),
            "catalog_index": book_idx,
            "catalog_file": meta.get("_catalog_file"),
            "title_json": title_dict,
            "is_rc_secret": book_id == "rc-secret",
        }
        mutations.append(
            IngestMutation(
                op="upsert_doc",
                doc_id=doc_id,
                space_id="official_canon",
                validation_mode="strict",
                work=work,
                doc_type=doc_type,
                title_cn=title_cn,
                canon_tier=10,
                lang_primary=doc_lang_primary,
                story_year_min=year_hint,
                story_year_max=year_hint,
                sections=sections,
                source_path=str(book_path),
                meta=doc_meta,
            )
        )

    aux_meta = {
        "discovered_sources": discovered,
        "unlisted_book_files": unlisted_books,
        "orphan_gallery_items": _collect_orphan_gallery_items(
            data_root, discovered["gallery_files"]
        ),
        "discovered_dolls": _collect_discovered_dolls(data_root, discovered["dolls_files"]),
        "warnings": scan_warnings + [str(w.get("message") or "") for w in wlog.entries],
    }
    return mutations, aux_meta


def _load_known_glossary_and_jieba_terms(config_dir: Path | None) -> tuple[set[str], set[str]]:
    known_norm: set[str] = set()
    anchored_media: set[str] = set()
    if config_dir is None or not Path(config_dir).is_dir():
        return known_norm, anchored_media

    cdir = Path(config_dir)
    glossary_p = cdir / "gfl_glossary.yaml"
    if glossary_p.is_file():
        data = yaml.safe_load(glossary_p.read_text(encoding="utf-8")) or {}
        for item in data.get("terms") or []:
            if not isinstance(item, dict):
                continue
            for key in ("canonical_cn", "term_id"):
                val = str(item.get(key) or "").strip()
                if val:
                    known_norm.add(_normalize_alias_key(val))
            for al in item.get("aliases") or []:
                val = str(al or "").strip()
                if val:
                    known_norm.add(_normalize_alias_key(val))

    jieba_p = cdir / "jieba_gfl_dict.txt"
    if jieba_p.is_file():
        for ln in jieba_p.read_text(encoding="utf-8").splitlines():
            tok = ln.strip().split()[0] if ln.strip() else ""
            if tok:
                known_norm.add(_normalize_alias_key(tok))

    anchors_p = cdir / "media_manual_anchors.yaml"
    if anchors_p.is_file():
        data = yaml.safe_load(anchors_p.read_text(encoding="utf-8")) or {}
        for item in data.get("anchors") or []:
            if isinstance(item, dict) and item.get("source_archive"):
                anchored_media.add(str(item["source_archive"]).strip().lower())

    return known_norm, anchored_media


def analyze_three_axis_gaps(
    *,
    diff_report: ElmoDiffReport,
    ledger_db_path: Path,
    config_dir: Path | None = None,
    aux_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """基于差量报告与只读底账，自动产出结构化三轴元数据缺口清单（three_axis_gaps.json）。"""
    aux = aux_meta or {}
    known_terms, anchored_media = _load_known_glossary_and_jieba_terms(config_dir)

    existing_alias_keys: set[str] = set()
    entity_lookup: list[tuple[str, str, str, set[str]]] = []
    docs_with_year: set[str] = set()
    existing_media_refs: set[str] = set()

    with contextlib.closing(_open_ro(Path(ledger_db_path))) as conn:
        for (al,) in conn.execute("SELECT alias_text FROM entity_aliases").fetchall():
            k = _normalize_alias_key(str(al or ""))
            if k:
                existing_alias_keys.add(k)
        for eid, cname, cat in conn.execute(
            "SELECT entity_id, canonical_name_cn, category FROM entities "
            "WHERE merged_into_entity_id IS NULL"
        ).fetchall():
            ck = _normalize_alias_key(str(cname or ""))
            if ck:
                existing_alias_keys.add(ck)
            aliases_for_e = {
                _normalize_alias_key(str(r[0] or ""))
                for r in conn.execute(
                    "SELECT alias_text FROM entity_aliases WHERE entity_id = ?", (eid,)
                ).fetchall()
                if str(r[0] or "").strip()
            }
            if ck:
                aliases_for_e.add(ck)
            entity_lookup.append((str(eid), str(cname), str(cat), aliases_for_e))

        for (did,) in conn.execute(
            "SELECT DISTINCT target_id FROM tag_assertions "
            "WHERE target_table = 'documents' AND active = 1 "
            "AND tag_name IN ('core.story_year_min', 'core.story_year_max')"
        ).fetchall():
            docs_with_year.add(str(did))

        has_media = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_assets'"
            ).fetchone()
            is not None
        )
        if has_media:
            for sa, rp in conn.execute(
                "SELECT source_archive, relative_path FROM media_assets"
            ).fetchall():
                if sa:
                    existing_media_refs.add(str(sa).strip().lower())
                if rp:
                    existing_media_refs.add(str(rp).strip().lower())

    missing_year_docs: list[dict[str, Any]] = []
    speaker_counts: Counter[str] = Counter()
    speaker_works: dict[str, set[str]] = defaultdict(set)
    speaker_docs: dict[str, set[str]] = defaultdict(set)
    term_counts: Counter[str] = Counter()
    term_docs: dict[str, set[str]] = defaultdict(set)

    for item in diff_report.docs:
        if item.bucket not in {"NEW", "MODIFIED"} or item.mutation is None:
            continue
        mut = item.mutation
        work = str(mut.work or "cross_work")

        has_year = (
            mut.story_year_min is not None
            or mut.story_year_max is not None
            or mut.doc_id in docs_with_year
        )
        if not has_year:
            missing_year_docs.append(
                {
                    "doc_id": mut.doc_id,
                    "work": work,
                    "title_cn": mut.title_cn or "",
                    "doc_type": mut.doc_type or "",
                    "bucket": item.bucket,
                    "section_count": len(mut.sections),
                    "char_count": item.new_chars,
                }
            )

        for sec in mut.sections:
            for u in sec.units:
                sp = (u.speaker_raw or "").strip()
                if sp:
                    sp_norm = _normalize_alias_key(sp)
                    if (
                        sp_norm
                        and sp.lower() not in _GENERIC_SPEAKER_NOISE
                        and sp_norm not in _GENERIC_SPEAKER_NOISE
                        and not u.entity_id
                        and sp_norm not in existing_alias_keys
                    ):
                        speaker_counts[sp] += 1
                        speaker_works[sp].add(work)
                        speaker_docs[sp].add(mut.doc_id)

                txt = u.text_primary or ""
                for m in _BRACKET_TERM_RE.finditer(txt):
                    cand = m.group(1).strip()
                    cn = _normalize_alias_key(cand)
                    if cn and cn not in known_terms and cn not in existing_alias_keys:
                        term_counts[cand] += 1
                        term_docs[cand].add(mut.doc_id)
                for m in _LATIN_ACRONYM_RE.finditer(txt):
                    cand = m.group(1).strip()
                    if cand in _GENERIC_ACRONYM_NOISE:
                        continue
                    cn = _normalize_alias_key(cand)
                    if cn and cn not in known_terms and cn not in existing_alias_keys:
                        term_counts[cand] += 1
                        term_docs[cand].add(mut.doc_id)

    unbound_speakers = [
        {
            "speaker_raw": sp,
            "count": int(cnt),
            "works": sorted(speaker_works[sp]),
            "sample_doc_ids": sorted(speaker_docs[sp])[:5],
        }
        for sp, cnt in speaker_counts.most_common(100)
    ]

    # 疑似跨作同人候选：未绑定高频说话人或新 dolls 与现有实体名称存在子串/词干重叠
    cross_work_candidates: list[dict[str, Any]] = []
    seen_cw: set[tuple[str, str]] = set()

    def _probe_cross_work(name: str, works_hint: list[str]) -> None:
        nk = _normalize_alias_key(name)
        if len(nk) < 2:
            return
        for eid, cname, _cat, aset in entity_lookup:
            for ak in aset:
                if len(ak) < 2:
                    continue
                if nk == ak:
                    continue
                if (len(nk) >= 3 and nk in ak) or (len(ak) >= 3 and ak in nk):
                    pair = (name, eid)
                    if pair not in seen_cw:
                        seen_cw.add(pair)
                        cross_work_candidates.append(
                            {
                                "candidate_name": name,
                                "works": works_hint,
                                "matched_entity_id": eid,
                                "matched_canonical_cn": cname,
                                "match_reason": f"normalized_substring({nk}~{ak})",
                            }
                        )
                    break

    for sp_row in unbound_speakers[:50]:
        _probe_cross_work(sp_row["speaker_raw"], sp_row["works"])
    for doll in aux.get("discovered_dolls") or []:
        names = doll.get("names") or []
        if not names:
            continue
        if all(_normalize_alias_key(n) not in existing_alias_keys for n in names):
            for n in names[:2]:
                _probe_cross_work(n, [str(doll.get("source_file") or "dolls")])

    orphan_media: list[dict[str, Any]] = []
    for g in aux.get("orphan_gallery_items") or []:
        ref = str(g.get("media_ref") or "").strip()
        ref_l = ref.lower()
        if not ref or ref_l in anchored_media or ref_l in existing_media_refs:
            continue
        orphan_media.append(g)

    candidate_terms = [
        {
            "term": term,
            "count": int(cnt),
            "sample_doc_ids": sorted(term_docs[term])[:5],
        }
        for term, cnt in term_counts.most_common(60)
        if cnt >= 2
    ]

    return {
        "schema_version": "1.0",
        "diff_counts": diff_report.counts,
        "missing_year_docs": missing_year_docs,
        "unbound_speakers": unbound_speakers,
        "cross_work_entity_candidates": cross_work_candidates[:60],
        "orphan_media_assets": orphan_media,
        "new_media_dirs": (aux.get("discovered_sources") or {}).get("new_media_dirs", []),
        "candidate_glossary_terms": candidate_terms,
        "discovered_sources": aux.get("discovered_sources", {}),
        "unlisted_book_files": aux.get("unlisted_book_files", []),
        "scan_warnings": aux.get("warnings", []),
    }

