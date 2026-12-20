"""WO-13 增量底层写入与局部 index_p1.db 投影引擎（零重依赖、零全库重跑、未触及文档零漂移）。"""

from __future__ import annotations

import contextlib
import json
import mimetypes
import shutil
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import jieba

from gfl_engine.ingest.schema import (
    _VOLATILE_DOC_META_KEYS,
    DeltaManifest,
    IngestBatch,
    IngestMutation,
    IngestSection,
    IngestTagAssertion,
    MediaAttachment,
    compute_document_fingerprint,
    hash_canonical_document_payload,
)
from gfl_engine.ingest.space_schema import (
    INDEX_P1_SCHEMA_SQL as INDEX_P1_SCHEMA,
)
from gfl_engine.ingest.space_schema import (
    _build_entity_matchers,
    _chunk_units_for_section,
    _doc_sort_key,
    _jieba_seg,
    _load_active_assertions,
    _load_enrichments_cache,
    _load_section_doc_summaries,
    _sync_tag_registry_to_index,
    append_changelog,
    compute_embed_hash,
    compute_raw_hash,
    init_ledger_db,
    is_rag_noise_fragment,
    normalize_cjk_ocr_spaces,
    sha256_bytes,
    sha256_file,
    utc_now_iso,
)

REPO_ROOT = Path(__file__).resolve().parents[5]


class CartridgeLockedError(RuntimeError):
    """写前探测发现 SQLite 数据库被外部连接占用/锁定时抛出。"""


def resolve_space_ledger_path(space_dir: Path) -> Path:
    """统一解析空间单一权威账本路径：manifest.ledger_db -> ledger.db -> private_ledger.db。"""
    mf = space_dir / "manifest.json"
    if mf.exists():
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
            declared = str(data.get("ledger_db") or "").strip()
            if declared:
                cand = space_dir / declared
                if cand.exists():
                    return cand
        except (OSError, json.JSONDecodeError):
            pass
    canon = space_dir / "ledger.db"
    if canon.exists():
        return canon
    legacy = space_dir / "private_ledger.db"
    if legacy.exists():
        return legacy
    return canon


