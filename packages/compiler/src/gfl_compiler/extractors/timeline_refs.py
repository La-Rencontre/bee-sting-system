"""双轨参考时间线导入器（艾莫 timeline.js + 同人清洗 time.graphics JSON）。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from gfl_compiler.db.sqlite_store import (
    WarningLogger,
    append_changelog,
    extract_first_json,
    upsert_external_id_map,
    upsert_tag_assertion,
)


def _build_elmo_book_lookup(conn: sqlite3.Connection) -> dict[str, str]:
    """从已入库 documents 读取 elmo_book_id -> doc_id 映射以便精确关联外键。"""
    lookup: dict[str, str] = {}
    rows = conn.execute("SELECT doc_id, meta_json FROM documents").fetchall()
    for doc_id, meta_raw in rows:
        try:
            meta = json.loads(meta_raw)
        except json.JSONDecodeError:
            continue
        ebid = meta.get("elmo_book_id")
        if ebid:
            lookup[str(ebid)] = str(doc_id)
    return lookup


def extract_timeline_refs(
    conn: sqlite3.Connection,
    *,
    elmo_timeline_js: Path,
    cleaned_timeline_json: Path,
    warnings: WarningLogger,
) -> dict[str, Any]:
    """将双轨参考时间线导入 timeline_refs 表，严格遵守隔离与空描述标记规则。"""
    book_lookup = _build_elmo_book_lookup(conn)
    rows: list[tuple[Any, ...]] = []

    # 轨道 1：艾莫 timeline.js (ref_source='elmo_iop_ref')
    elmo_events: list[dict[str, Any]] = extract_first_json(
        elmo_timeline_js.read_text(encoding="utf-8")
    )
    elmo_count = 0
    for idx, ev in enumerate(elmo_events):
        ev_id = str(ev.get("id") or f"elmo_{idx:04d}")
        ref_id = f"timeline:elmo_iop_ref:{ev_id}"
        t_dict = ev.get("t") or {}
        note_dict = ev.get("note") or {}
        title = str(t_dict.get("cn") or t_dict.get("en") or ev_id).strip()
        desc = str(note_dict.get("cn") or note_dict.get("en") or "").strip()
        year = ev.get("year") if isinstance(ev.get("year"), int) else None
        date_str = str(ev.get("date") or "") or None
        status = str(ev.get("status") or "approx")
        linked_docs = []
        if ev.get("b"):
            b_id = str(ev["b"])
            linked_docs.append(book_lookup.get(b_id, b_id))

        idx_rag = 0 if (status == "non_canon" or not desc) else 1
        rows.append(
            (
                ref_id,
                "elmo_iop_ref",
                str(ev.get("kind") or ev.get("g") or "event"),
                title,
                date_str,
                None,
                year,
                year,
                "approx_year" if ev.get("approx") else "exact_or_declared",
                status,
                desc,
                json.dumps(linked_docs, ensure_ascii=False),
                idx_rag,
            )
        )
        elmo_count += 1

    # 轨道 2：girls_frontline_timeline_cleaned.json (ref_source='cn_time_graphics')
    tg_obj = json.loads(cleaned_timeline_json.read_text(encoding="utf-8"))
    tg_items: list[dict[str, Any]] = tg_obj.get("timeline", [])
    tg_count = 0
    tg_empty_desc = 0
    tg_isolated_status = 0

    for item in tg_items:
        item_id = str(item["id"])
        ref_id = f"timeline:cn_time_graphics:{item_id}"
        desc = str(item.get("description") or "").strip()
        status = str(item.get("status") or "normal")
        is_isolated = status in {"deprecated", "suspected_deprecated", "plagiarism_dispute"}
        if not desc:
            tg_empty_desc += 1
        if is_isolated:
            tg_isolated_status += 1
        idx_rag = 0 if (not desc or is_isolated) else 1

        s_year = item.get("start_year") if isinstance(item.get("start_year"), int) else None
        e_year = item.get("end_year") if isinstance(item.get("end_year"), int) else None

        rows.append(
            (
                ref_id,
                "cn_time_graphics",
                str(item.get("type") or "event"),
                str(item.get("title") or item_id),
                item.get("start_time"),
                item.get("end_time"),
                s_year,
                e_year,
                item.get("time_precision"),
                status,
                desc,
                "[]",
                idx_rag,
            )
        )
        tg_count += 1

    if tg_empty_desc == 0:
        warnings.warn(
            "timeline_refs",
            "unexpected_empty_desc_count",
            "cn_time_graphics 空描述锚点数为 0，与先前侦察结果不一致",
            source_path=str(cleaned_timeline_json),
        )

    conn.executemany(
        """
        INSERT OR REPLACE INTO timeline_refs (
            ref_id, ref_source, event_type, title, start_time, end_time,
            start_year, end_year, time_precision, precision_status,
            description, linked_doc_ids_json, index_in_rag
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    for row in rows:
        ref_id = str(row[0])
        ref_source = str(row[1])
        orig_id = ref_id.split(":", 2)[-1]
        s_year = row[6]
        e_year = row[7]
        p_status = str(row[9])
        upsert_external_id_map(
            conn,
            external_source=ref_source,
            external_id=orig_id,
            internal_table="timeline_refs",
            internal_id=ref_id,
        )
        if p_status == "plagiarism_dispute":
            upsert_tag_assertion(
                conn,
                assertion_id=f"assert:timeline:{ref_id}:ext.tg.plagiarism_dispute",
                target_table="timeline_refs",
                target_id=ref_id,
                tag_name="ext.tg.plagiarism_dispute",
                tag_value=True,
                source="timeline_refs_extractor",
                priority=80,
                reason="time_graphics_plagiarism_dispute",
            )
        if s_year is not None:
            upsert_tag_assertion(
                conn,
                assertion_id=f"assert:timeline:{ref_id}:core.story_year_min",
                target_table="timeline_refs",
                target_id=ref_id,
                tag_name="core.story_year_min",
                tag_value=int(s_year),
                source=ref_source,
                priority=50,
            )
        if e_year is not None:
            upsert_tag_assertion(
                conn,
                assertion_id=f"assert:timeline:{ref_id}:core.story_year_max",
                target_table="timeline_refs",
                target_id=ref_id,
                tag_name="core.story_year_max",
                tag_value=int(e_year),
                source=ref_source,
                priority=50,
            )
    append_changelog(conn, "timeline_refs", "timeline_refs:dual_track:batch", "insert")
    conn.commit()
    return {
        "elmo_iop_ref": elmo_count,
        "cn_time_graphics": tg_count,
        "cn_time_graphics_empty_desc": tg_empty_desc,
        "cn_time_graphics_isolated_status": tg_isolated_status,
        "total": elmo_count + tg_count,
    }