def _ensure_ledger_schema_compat(lconn: sqlite3.Connection) -> None:
    """为历史最小化账本补充完整核心列，避免旧空间升级写入失败。"""
    compat_cols: dict[str, tuple[tuple[str, str], ...]] = {
        "documents": (
            ("title_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("draft_family", "TEXT"),
            ("is_primary_in_family", "INTEGER NOT NULL DEFAULT 1"),
            ("release_ver", "TEXT"),
            ("superseded_by", "TEXT"),
            ("canonical_cluster_id", "TEXT"),
            ("source_sha256", "TEXT"),
        ),
        "sections": (
            ("parent_section_id", "TEXT"),
            ("title_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("source_ref", "TEXT"),
        ),
        "raw_units": (("superseded_by", "TEXT"),),
        "tag_registry": (
            ("llm_handling_rule", "TEXT NOT NULL DEFAULT ''"),
            ("disclosure_required", "INTEGER NOT NULL DEFAULT 0"),
            ("allowed_values_json", "TEXT NOT NULL DEFAULT '[]'"),
        ),
    }
    for tbl, col_defs in compat_cols.items():
        existing = {str(r[1]) for r in lconn.execute(f"PRAGMA table_info({tbl})").fetchall()}
        for col_name, col_decl in col_defs:
            if col_name not in existing:
                lconn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col_name} {col_decl}")
    lconn.commit()


def _compute_live_document_fingerprint(lconn: sqlite3.Connection, doc_id: str) -> str | None:
    """从账本当前 active 记录实时计算文档规范内容指纹（用于历史无指纹文档兼容与回填）。"""
    doc_row = lconn.execute(
        "SELECT work, doc_type, title_cn, canon_tier, lang_primary, meta_json "
        "FROM documents WHERE doc_id = ?",
        (doc_id,),
    ).fetchone()
    if doc_row is None:
        return None
    work, doc_type, title_cn, canon_tier, lang_primary, meta_raw = doc_row
    try:
        meta_obj = json.loads(meta_raw or "{}")
    except json.JSONDecodeError:
        meta_obj = {}
    if not isinstance(meta_obj, dict):
        meta_obj = {}

    clean_meta = {str(k): v for k, v in meta_obj.items() if k not in _VOLATILE_DOC_META_KEYS}
    lang_str = str(lang_primary or "zh")

    sec_rows = lconn.execute(
        "SELECT section_id, title_cn, meta_json FROM sections "
        "WHERE doc_id = ? ORDER BY section_order ASC, section_id ASC",
        (doc_id,),
    ).fetchall()
    unit_rows = lconn.execute(
        """
        SELECT record_id, section_id, unit_type, speaker_raw, entity_id,
               lang_primary, text_primary, translations_json, story_year_hint, index_in_rag
        FROM raw_units
        WHERE doc_id = ? AND status = 'active' AND unit_type != 'media_caption'
        ORDER BY unit_order ASC, record_id ASC
        """,
        (doc_id,),
    ).fetchall()

    units_by_sec: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unit_ids: list[str] = []
    for (
        rec_id,
        sec_id,
        u_type,
        spk,
        eid,
        u_lang,
        txt,
        tr_raw,
        y_hint,
        in_rag,
    ) in unit_rows:
        unit_ids.append(str(rec_id))
        try:
            tr_obj = json.loads(tr_raw or "{}")
        except json.JSONDecodeError:
            tr_obj = {}
        if not isinstance(tr_obj, dict):
            tr_obj = {}
        units_by_sec[str(sec_id)].append(
            {
                "unit_type": str(u_type),
                "speaker_raw": spk,
                "entity_id": eid,
                "text_primary": str(txt),
                "lang_primary": str(u_lang or lang_str),
                "translations": dict(sorted(tr_obj.items())),
                "story_year_hint": int(y_hint) if y_hint is not None else None,
                "index_in_rag": int(in_rag),
            }
        )

    sec_ids: list[str] = []
    sec_payloads: list[dict[str, Any]] = []
    for sec_id, sec_title, sec_meta_raw in sec_rows:
        sid_s = str(sec_id)
        sec_ids.append(sid_s)
        try:
            s_meta = json.loads(sec_meta_raw or "{}")
        except json.JSONDecodeError:
            s_meta = {}
        s_sum = str(s_meta.get("summary_cn") or "").strip() if isinstance(s_meta, dict) else ""
        sec_payloads.append(
            {
                "section_title_cn": str(sec_title or sid_s).strip(),
                "summary_cn": s_sum,
                "units": units_by_sec.get(sid_s, []),
            }
        )

    tag_payloads: list[tuple[str, str, str, str, int, str, str]] = []
    with contextlib.suppress(sqlite3.Error):
        clauses = ["(target_table = 'documents' AND target_id = ?)"]
        params: list[Any] = [doc_id]
        if sec_ids:
            ph_s = ",".join("?" for _ in sec_ids)
            clauses.append(f"(target_table = 'sections' AND target_id IN ({ph_s}))")
            params.extend(sec_ids)
        if unit_ids:
            ph_u = ",".join("?" for _ in unit_ids)
            clauses.append(f"(target_table = 'raw_units' AND target_id IN ({ph_u}))")
            params.extend(unit_ids)
        where_sql = " OR ".join(clauses)
        for t_tbl, t_id, t_name, val_raw, prio, reason, src in lconn.execute(
            f"SELECT target_table, target_id, tag_name, tag_value_json, priority, reason, source "
            f"FROM tag_assertions WHERE active = 1 AND ({where_sql})",
            params,
        ).fetchall():
            try:
                val_norm = json.dumps(
                    json.loads(val_raw or "null"), ensure_ascii=False, sort_keys=True
                )
            except json.JSONDecodeError:
                val_norm = str(val_raw or "")
            tag_payloads.append(
                (
                    str(t_tbl),
                    str(t_id),
                    str(t_name),
                    val_norm,
                    int(prio),
                    str(reason or ""),
                    str(src or "ingest"),
                )
            )
    tag_payloads.sort()

    att_payloads: list[tuple[str, str, str]] = []
    with contextlib.suppress(sqlite3.Error):
        for sha, cap, ocr in lconn.execute(
            "SELECT m.sha256, m.paired_caption, m.vlm_summary_cn "
            "FROM media_assets m, json_each(m.meta_json, '$.doc_ids') j "
            "WHERE j.value = ?",
            (doc_id,),
        ).fetchall():
            att_payloads.append((str(sha), str(cap or "").strip(), str(ocr or "").strip()))
    att_payloads.sort()

    canonical = {
        "doc_id": doc_id,
        "work": str(work or "cross_work"),
        "doc_type": str(doc_type or "research_note"),
        "title_cn": str(title_cn or doc_id),
        "canon_tier": int(canon_tier) if canon_tier is not None else 50,
        "lang_primary": lang_str,
        "story_year_min": meta_obj.get("story_year_min"),
        "story_year_max": meta_obj.get("story_year_max"),
        "related_entities": [str(e) for e in (meta_obj.get("related_entities") or [])],
        "summary_cn": str(meta_obj.get("summary_cn") or "").strip(),
        "meta": clean_meta,
        "sections": sec_payloads,
        "tag_assertions": tag_payloads,
        "attachments": att_payloads,
    }
    return hash_canonical_document_payload(canonical)


def compute_stored_document_fingerprint(lconn: sqlite3.Connection, doc_id: str) -> str | None:
    """获取账本中已有文档的规范内容指纹（优先读 meta_json 缓存，缺省时现场重建）。"""
    row = lconn.execute(
        "SELECT meta_json FROM documents WHERE doc_id = ?",
        (doc_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        meta_obj = json.loads(row[0] or "{}")
    except json.JSONDecodeError:
        meta_obj = {}
    if isinstance(meta_obj, dict):
        cached = meta_obj.get("ingest_fingerprint")
        if isinstance(cached, str) and cached:
            return cached
    return _compute_live_document_fingerprint(lconn, doc_id)


def _refresh_stored_document_fingerprint(lconn: sqlite3.Connection, doc_id: str) -> None:
    """在 patch_doc / attach_media 更新后同步持久化 documents.meta_json['ingest_fingerprint']。"""
    live_fp = _compute_live_document_fingerprint(lconn, doc_id)
    if not live_fp:
        return
    row = lconn.execute("SELECT meta_json FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
    if row is None:
        return
    try:
        meta_obj = json.loads(row[0] or "{}")
    except json.JSONDecodeError:
        meta_obj = {}
    if not isinstance(meta_obj, dict):
        meta_obj = {}
    meta_obj["ingest_fingerprint"] = live_fp
    lconn.execute(
        "UPDATE documents SET meta_json = ? WHERE doc_id = ?",
        (json.dumps(meta_obj, ensure_ascii=False), doc_id),
    )


def _probe_db_unlocked(db_path: Path, timeout: float = 0.2) -> None:
    """在写入前尝试轻量独占探测，避免并发占用导致数据库损坏。"""
    if not db_path.exists():
        return
    conn = sqlite3.connect(str(db_path), timeout=timeout, isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)};")
        conn.execute("BEGIN EXCLUSIVE;")
        conn.execute("ROLLBACK;")
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "locked" in msg or "busy" in msg:
            raise CartridgeLockedError(
                f"数据库被外部进程锁定或占用，拒绝增量写入: {db_path}"
            ) from exc
        raise
    finally:
        conn.close()


def _upsert_tag_assertions(
    lconn: sqlite3.Connection,
    *,
    doc_id: str,
    default_sec_id: str | None,
    assertions: list[IngestTagAssertion],
) -> None:
    now = utc_now_iso()
    for ta in assertions:
        tid = ta.target_id
        if not tid:
            if ta.target_table == "documents":
                tid = doc_id
            elif ta.target_table == "sections" and default_sec_id:
                tid = default_sec_id
            else:
                tid = doc_id
        asrt_key = f"{doc_id}:{ta.target_table}:{tid}:{ta.tag_name}"
        asrt_id = f"asrt:{sha256_bytes(asrt_key.encode('utf-8'))[:24]}"
        lconn.execute(
            """
            INSERT INTO tag_assertions (
                assertion_id, target_table, target_id, tag_name, tag_value_json,
                source, priority, active, reason, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            ON CONFLICT(assertion_id) DO UPDATE SET
                tag_value_json = excluded.tag_value_json,
                source = excluded.source,
                priority = excluded.priority,
                active = 1,
                reason = excluded.reason,
                updated_at = excluded.updated_at
            """,
            (
                asrt_id,
                ta.target_table,
                tid,
                ta.tag_name,
                json.dumps(ta.value, ensure_ascii=False),
                ta.source,
                int(ta.priority),
                ta.reason,
                now,
                now,
            ),
        )


def _store_media_attachment(
    cartridge_dir: Path,
    lconn: sqlite3.Connection,
    *,
    doc_id: str,
    work: str,
    canon_tier: int,
    att: MediaAttachment,
    target_section_id: str,
) -> tuple[str, bool]:
    """按 SHA-256 存入 media/<work>/<sha[:2]>/<sha>.<ext>，登记 media_assets 与可选文本单元。"""
    src = Path(att.source_path)
    if not src.exists() or not src.is_file():
        raise FileNotFoundError(f"附件源文件不存在: {att.source_path}")

    sha = sha256_file(src)
    ext = src.suffix.lstrip(".").lower() or "bin"
    rel_path = f"media/{work}/{sha[:2]}/{sha}.{ext}"
    dst = cartridge_dir / rel_path
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve() != dst.resolve() and not dst.exists():
        shutil.copy2(src, dst)

    mime = att.mime_type or mimetypes.guess_type(src.name)[0] or "application/octet-stream"
    asset_id = f"media:{work}:{sha[:16]}"
    size_bytes = dst.stat().st_size

    existing = lconn.execute(
        "SELECT asset_id, paired_caption, vlm_summary_cn, meta_json "
        "FROM media_assets WHERE sha256 = ?",
        (sha,),
    ).fetchone()
    if existing:
        asset_id = str(existing[0])
        try:
            old_meta = json.loads(existing[3] or "{}")
        except json.JSONDecodeError:
            old_meta = {}
        doc_ids = list(dict.fromkeys([*(old_meta.get("doc_ids") or []), doc_id]))
        merged_meta = {
            **old_meta,
            "doc_ids": doc_ids,
            "mime_type": mime,
            "ocr_text": att.ocr_text.strip() or old_meta.get("ocr_text", ""),
        }
        caption_val = att.caption_cn.strip() or existing[1] or ""
        ocr_val = att.ocr_text.strip() or existing[2] or ""
        lconn.execute(
            """
            UPDATE media_assets
            SET paired_caption = ?, vlm_summary_cn = ?, meta_json = ?, size_bytes = ?
            WHERE asset_id = ?
            """,
            (
                caption_val or None,
                ocr_val or None,
                json.dumps(merged_meta, ensure_ascii=False),
                size_bytes,
                asset_id,
            ),
        )
    else:
        meta_obj = {
            "doc_ids": [doc_id],
            "mime_type": mime,
            "ocr_text": att.ocr_text.strip(),
        }
        lconn.execute(
            """
            INSERT INTO media_assets (
                asset_id, work, source_archive, relative_path, file_ext,
                size_bytes, sha256, canon_tier, paired_caption,
                vlm_caption_json, vlm_summary_cn, meta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                asset_id,
                work,
                src.name,
                rel_path,
                ext,
                size_bytes,
                sha,
                canon_tier,
                att.caption_cn.strip() or None,
                None,
                att.ocr_text.strip() or None,
                json.dumps(meta_obj, ensure_ascii=False),
            ),
        )

    searchable_parts = [p for p in (att.caption_cn.strip(), att.ocr_text.strip()) if p]
    has_searchable_text = bool(searchable_parts)
    if has_searchable_text:
        rec_id = f"{target_section_id}:media:{sha[:12]}"
        prev_u = lconn.execute(
            "SELECT unit_order FROM raw_units WHERE record_id = ?",
            (rec_id,),
        ).fetchone()
        if prev_u is not None:
            u_order = int(att.target_unit_order or prev_u[0])
        elif att.target_unit_order is not None:
            taken = lconn.execute(
                "SELECT 1 FROM raw_units WHERE section_id = ? AND unit_order = ?",
                (target_section_id, int(att.target_unit_order)),
            ).fetchone()
            if taken is None:
                u_order = int(att.target_unit_order)
            else:
                mx = lconn.execute(
                    "SELECT COALESCE(MAX(unit_order), 0) FROM raw_units WHERE section_id = ?",
                    (target_section_id,),
                ).fetchone()[0]
                u_order = int(mx) + 1
        else:
            mx = lconn.execute(
                "SELECT COALESCE(MAX(unit_order), 0) FROM raw_units WHERE section_id = ?",
                (target_section_id,),
            ).fetchone()[0]
            u_order = int(mx) + 1

        tr_json = json.dumps(
            {"asset_id": asset_id, "relative_path": rel_path},
            ensure_ascii=False,
        )
        lconn.execute(
            """
            INSERT INTO raw_units (
                record_id, doc_id, section_id, unit_order, unit_type,
                speaker_raw, entity_id, choice_target_order, lang_primary,
                text_primary, translations_json, story_year_hint, canon_tier,
                status, superseded_by, index_in_rag
            ) VALUES (?, ?, ?, ?, 'media_caption', NULL, NULL, NULL, 'zh',
                      ?, ?, NULL, ?, 'active', NULL, 1)
            ON CONFLICT(record_id) DO UPDATE SET
                unit_order = excluded.unit_order,
                text_primary = excluded.text_primary,
                translations_json = excluded.translations_json,
                canon_tier = excluded.canon_tier,
                status = 'active',
                index_in_rag = 1
            """,
            (
                rec_id,
                doc_id,
                target_section_id,
                u_order,
                "\n".join(searchable_parts),
                tr_json,
                canon_tier,
            ),
        )
    return asset_id, has_searchable_text


def _insert_sections_and_units(
    lconn: sqlite3.Connection,
    *,
    doc_id: str,
    canon_tier: int,
    lang_primary: str,
    default_year_hint: int | None,
    sections: list[IngestSection],
) -> list[str]:
    inserted_sec_ids: list[str] = []
    for s_idx, sec in enumerate(sections, 1):
        sec_id = sec.section_id or f"{doc_id}:s{sec.section_order or s_idx:03d}"
        sec_title = sec.section_title_cn or sec_id
        sec_meta = json.dumps(
            {"summary_cn": sec.summary_cn} if sec.summary_cn else {},
            ensure_ascii=False,
        )
        lconn.execute(
            """
            INSERT INTO sections (
                section_id, doc_id, parent_section_id, section_order,
                title_cn, title_json, source_ref, meta_json
            ) VALUES (?, ?, NULL, ?, ?, '{}', NULL, ?)
            ON CONFLICT(section_id) DO UPDATE SET
                section_order = excluded.section_order,
                title_cn = excluded.title_cn,
                meta_json = excluded.meta_json
            """,
            (sec_id, doc_id, int(sec.section_order or s_idx), sec_title, sec_meta),
        )
        inserted_sec_ids.append(sec_id)

        for u_idx, unit in enumerate(sec.units, 1):
            u_ord = int(unit.unit_order or u_idx)
            rec_id = unit.record_id or f"{sec_id}:u{u_ord:05d}"
            y_hint = unit.story_year_hint if unit.story_year_hint is not None else default_year_hint
            lconn.execute(
                """
                INSERT INTO raw_units (
                    record_id, doc_id, section_id, unit_order, unit_type,
                    speaker_raw, entity_id, choice_target_order, lang_primary,
                    text_primary, translations_json, story_year_hint, canon_tier,
                    status, superseded_by, index_in_rag
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, 'active', NULL, ?)
                ON CONFLICT(record_id) DO UPDATE SET
                    unit_order = excluded.unit_order,
                    unit_type = excluded.unit_type,
                    speaker_raw = excluded.speaker_raw,
                    entity_id = excluded.entity_id,
                    lang_primary = excluded.lang_primary,
                    text_primary = excluded.text_primary,
                    translations_json = excluded.translations_json,
                    story_year_hint = excluded.story_year_hint,
                    canon_tier = excluded.canon_tier,
                    status = 'active',
                    index_in_rag = excluded.index_in_rag
                """,
                (
                    rec_id,
                    doc_id,
                    sec_id,
                    u_ord,
                    unit.unit_type,
                    unit.speaker_raw,
                    unit.entity_id,
                    unit.lang_primary or lang_primary,
                    unit.text_primary,
                    json.dumps(unit.translations, ensure_ascii=False),
                    y_hint,
                    canon_tier,
                    int(unit.index_in_rag),
                ),
            )
    return inserted_sec_ids


def _delete_doc_projection(iconn: sqlite3.Connection, doc_id: str) -> tuple[list[str], list[str]]:
    old_cids = [
        str(r[0])
        for r in iconn.execute("SELECT chunk_id FROM chunks WHERE doc_id = ?", (doc_id,)).fetchall()
    ]
    old_sids = [
        str(r[0])
        for r in iconn.execute(
            "SELECT section_id FROM book_tree_nodes WHERE node_level = 'section' AND doc_id = ?",
            (doc_id,),
        ).fetchall()
    ]
    if old_cids:
        ph = ",".join("?" for _ in old_cids)
        iconn.execute(f"DELETE FROM chunks_fts WHERE chunk_id IN ({ph})", old_cids)
        iconn.execute(f"DELETE FROM chunk_entities WHERE chunk_id IN ({ph})", old_cids)
    iconn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
    iconn.execute("DELETE FROM book_tree_nodes WHERE doc_id = ?", (doc_id,))
    iconn.execute("DELETE FROM doc_timeline_links WHERE doc_id = ?", (doc_id,))
    return old_cids, old_sids


def _reproject_single_doc(
    *,
    lconn: sqlite3.Connection,
    iconn: sqlite3.Connection,
    doc_id: str,
    space_id: str,
    unambiguous_alias: dict[str, str],
    entity_terms: dict[str, list[str]],
    entity_redirect: dict[str, str],
    doc_assertions: dict[str, dict[str, Any]],
    sec_assertions: dict[str, dict[str, Any]],
    unit_assertions: dict[str, dict[str, Any]],
    enrich_cache: dict[str, dict[str, Any]],
    section_summaries: dict[str, dict[str, Any]] | None = None,
    doc_summaries: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """仅对单个 doc_id 执行局部 index_p1 重投；若文档已删除则返回清空集合。"""
    old_cids, old_sids = _delete_doc_projection(iconn, doc_id)

    doc_row = lconn.execute(
        """
        SELECT doc_id, work, doc_type, title_cn, canon_tier, lang_primary,
               status, superseded_by, is_primary_in_family, canonical_cluster_id, meta_json
        FROM documents
        WHERE doc_id = ?
        """,
        (doc_id,),
    ).fetchone()
    if doc_row is None or str(doc_row[6]) != "active":
        return [], old_cids, [], old_sids

    work = str(doc_row[1])
    doc_type = str(doc_row[2])
    title_cn = str(doc_row[3])
    canon_tier = int(doc_row[4])
    lang_primary = str(doc_row[5])
    status = str(doc_row[6])
    superseded_by = doc_row[7]
    is_primary = int(doc_row[8])
    cluster_id = doc_row[9]
    try:
        doc_meta = json.loads(doc_row[10] or "{}")
    except json.JSONDecodeError:
        doc_meta = {}

    year_min = doc_meta.get("story_year_min")
    year_max = doc_meta.get("story_year_max")
    related_eids = [
        entity_redirect.get(str(e), str(e)) for e in (doc_meta.get("related_entities") or []) if e
    ]

    sections = lconn.execute(
        """
        SELECT section_id, section_order, title_cn, meta_json
        FROM sections
        WHERE doc_id = ?
        ORDER BY section_order ASC, section_id ASC
        """,
        (doc_id,),
    ).fetchall()

    units_by_sec: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for u in lconn.execute(
        """
        SELECT record_id, section_id, unit_order, unit_type,
               speaker_raw, entity_id, text_primary, index_in_rag
        FROM raw_units
        WHERE doc_id = ? AND status = 'active'
        ORDER BY section_id, unit_order ASC
        """,
        (doc_id,),
    ).fetchall():
        raw_eid = u[5]
        norm_eid = entity_redirect.get(str(raw_eid), str(raw_eid)) if raw_eid else None
        units_by_sec[str(u[1])].append(
            {
                "record_id": str(u[0]),
                "doc_id": doc_id,
                "section_id": str(u[1]),
                "unit_order": int(u[2]),
                "unit_type": str(u[3]),
                "speaker_raw": u[4],
                "entity_id": norm_eid,
                "text_primary": str(u[6]),
                "index_in_rag": int(u[7]),
            }
        )

    new_cids: list[str] = []
    new_sids: list[str] = []
    sec_chunk_span: dict[str, tuple[str, str, int, int, list[str], str]] = {}
    doc_first_chunk: str | None = None
    doc_last_chunk: str | None = None
    doc_chunk_total = 0
    doc_char_total = 0

    for sec_id_raw, sec_order_raw, sec_title_raw, sec_meta_raw in sections:
        sec_id = str(sec_id_raw)
        sec_order = int(sec_order_raw)
        sec_title = str(sec_title_raw)
        sec_units = units_by_sec.get(sec_id)
        if not sec_units:
            continue
        try:
            sec_meta = json.loads(sec_meta_raw or "{}")
        except json.JSONDecodeError:
            sec_meta = {}
        cg_refs = sec_meta.get("cg_refs") or []
        m3_sec = (section_summaries or {}).get(sec_id) or {}
        sec_summary = str(sec_meta.get("summary_cn") or m3_sec.get("summary_cn") or "").strip()
        m3_sec_ymin = m3_sec.get("story_year_min")
        m3_sec_ymax = m3_sec.get("story_year_max")

        sub_groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for u in sec_units:
            sub_groups[int(u["index_in_rag"])].append(u)

        title_seg = _jieba_seg(f"{title_cn} {sec_title}")
        sec_cids: list[str] = []
        sec_chars = 0
        c_counter = 0
        first_chunk_text = ""

        for rag_flag, grp_units in sorted(sub_groups.items()):
            for ch in _chunk_units_for_section(doc_type, grp_units):
                c_counter += 1
                chunk_id = f"{doc_id}:s{sec_order:03d}:c{c_counter:03d}"
                raw_hash = compute_raw_hash(
                    doc_id=doc_id,
                    section_id=sec_id,
                    start_unit_order=ch["start_unit_order"],
                    end_unit_order=ch["end_unit_order"],
                    raw_text=ch["raw_text"],
                )
                cached_enr = enrich_cache.get(raw_hash)
                fts_text = normalize_cjk_ocr_spaces(ch["raw_text"])
                enr_ctx = (
                    normalize_cjk_ocr_spaces(str(cached_enr.get("context_prefix") or ""))
                    if cached_enr
                    else ""
                )
                enr_sum = (
                    normalize_cjk_ocr_spaces(str(cached_enr.get("chunk_summary") or ""))
                    if cached_enr
                    else ""
                )
                if cached_enr and cached_enr.get("jieba_tokens"):
                    body_seg = normalize_cjk_ocr_spaces(cached_enr["jieba_tokens"])
                else:
                    fts_src = " ".join(p for p in (enr_ctx, enr_sum, fts_text) if p)
                    body_seg = _jieba_seg(fts_src)

                if cached_enr:
                    embed_hash = compute_embed_hash(
                        raw_hash=raw_hash,
                        space_id=space_id,
                        enrich_version=cached_enr["enrich_version"],
                        model_tag=cached_enr["model_tag"],
                        chunk_summary=cached_enr["chunk_summary"],
                        chunk_keywords_json=cached_enr["chunk_keywords_json"],
                    )
                else:
                    embed_hash = compute_embed_hash(raw_hash=raw_hash, space_id=space_id)

                mention_counts: Counter[str] = Counter()
                for tok in body_seg.split():
                    eid = unambiguous_alias.get(tok.lower())
                    if eid:
                        mention_counts[eid] += 1

                linked_eids = (
                    set(ch["speaker_entity_counts"].keys())
                    | set(mention_counts.keys())
                    | set(related_eids)
                )
                ent_terms_flat: list[str] = []
                for eid in sorted(linked_eids):
                    ent_terms_flat.extend(entity_terms.get(eid, [eid]))
                entities_seg = " ".join(sorted(set(ent_terms_flat)))

                facets: dict[str, Any] = {
                    "core.work": work,
                    "core.doc_type": doc_type,
                    "core.title_cn": title_cn,
                    "core.section_title_cn": sec_title,
                    "core.canon_tier": canon_tier,
                    "core.status": status,
                    "core.lang_primary": lang_primary,
                    "core.is_primary_in_family": is_primary,
                }
                eff_ymin = year_min if isinstance(year_min, int) else m3_sec_ymin
                eff_ymax = year_max if isinstance(year_max, int) else m3_sec_ymax
                if isinstance(eff_ymin, int):
                    facets["core.story_year_min"] = eff_ymin
                if isinstance(eff_ymax, int):
                    facets["core.story_year_max"] = eff_ymax
                if enr_sum or sec_summary:
                    facets["core.summary_cn"] = enr_sum or normalize_cjk_ocr_spaces(sec_summary)
                if enr_ctx:
                    facets["core.context_prefix"] = enr_ctx
                if superseded_by:
                    facets["core.superseded_by"] = superseded_by
                if cluster_id:
                    facets["core.canonical_cluster_id"] = cluster_id
                if linked_eids:
                    facets["lore.entity_ids"] = sorted(linked_eids)
                if cg_refs:
                    facets["lore.cg_refs"] = cg_refs
                if rag_flag == 0:
                    facets["sys.index_in_rag"] = False
                if ch.get("voice_category"):
                    facets["lore.voice_category"] = ch["voice_category"]
                if doc_id in doc_assertions:
                    facets.update(doc_assertions[doc_id])
                if sec_id in sec_assertions:
                    facets.update(sec_assertions[sec_id])
                for rid in ch.get("record_ids") or ():
                    if rid in unit_assertions:
                        facets.update(unit_assertions[rid])

                is_noise = is_rag_noise_fragment(ch["raw_text"], doc_type=doc_type)
                effective_rag = (
                    1 if (bool(facets.get("sys.index_in_rag", True)) and not is_noise) else 0
                )

                iconn.execute(
                    """
                    INSERT INTO chunks (
                        chunk_id, doc_id, section_id, chunk_order,
                        start_unit_order, end_unit_order, start_record_id, end_record_id,
                        space_id, raw_hash, embed_hash, canon_tier, status, index_in_rag,
                        raw_text, char_count, facets_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chunk_id,
                        doc_id,
                        sec_id,
                        c_counter,
                        ch["start_unit_order"],
                        ch["end_unit_order"],
                        ch["start_record_id"],
                        ch["end_record_id"],
                        space_id,
                        raw_hash,
                        embed_hash,
                        canon_tier,
                        status,
                        effective_rag,
                        ch["raw_text"],
                        ch["char_count"],
                        json.dumps(facets, ensure_ascii=False),
                    ),
                )
                for sp_id, sp_cnt in ch["speaker_entity_counts"].items():
                    iconn.execute(
                        "INSERT OR IGNORE INTO chunk_entities "
                        "(chunk_id, entity_id, role, mention_count) VALUES (?, ?, 'speaker', ?)",
                        (chunk_id, sp_id, int(sp_cnt)),
                    )
                for m_id, m_cnt in mention_counts.items():
                    iconn.execute(
                        "INSERT OR IGNORE INTO chunk_entities "
                        "(chunk_id, entity_id, role, mention_count) VALUES (?, ?, 'mentioned', ?)",
                        (chunk_id, m_id, int(m_cnt)),
                    )
                for rel_eid in related_eids:
                    iconn.execute(
                        "INSERT OR IGNORE INTO chunk_entities "
                        "(chunk_id, entity_id, role, mention_count) VALUES (?, ?, 'related', 1)",
                        (chunk_id, rel_eid),
                    )
                iconn.execute(
                    "INSERT INTO chunks_fts (chunk_id, title_seg, entities_seg, body_seg) "
                    "VALUES (?, ?, ?, ?)",
                    (chunk_id, title_seg, entities_seg, body_seg),
                )

                if not first_chunk_text:
                    first_chunk_text = fts_text
                sec_cids.append(chunk_id)
                new_cids.append(chunk_id)
                sec_chars += int(ch["char_count"])

        if sec_cids:
            eff_sec_sum = normalize_cjk_ocr_spaces(sec_summary) or first_chunk_text[:200]
            sec_chunk_span[sec_id] = (
                sec_cids[0],
                sec_cids[-1],
                len(sec_cids),
                sec_chars,
                cg_refs,
                eff_sec_sum,
            )
            new_sids.append(sec_id)
            if doc_first_chunk is None:
                doc_first_chunk = sec_cids[0]
            doc_last_chunk = sec_cids[-1]
            doc_chunk_total += len(sec_cids)
            doc_char_total += sec_chars

    if doc_chunk_total > 0:
        w_node_id = f"tree:work:{work}"
        t_node_id = f"tree:type:{work}:{doc_type}"
        d_node_id = f"tree:doc:{doc_id}"
        iconn.execute(
            """
            INSERT OR IGNORE INTO book_tree_nodes (
                node_id, parent_node_id, node_level, node_order, work,
                doc_type, doc_id, section_id, title_cn, canon_tier,
                start_chunk_id, end_chunk_id, chunk_count, char_count, cg_refs_json, summary_cn
            ) VALUES (?, NULL, 'work', 1, ?, NULL, NULL, NULL, ?, NULL, ?, ?, ?, ?, '[]', '')
            """,
            (
                w_node_id,
                work,
                work.upper(),
                doc_first_chunk,
                doc_last_chunk,
                doc_chunk_total,
                doc_char_total,
            ),
        )
        iconn.execute(
            """
            INSERT OR IGNORE INTO book_tree_nodes (
                node_id, parent_node_id, node_level, node_order, work,
                doc_type, doc_id, section_id, title_cn, canon_tier,
                start_chunk_id, end_chunk_id, chunk_count, char_count, cg_refs_json, summary_cn
            ) VALUES (?, ?, 'doc_type', 1, ?, ?, NULL, NULL, ?, NULL, ?, ?, ?, ?, '[]', '')
            """,
            (
                t_node_id,
                w_node_id,
                work,
                doc_type,
                f"{work} / {doc_type}",
                doc_first_chunk,
                doc_last_chunk,
                doc_chunk_total,
                doc_char_total,
            ),
        )
        iconn.execute(
            """
            INSERT OR REPLACE INTO book_tree_nodes (
                node_id, parent_node_id, node_level, node_order, work,
                doc_type, doc_id, section_id, title_cn, canon_tier,
                start_chunk_id, end_chunk_id, chunk_count, char_count, cg_refs_json, summary_cn
            ) VALUES (?, ?, 'doc', 1, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, '[]', ?)
            """,
            (
                d_node_id,
                t_node_id,
                work,
                doc_type,
                doc_id,
                title_cn,
                canon_tier,
                doc_first_chunk,
                doc_last_chunk,
                doc_chunk_total,
                doc_char_total,
                str(
                    doc_meta.get("summary_cn")
                    or ((doc_summaries or {}).get(doc_id) or {}).get("summary_cn")
                    or ""
                ),
            ),
        )

        for s_order, (sec_id, span) in enumerate(sec_chunk_span.items(), 1):
            sec_title_r = next((str(s[2]) for s in sections if str(s[0]) == sec_id), sec_id)
            iconn.execute(
                """
                INSERT OR REPLACE INTO book_tree_nodes (
                    node_id, parent_node_id, node_level, node_order, work,
                    doc_type, doc_id, section_id, title_cn, canon_tier,
                    start_chunk_id, end_chunk_id, chunk_count, char_count, cg_refs_json, summary_cn
                ) VALUES (?, ?, 'section', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"tree:sec:{sec_id}",
                    d_node_id,
                    s_order,
                    work,
                    doc_type,
                    doc_id,
                    sec_id,
                    sec_title_r,
                    canon_tier,
                    span[0],
                    span[1],
                    span[2],
                    span[3],
                    json.dumps(span[4], ensure_ascii=False),
                    span[5],
                ),
            )

        if isinstance(year_min, int):
            iconn.execute(
                """
                INSERT OR REPLACE INTO doc_timeline_links (
                    doc_id, ref_id, ref_source, start_year, end_year,
                    time_precision, precision_status, match_method
                ) VALUES (?, ?, 'ingest', ?, ?, 'exact', 'confirmed', 'ingest_meta')
                """,
                (
                    doc_id,
                    f"tl:ingest:{doc_id}",
                    year_min,
                    int(year_max) if isinstance(year_max, int) else year_min,
                ),
            )

    new_set = set(new_cids)
    new_sec_set = set(new_sids)
    del_cids = [c for c in old_cids if c not in new_set]
    del_sids = [s for s in old_sids if s not in new_sec_set]
    return new_cids, del_cids, new_sids, del_sids


def _recompute_parent_tree_nodes(
    lconn: sqlite3.Connection,
    iconn: sqlite3.Connection,
    affected_works: set[str],
) -> None:
    """增量更新后重算受影响 work/doc_type 父层目录树聚合，并按剧情顺序刷新 doc node_order。"""
    if not affected_works:
        return

    doc_meta_map: dict[str, str] = {}
    with contextlib.suppress(sqlite3.Error):
        for did, m_raw in lconn.execute("SELECT doc_id, meta_json FROM documents").fetchall():
            doc_meta_map[str(did)] = str(m_raw or "{}")

    for work in sorted(w for w in affected_works if w):
        w_node_id = f"tree:work:{work}"
        doc_rows = iconn.execute(
            """
            SELECT node_id, doc_type, doc_id, canon_tier,
                   start_chunk_id, end_chunk_id, chunk_count, char_count
            FROM book_tree_nodes
            WHERE node_level = 'doc' AND work = ?
            """,
            (work,),
        ).fetchall()

        if not doc_rows:
            iconn.execute(
                "DELETE FROM book_tree_nodes "
                "WHERE work = ? AND node_level IN ('doc_type', 'work')",
                (work,),
            )
            continue

        by_type: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
        for row in doc_rows:
            by_type[str(row[1] or "")].append(row)

        live_types = set(by_type.keys())
        existing_types = [
            str(r[0])
            for r in iconn.execute(
                "SELECT doc_type FROM book_tree_nodes "
                "WHERE node_level = 'doc_type' AND work = ?",
                (work,),
            ).fetchall()
        ]
        for old_t in existing_types:
            if old_t not in live_types:
                iconn.execute(
                    "DELETE FROM book_tree_nodes "
                    "WHERE node_level = 'doc_type' AND work = ? AND doc_type = ?",
                    (work, old_t),
                )

        w_start: str | None = None
        w_end: str | None = None
        w_chunks = 0
        w_chars = 0

        for t_order, dtype in enumerate(sorted(live_types), 1):
            t_node_id = f"tree:type:{work}:{dtype}"
            docs_sorted = sorted(
                by_type[dtype],
                key=lambda r: _doc_sort_key(
                    int(r[3]) if r[3] is not None else 50,
                    doc_meta_map.get(str(r[2]), "{}"),
                    str(r[2]),
                ),
            )
            for d_order, row in enumerate(docs_sorted, 1):
                iconn.execute(
                    "UPDATE book_tree_nodes SET node_order = ?, parent_node_id = ? "
                    "WHERE node_id = ?",
                    (d_order, t_node_id, str(row[0])),
                )
            t_start = docs_sorted[0][4]
            t_end = docs_sorted[-1][5]
            t_chunks = sum(int(r[6] or 0) for r in docs_sorted)
            t_chars = sum(int(r[7] or 0) for r in docs_sorted)
            iconn.execute(
                """
                INSERT OR REPLACE INTO book_tree_nodes (
                    node_id, parent_node_id, node_level, node_order, work,
                    doc_type, doc_id, section_id, title_cn, canon_tier,
                    start_chunk_id, end_chunk_id, chunk_count, char_count,
                    cg_refs_json, summary_cn
                ) VALUES (?, ?, 'doc_type', ?, ?, ?, NULL, NULL, ?, NULL, ?, ?, ?, ?, '[]', '')
                """,
                (
                    t_node_id,
                    w_node_id,
                    t_order,
                    work,
                    dtype,
                    f"{work} / {dtype}",
                    t_start,
                    t_end,
                    t_chunks,
                    t_chars,
                ),
            )
            if w_start is None:
                w_start = t_start
            w_end = t_end
            w_chunks += t_chunks
            w_chars += t_chars

        iconn.execute(
            """
            INSERT OR REPLACE INTO book_tree_nodes (
                node_id, parent_node_id, node_level, node_order, work,
                doc_type, doc_id, section_id, title_cn, canon_tier,
                start_chunk_id, end_chunk_id, chunk_count, char_count,
                cg_refs_json, summary_cn
            ) VALUES (?, NULL, 'work', 1, ?, NULL, NULL, NULL, ?, NULL, ?, ?, ?, ?, '[]', '')
            """,
            (
                w_node_id,
                work,
                work.upper(),
                w_start,
                w_end,
                w_chunks,
                w_chars,
            ),
        )

    all_works = [
        str(r[0])
        for r in iconn.execute(
            "SELECT work FROM book_tree_nodes WHERE node_level = 'work' ORDER BY work ASC"
        ).fetchall()
    ]
    for w_order, wk in enumerate(all_works, 1):
        iconn.execute(
            "UPDATE book_tree_nodes SET node_order = ? "
            "WHERE node_level = 'work' AND work = ?",
            (w_order, wk),
        )


def resolve_space_index_p1_path(cartridge_dir: Path, explicit: Path | None = None) -> Path:
    """解析目标工作态或卡带目录对应的 index_p1.db 路径（兼容 data/derived/index_p1.db）。"""
    if explicit is not None:
        return Path(explicit).resolve()
    direct = cartridge_dir / "index_p1.db"
    if direct.exists():
        return direct
    derived = cartridge_dir / "derived" / "index_p1.db"
    if derived.exists():
        return derived
    return direct


def apply_ledger_and_p1_delta(
    cartridge_dir: Path,
    mutations: list[IngestMutation] | IngestBatch,
    *,
    space_id: str | None = None,
    jieba_dict_path: Path | None = None,
    enrichments_path: Path | None = None,
    tag_registry_path: Path | None = None,
    index_p1_path: Path | None = None,
    force: bool = False,
) -> DeltaManifest:
    """增量更新 ledger.db 并仅对受影响 doc_id 重投 index_p1.db，输出 DeltaManifest。"""
    if isinstance(mutations, IngestBatch):
        eff_space = space_id or mutations.space_id
        mut_list = mutations.mutations
    else:
        mut_list = list(mutations)
        eff_space = space_id or (mut_list[0].space_id if mut_list else "private_notes")

    cartridge_dir.mkdir(parents=True, exist_ok=True)
    if jieba_dict_path and jieba_dict_path.exists():
        jieba.load_userdict(str(jieba_dict_path))

    ledger_path = resolve_space_ledger_path(cartridge_dir)
    index_path = resolve_space_index_p1_path(cartridge_dir, index_p1_path)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    _probe_db_unlocked(ledger_path)
    _probe_db_unlocked(index_path)

    affected_docs: list[str] = []
    skipped_unchanged_docs: list[str] = []
    deleted_docs: list[str] = []
    restored_docs: list[str] = []
    added_media: list[str] = []
    warnings_out: list[str] = []
    db_dirty = False

    lconn = init_ledger_db(ledger_path)
    _ensure_ledger_schema_compat(lconn)
    try:
        for mut in mut_list:
            doc_id = mut.doc_id

            if mut.op == "upsert_doc":
                doc_fp = compute_document_fingerprint(mut)
                if not force:
                    cur_state = lconn.execute(
                        "SELECT status, meta_json FROM documents WHERE doc_id = ?",
                        (doc_id,),
                    ).fetchone()
                    if cur_state is not None and str(cur_state[0]) == "active":
                        try:
                            old_meta = json.loads(cur_state[1] or "{}")
                        except json.JSONDecodeError:
                            old_meta = {}
                        if not isinstance(old_meta, dict):
                            old_meta = {}
                        stored_fp = old_meta.get("ingest_fingerprint")
                        if isinstance(stored_fp, str) and stored_fp == doc_fp:
                            if doc_id not in affected_docs and doc_id not in skipped_unchanged_docs:
                                skipped_unchanged_docs.append(doc_id)
                            continue
                        if not stored_fp:
                            live_fp = _compute_live_document_fingerprint(lconn, doc_id)
                            if live_fp == doc_fp:
                                old_meta["ingest_fingerprint"] = doc_fp
                                lconn.execute(
                                    "UPDATE documents SET meta_json = ? WHERE doc_id = ?",
                                    (json.dumps(old_meta, ensure_ascii=False), doc_id),
                                )
                                db_dirty = True
                                if (
                                    doc_id not in affected_docs
                                    and doc_id not in skipped_unchanged_docs
                                ):
                                    skipped_unchanged_docs.append(doc_id)
                                continue

                if doc_id not in affected_docs:
                    affected_docs.append(doc_id)
                db_dirty = True
                work = mut.work or "cross_work"
                doc_type = mut.doc_type or "research_note"
                title_cn = mut.title_cn or doc_id
                canon_tier = int(mut.canon_tier if mut.canon_tier is not None else 50)
                meta_obj = {
                    **mut.meta,
                    "story_year_min": mut.story_year_min,
                    "story_year_max": mut.story_year_max,
                    "related_entities": mut.related_entities,
                    "summary_cn": mut.summary_cn,
                    "ingest_fingerprint": doc_fp,
                }
                lconn.execute(
                    """
                    INSERT INTO documents (
                        doc_id, work, doc_type, title_cn, title_json, canon_tier,
                        lang_primary, draft_family, is_primary_in_family, release_ver,
                        status, superseded_by, canonical_cluster_id, source_path,
                        source_sha256, meta_json
                    ) VALUES (
                        ?, ?, ?, ?, '{}', ?, ?, NULL, 1, NULL, 'active', NULL, NULL, ?, NULL, ?
                    )
                    ON CONFLICT(doc_id) DO UPDATE SET
                        work = excluded.work,
                        doc_type = excluded.doc_type,
                        title_cn = excluded.title_cn,
                        canon_tier = excluded.canon_tier,
                        lang_primary = excluded.lang_primary,
                        status = 'active',
                        source_path = excluded.source_path,
                        meta_json = excluded.meta_json
                    """,
                    (
                        doc_id,
                        work,
                        doc_type,
                        title_cn,
                        canon_tier,
                        mut.lang_primary,
                        mut.source_path,
                        json.dumps(meta_obj, ensure_ascii=False),
                    ),
                )
                lconn.execute("DELETE FROM sections WHERE doc_id = ?", (doc_id,))
                sec_ids = _insert_sections_and_units(
                    lconn,
                    doc_id=doc_id,
                    canon_tier=canon_tier,
                    lang_primary=mut.lang_primary,
                    default_year_hint=mut.story_year_min,
                    sections=mut.sections,
                )
                first_sec = sec_ids[0] if sec_ids else f"{doc_id}:s001"
                if not sec_ids and mut.attachments:
                    _insert_sections_and_units(
                        lconn,
                        doc_id=doc_id,
                        canon_tier=canon_tier,
                        lang_primary=mut.lang_primary,
                        default_year_hint=mut.story_year_min,
                        sections=[IngestSection(section_id=first_sec, section_title_cn=title_cn)],
                    )
                if mut.tag_assertions:
                    _upsert_tag_assertions(
                        lconn,
                        doc_id=doc_id,
                        default_sec_id=first_sec,
                        assertions=mut.tag_assertions,
                    )
                for att in mut.attachments:
                    aid, _has_txt = _store_media_attachment(
                        cartridge_dir,
                        lconn,
                        doc_id=doc_id,
                        work=work,
                        canon_tier=canon_tier,
                        att=att,
                        target_section_id=first_sec,
                    )
                    added_media.append(aid)
                for w in mut.warnings:
                    if w not in warnings_out:
                        warnings_out.append(w)
                append_changelog(lconn, "documents", doc_id, "upsert")

            elif mut.op == "patch_doc":
                if doc_id not in affected_docs:
                    affected_docs.append(doc_id)
                db_dirty = True
                cur_doc = lconn.execute(
                    "SELECT work, doc_type, title_cn, canon_tier, lang_primary, meta_json "
                    "FROM documents WHERE doc_id = ?",
                    (doc_id,),
                ).fetchone()
                if cur_doc is None:
                    raise KeyError(f"patch_doc 目标文档不存在: {doc_id}")
                work = mut.work or str(cur_doc[0])
                doc_type = mut.doc_type or str(cur_doc[1])
                title_cn = mut.title_cn or str(cur_doc[2])
                canon_tier = int(mut.canon_tier if mut.canon_tier is not None else cur_doc[3])
                lang_primary = mut.lang_primary or str(cur_doc[4])
                try:
                    meta_obj = json.loads(cur_doc[5] or "{}")
                except json.JSONDecodeError:
                    meta_obj = {}
                if mut.story_year_min is not None:
                    meta_obj["story_year_min"] = mut.story_year_min
                if mut.story_year_max is not None:
                    meta_obj["story_year_max"] = mut.story_year_max
                if mut.related_entities:
                    meta_obj["related_entities"] = mut.related_entities
                if mut.summary_cn:
                    meta_obj["summary_cn"] = mut.summary_cn
                if mut.meta:
                    meta_obj.update(mut.meta)

                lconn.execute(
                    """
                    UPDATE documents
                    SET work = ?, doc_type = ?, title_cn = ?, canon_tier = ?,
                        lang_primary = ?, status = 'active', meta_json = ?
                    WHERE doc_id = ?
                    """,
                    (
                        work,
                        doc_type,
                        title_cn,
                        canon_tier,
                        lang_primary,
                        json.dumps(meta_obj, ensure_ascii=False),
                        doc_id,
                    ),
                )
                sec_ids: list[str] = []
                if mut.sections:
                    if mut.text or mut.units:
                        lconn.execute("DELETE FROM sections WHERE doc_id = ?", (doc_id,))
                    else:
                        for s_idx, sec in enumerate(mut.sections, 1):
                            sid_del = (
                                sec.section_id or f"{doc_id}:s{sec.section_order or s_idx:03d}"
                            )
                            lconn.execute("DELETE FROM sections WHERE section_id = ?", (sid_del,))
                    sec_ids = _insert_sections_and_units(
                        lconn,
                        doc_id=doc_id,
                        canon_tier=canon_tier,
                        lang_primary=lang_primary,
                        default_year_hint=meta_obj.get("story_year_min"),
                        sections=mut.sections,
                    )
                if not sec_ids:
                    row_s = lconn.execute(
                        "SELECT section_id FROM sections WHERE doc_id = ? "
                        "ORDER BY section_order ASC LIMIT 1",
                        (doc_id,),
                    ).fetchone()
                    first_sec = str(row_s[0]) if row_s else f"{doc_id}:s001"
                else:
                    first_sec = sec_ids[0]
                if mut.tag_assertions:
                    _upsert_tag_assertions(
                        lconn,
                        doc_id=doc_id,
                        default_sec_id=first_sec,
                        assertions=mut.tag_assertions,
                    )
                for att in mut.attachments:
                    aid, _has_txt = _store_media_attachment(
                        cartridge_dir,
                        lconn,
                        doc_id=doc_id,
                        work=work,
                        canon_tier=canon_tier,
                        att=att,
                        target_section_id=first_sec,
                    )
                    added_media.append(aid)
                for w in mut.warnings:
                    if w not in warnings_out:
                        warnings_out.append(w)
                _refresh_stored_document_fingerprint(lconn, doc_id)
                append_changelog(lconn, "documents", doc_id, "update")

            elif mut.op == "attach_media":
                if doc_id not in affected_docs:
                    affected_docs.append(doc_id)
                db_dirty = True
                cur_doc = lconn.execute(
                    "SELECT work, title_cn, canon_tier FROM documents WHERE doc_id = ?",
                    (doc_id,),
                ).fetchone()
                if cur_doc is None:
                    raise KeyError(f"attach_media 目标文档不存在: {doc_id}")
                work, title_cn, canon_tier = str(cur_doc[0]), str(cur_doc[1]), int(cur_doc[2])
                row_s = lconn.execute(
                    "SELECT section_id FROM sections WHERE doc_id = ? "
                    "ORDER BY section_order ASC LIMIT 1",
                    (doc_id,),
                ).fetchone()
                if row_s is None:
                    first_sec = f"{doc_id}:s001"
                    _insert_sections_and_units(
                        lconn,
                        doc_id=doc_id,
                        canon_tier=canon_tier,
                        lang_primary="zh",
                        default_year_hint=None,
                        sections=[
                            IngestSection(
                                section_id=first_sec,
                                section_order=1,
                                section_title_cn=mut.section_title_cn or title_cn,
                            )
                        ],
                    )
                else:
                    first_sec = str(row_s[0])

                any_bare = False
                for att in mut.attachments:
                    aid, has_txt = _store_media_attachment(
                        cartridge_dir,
                        lconn,
                        doc_id=doc_id,
                        work=work,
                        canon_tier=canon_tier,
                        att=att,
                        target_section_id=first_sec,
                    )
                    added_media.append(aid)
                    if not has_txt:
                        any_bare = True

                if any_bare:
                    active_text_cnt = lconn.execute(
                        "SELECT COUNT(*) FROM raw_units WHERE doc_id = ? AND status = 'active' "
                        "AND trim(text_primary) != ''",
                        (doc_id,),
                    ).fetchone()[0]
                    if int(active_text_cnt) == 0 and "searchable_text_missing" not in warnings_out:
                        warnings_out.append("searchable_text_missing")
                _refresh_stored_document_fingerprint(lconn, doc_id)
                append_changelog(lconn, "media_assets", doc_id, "attach_media")

            elif mut.op == "delete_doc":
                if doc_id not in affected_docs:
                    affected_docs.append(doc_id)
                db_dirty = True
                if mut.delete_mode == "hard":
                    sec_ids_d = [
                        str(r[0])
                        for r in lconn.execute(
                            "SELECT section_id FROM sections WHERE doc_id = ?", (doc_id,)
                        ).fetchall()
                    ]
                    unit_ids_d = [
                        str(r[0])
                        for r in lconn.execute(
                            "SELECT record_id FROM raw_units WHERE doc_id = ?", (doc_id,)
                        ).fetchall()
                    ]
                    lconn.execute(
                        "DELETE FROM tag_assertions "
                        "WHERE target_table = 'documents' AND target_id = ?",
                        (doc_id,),
                    )
                    if sec_ids_d:
                        ph_s = ",".join("?" for _ in sec_ids_d)
                        lconn.execute(
                            f"DELETE FROM tag_assertions WHERE target_table = 'sections' "
                            f"AND target_id IN ({ph_s})",
                            sec_ids_d,
                        )
                    if unit_ids_d:
                        ph_u = ",".join("?" for _ in unit_ids_d)
                        lconn.execute(
                            f"DELETE FROM tag_assertions WHERE target_table = 'raw_units' "
                            f"AND target_id IN ({ph_u})",
                            unit_ids_d,
                        )
                    for aid_m, meta_raw in lconn.execute(
                        "SELECT asset_id, meta_json FROM media_assets"
                    ).fetchall():
                        try:
                            mobj = json.loads(meta_raw or "{}")
                        except json.JSONDecodeError:
                            continue
                        d_list = list(mobj.get("doc_ids") or [])
                        if doc_id in d_list:
                            rem_docs = [d for d in d_list if d != doc_id]
                            if not rem_docs:
                                lconn.execute(
                                    "DELETE FROM media_assets WHERE asset_id = ?", (aid_m,)
                                )
                            else:
                                mobj["doc_ids"] = rem_docs
                                lconn.execute(
                                    "UPDATE media_assets SET meta_json = ? WHERE asset_id = ?",
                                    (json.dumps(mobj, ensure_ascii=False), aid_m),
                                )
                    lconn.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))
                    append_changelog(lconn, "documents", doc_id, "hard_delete")
                else:
                    lconn.execute(
                        "UPDATE documents SET status = 'deleted' WHERE doc_id = ?", (doc_id,)
                    )
                    lconn.execute(
                        "UPDATE raw_units SET status = 'deleted' WHERE doc_id = ?", (doc_id,)
                    )
                    append_changelog(lconn, "documents", doc_id, "soft_delete")
                if doc_id not in deleted_docs:
                    deleted_docs.append(doc_id)

            elif mut.op == "restore_doc":
                if doc_id not in affected_docs:
                    affected_docs.append(doc_id)
                db_dirty = True
                exists = lconn.execute(
                    "SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)
                ).fetchone()
                if exists is None:
                    raise KeyError(f"restore_doc 目标文档不存在（可能已被物理删除）: {doc_id}")
                lconn.execute("UPDATE documents SET status = 'active' WHERE doc_id = ?", (doc_id,))
                lconn.execute("UPDATE raw_units SET status = 'active' WHERE doc_id = ?", (doc_id,))
                append_changelog(lconn, "documents", doc_id, "restore")
                if doc_id not in restored_docs:
                    restored_docs.append(doc_id)

        if db_dirty:
            lconn.commit()

        upserted_chunks: list[str] = []
        deleted_chunks: list[str] = []
        upserted_secs: list[str] = []
        deleted_secs: list[str] = []

        if affected_docs or not index_path.exists():
            if tag_registry_path is None:
                default_tr = REPO_ROOT / "config" / "tag_registry.yaml"
                tag_registry_path = default_tr if default_tr.exists() else None
            if enrichments_path is None:
                for cand_enr in (
                    cartridge_dir / "enrichments" / "enrichments.db",
                    cartridge_dir.parent.parent / "data" / "enrichments" / "enrichments.db",
                    REPO_ROOT / "data" / "enrichments" / "enrichments.db",
                ):
                    if cand_enr.exists():
                        enrichments_path = cand_enr
                        break

            iconn = sqlite3.connect(str(index_path))
            try:
                iconn.executescript(INDEX_P1_SCHEMA)
                has_reg_cnt = iconn.execute("SELECT COUNT(*) FROM tag_registry").fetchone()[0]
                if int(has_reg_cnt) == 0:
                    _sync_tag_registry_to_index(lconn, iconn, tag_registry_path)

                unambiguous_alias, _, entity_terms, entity_redirect = _build_entity_matchers(lconn)
                doc_assertions, sec_assertions, unit_assertions = _load_active_assertions(lconn)
                enrich_cache = _load_enrichments_cache(enrichments_path)
                section_summaries, doc_summaries = _load_section_doc_summaries(enrichments_path)

                affected_works: set[str] = set()
                for doc_id in affected_docs:
                    for old_w_row in iconn.execute(
                        "SELECT DISTINCT work FROM book_tree_nodes WHERE doc_id = ?",
                        (doc_id,),
                    ).fetchall():
                        if old_w_row[0]:
                            affected_works.add(str(old_w_row[0]))
                    new_w_row = lconn.execute(
                        "SELECT work FROM documents WHERE doc_id = ?",
                        (doc_id,),
                    ).fetchone()
                    if new_w_row and new_w_row[0]:
                        affected_works.add(str(new_w_row[0]))

                    u_c, d_c, u_s, d_s = _reproject_single_doc(
                        lconn=lconn,
                        iconn=iconn,
                        doc_id=doc_id,
                        space_id=eff_space,
                        unambiguous_alias=unambiguous_alias,
                        entity_terms=entity_terms,
                        entity_redirect=entity_redirect,
                        doc_assertions=doc_assertions,
                        sec_assertions=sec_assertions,
                        unit_assertions=unit_assertions,
                        enrich_cache=enrich_cache,
                        section_summaries=section_summaries,
                        doc_summaries=doc_summaries,
                    )
                    upserted_chunks.extend(u_c)
                    deleted_chunks.extend(d_c)
                    upserted_secs.extend(u_s)
                    deleted_secs.extend(d_s)

                _recompute_parent_tree_nodes(lconn, iconn, affected_works)

                max_seq = lconn.execute(
                    "SELECT COALESCE(MAX(seq_id), 0) FROM changelog"
                ).fetchone()[0]
                iconn.execute(
                    "INSERT OR REPLACE INTO sync_state (key, value, updated_at) VALUES (?, ?, ?)",
                    ("last_synced_seq_id", str(max_seq), utc_now_iso()),
                )
                iconn.commit()
            finally:
                iconn.close()
    finally:
        lconn.close()

    return DeltaManifest(
        space_id=eff_space,
        affected_doc_ids=affected_docs,
        skipped_unchanged_doc_ids=skipped_unchanged_docs,
        deleted_doc_ids=deleted_docs,
        restored_doc_ids=restored_docs,
        upserted_chunk_ids=upserted_chunks,
        deleted_chunk_ids=deleted_chunks,
        upserted_section_ids=upserted_secs,
        deleted_section_ids=deleted_secs,
        added_media_ids=list(dict.fromkeys(added_media)),
        warnings=warnings_out,
    )
