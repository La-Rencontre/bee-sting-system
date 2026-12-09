"""艾莫图书馆四作 408 册剧本与 29 卷《逆向坍塌》机密文件无损提取器。"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from gfl_compiler.db.sqlite_store import (
    WarningLogger,
    append_changelog,
    extract_first_json,
    sha256_file,
    upsert_external_id_map,
    upsert_tag_assertion,
)

# 严禁读取 data/m/ 机翻、f_cn*.js 扁平搜索数组、relations.js / relgraph.js 共现图
SLOT_LANGS = ("en", "cn", "ja", "ko")
PRIMARY_SLOT_ORDER = (1, 0, 2, 3)  # cn -> en -> ja -> ko


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.\-]+", "_", value.strip())
    return cleaned.strip("_").lower() or "book"


def _normalize_alias_key(text: str) -> str:
    return re.sub(r"[\s·・\-_\"'“”‘’]+", "", text).lower()


def _lang_iso(slot_lang: str) -> str:
    return "zh" if slot_lang == "cn" else slot_lang


def _load_confirmed_year_hints(elmo_data_dir: Path) -> dict[str, int]:
    """仅从 timeline.js 提取 status='confirmed' 且非约数(approx=False)的显式年份。"""
    hints: dict[str, int] = {}
    tl_path = elmo_data_dir / "timeline.js"
    if not tl_path.exists():
        return hints
    raw = tl_path.read_text(encoding="utf-8")

    # 1) TL.timeline([...]) 中的 b 外键精确条目
    arr = extract_first_json(raw)
    if isinstance(arr, list):
        for item in arr:
            book_id = item.get("b")
            year = item.get("year")
            if (
                book_id
                and item.get("status") == "confirmed"
                and not item.get("approx", False)
                and isinstance(year, int)
            ):
                hints[str(book_id)] = year

    # 2) window.TL_META={...} 中的精确年份（涵盖 gfl2 / nc 等）
    marker = "window.TL_META="
    if marker in raw:
        meta_obj = extract_first_json(raw, marker=marker)
        if isinstance(meta_obj, dict):
            for book_id, item in meta_obj.items():
                year = item.get("year")
                if (
                    item.get("status") == "confirmed"
                    and not item.get("approx", False)
                    and isinstance(year, int)
                ):
                    hints[str(book_id)] = year

    return hints


def _load_tw_overrides(elmo_data_dir: Path, book_id: str) -> dict[str, dict[str, str]]:
    """读取可选的繁中官方覆写文件 data/tw/<book_id>.js。"""
    tw_path = elmo_data_dir / "tw" / f"{book_id}.js"
    if not tw_path.exists():
        return {}
    raw = tw_path.read_text(encoding="utf-8")
    obj_start = raw.find("{")
    if obj_start == -1:
        return {}
    data = extract_first_json(raw[obj_start:])
    return data if isinstance(data, dict) else {}


def _load_book_payload(
    elmo_data_dir: Path, book_id: str, warnings: WarningLogger
) -> dict[str, Any]:
    """读取主书文件并按需装配 NC 分片章节 TL.part(...)。"""
    book_path = elmo_data_dir / "b" / f"{book_id}.js"
    if not book_path.exists():
        warnings.warn(
            "elmo_scripts",
            "missing_book_file",
            f"缺失剧本文件 {book_path}",
            source_path=str(book_path),
        )
        raise FileNotFoundError(f"缺失艾莫剧本文件: {book_path}")

    book_data: dict[str, Any] = extract_first_json(book_path.read_text(encoding="utf-8"))
    if bool(book_data.get("part")):
        part_dir = elmo_data_dir / "b" / book_id
        merged_ch: list[dict[str, Any]] = []
        for ci, _ch_meta in enumerate(book_data.get("ch", [])):
            part_path = part_dir / f"{ci}.js"
            if not part_path.exists():
                warnings.warn(
                    "elmo_scripts",
                    "missing_part_file",
                    f"分片书 {book_id} 缺失章节分片 {part_path}",
                    source_path=str(part_path),
                )
                raise FileNotFoundError(f"缺失分片章节: {part_path}")
            part_obj = extract_first_json(part_path.read_text(encoding="utf-8"))
            merged_ch.append(part_obj)
        book_data["ch"] = merged_ch
    return book_data


def extract_elmo_scripts(
    conn: sqlite3.Connection,
    *,
    elmo_data_dir: Path,
    unambiguous_alias_map: dict[str, str],
    warnings: WarningLogger,
) -> dict[str, Any]:
    """无损提取艾莫四作 408 册剧本与 29 卷逆向坍塌机密文件。"""
    catalog_files = [
        elmo_data_dir / "lib.js",
        elmo_data_dir / "nc" / "lib_nc.js",
        elmo_data_dir / "rc" / "lib_rc.js",
    ]
    books_meta: list[dict[str, Any]] = []
    for cat_path in catalog_files:
        items = extract_first_json(cat_path.read_text(encoding="utf-8"))
        books_meta.extend(items)

    year_hints = _load_confirmed_year_hints(elmo_data_dir)
    tw_attached_lines = 0
    total_docs = 0
    total_secs = 0
    total_units = 0
    per_work_counts: dict[str, dict[str, int]] = {}

    for book_idx, meta in enumerate(books_meta):
        book_id = str(meta["id"])
        work = str(meta.get("g", "gfl1"))
        category = str(meta.get("c", "main"))
        doc_type = "confidential_file" if book_id == "rc-secret" else "script"
        book_slug = _slugify(book_id)
        doc_id = f"{work}:{category}:{book_slug}"

        book_path = elmo_data_dir / "b" / f"{book_id}.js"
        book_data = _load_book_payload(elmo_data_dir, book_id, warnings)
        tw_map = _load_tw_overrides(elmo_data_dir, book_id)

        t_arr = book_data.get("t") or meta.get("t") or [book_id]
        title_dict = {
            SLOT_LANGS[i]: t_arr[i]
            for i in range(min(len(t_arr), 4))
            if isinstance(t_arr[i], str) and t_arr[i].strip()
        }
        title_cn = title_dict.get("cn") or title_dict.get("en") or book_id
        doc_lang_primary = "zh" if "cn" in title_dict else "en"
        year_hint = year_hints.get(book_id)

        doc_meta = {
            "elmo_book_id": book_id,
            "order": meta.get("o"),
            "sp": meta.get("sp"),
            "declared_lines": meta.get("n"),
            "coverage": meta.get("cov"),
            "catalog_index": book_idx,
            "is_rc_secret": book_id == "rc-secret",
        }
        conn.execute(
            """
            INSERT OR REPLACE INTO documents (
                doc_id, work, doc_type, title_cn, title_json, canon_tier,
                lang_primary, draft_family, is_primary_in_family, release_ver,
                status, superseded_by, canonical_cluster_id, source_path, source_sha256, meta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                doc_id,
                work,
                doc_type,
                title_cn,
                json.dumps(title_dict, ensure_ascii=False),
                10,
                doc_lang_primary,
                None,
                1,
                None,
                "active",
                None,
                None,
                str(book_path),
                sha256_file(book_path),
                json.dumps(doc_meta, ensure_ascii=False),
            ),
        )
        upsert_external_id_map(
            conn,
            external_source="elmo_lib",
            external_id=book_id,
            internal_table="documents",
            internal_id=doc_id,
            meta={"work": work, "category": category},
        )
        if year_hint is not None:
            upsert_tag_assertion(
                conn,
                assertion_id=f"assert:doc:{doc_id}:core.story_year_min",
                target_table="documents",
                target_id=doc_id,
                tag_name="core.story_year_min",
                tag_value=int(year_hint),
                source="elmo_confirmed_timeline",
                priority=60,
                reason="confirmed timeline year hint",
            )
            upsert_tag_assertion(
                conn,
                assertion_id=f"assert:doc:{doc_id}:core.story_year_max",
                target_table="documents",
                target_id=doc_id,
                tag_name="core.story_year_max",
                tag_value=int(year_hint),
                source="elmo_confirmed_timeline",
                priority=60,
                reason="confirmed timeline year hint",
            )
        total_docs += 1

        sec_rows: list[tuple[Any, ...]] = []
        unit_rows: list[tuple[Any, ...]] = []

        for ci, ch in enumerate(book_data.get("ch", [])):
            ch_t = ch.get("t") or [f"Chapter {ci + 1}"]
            ch_titles = {
                SLOT_LANGS[i]: ch_t[i]
                for i in range(min(len(ch_t), 4))
                if isinstance(ch_t[i], str) and ch_t[i].strip()
            }
            ch_title_cn = ch_titles.get("cn") or ch_titles.get("en") or f"Chapter {ci + 1}"
            sec_id = f"{doc_id}:ch{ci:03d}"

            # 保留文本定位与 CG 引用指针（仅记录相对路径，不加载二进制）
            sec_meta: dict[str, Any] = {}
            if ch.get("src") is not None:
                sec_meta["src"] = ch["src"]
            if ch.get("no") is not None:
                sec_meta["no"] = ch["no"]
            if ch.get("d") is not None:
                sec_meta["d"] = ch["d"]
            sc_val = ch.get("sc")
            if isinstance(sc_val, dict):
                refs = sorted({str(v).strip() for v in sc_val.values() if str(v or "").strip()})
                if refs:
                    sec_meta["cg_refs"] = refs
            elif isinstance(sc_val, list):
                refs = sorted({str(v).strip() for v in sc_val if str(v or "").strip()})
                if refs:
                    sec_meta["cg_refs"] = refs

            sec_rows.append(
                (
                    sec_id,
                    doc_id,
                    None,
                    ci + 1,
                    ch_title_cn,
                    json.dumps(ch_titles, ensure_ascii=False),
                    f"{book_id}#ch{ci}",
                    json.dumps(sec_meta, ensure_ascii=False),
                )
            )
            total_secs += 1

            sp_table: list[list[str]] = ch.get("sp") or []
            tw_ch = tw_map.get(str(ci), {}) if isinstance(tw_map, dict) else {}
            lines = ch.get("l") or []

            for li, row in enumerate(lines):
                if not isinstance(row, list) or len(row) < 4:
                    warnings.warn(
                        "elmo_scripts",
                        "malformed_line_row",
                        f"{book_id} ch{ci} line{li} 结构异常",
                        source_path=str(book_path),
                    )
                    continue

                sp_idx = row[0]
                flag = int(row[1]) if len(row) > 1 and row[1] is not None else 0

                speaker_raw: str | None = None
                entity_id: str | None = None
                if isinstance(sp_idx, int) and sp_idx >= 0 and sp_idx < len(sp_table):
                    sp_entry = sp_table[sp_idx]
                    if isinstance(sp_entry, list):
                        for s_slot in PRIMARY_SLOT_ORDER:
                            if s_slot < len(sp_entry) and (sp_entry[s_slot] or "").strip():
                                speaker_raw = str(sp_entry[s_slot]).strip()
                                break
                        for cand in sp_entry:
                            if isinstance(cand, str) and cand.strip():
                                eid = unambiguous_alias_map.get(_normalize_alias_key(cand))
                                if eid:
                                    entity_id = eid
                                    break
                elif isinstance(sp_idx, int) and sp_idx != -1:
                    warnings.warn(
                        "elmo_scripts",
                        "unexpected_speaker_index",
                        f"{book_id} ch{ci} line{li} 异常说话人下标 {sp_idx}",
                        source_path=str(book_path),
                    )

                if flag == 1:
                    unit_type = "choice"
                elif flag == 2:
                    unit_type = "battle"
                elif sp_idx == -1:
                    unit_type = "narration"
                else:
                    unit_type = "dialogue"

                choice_target: int | None = None
                if len(row) > 6 and row[6] is not None:
                    try:
                        choice_target = int(row[6])
                    except (TypeError, ValueError):
                        choice_target = None

                # [en, cn, ja, ko] 对应 row[2..5]
                slot_texts: dict[str, str] = {}
                for offset, lc in enumerate(SLOT_LANGS):
                    col = 2 + offset
                    if col < len(row) and isinstance(row[col], str) and row[col] != "":
                        slot_texts[lc] = row[col]

                if not slot_texts:
                    warnings.warn(
                        "elmo_scripts",
                        "empty_script_line",
                        f"{book_id} ch{ci} line{li} 四语槽位均为空",
                        source_path=str(book_path),
                    )
                    continue

                p_lc = next(
                    (SLOT_LANGS[s] for s in PRIMARY_SLOT_ORDER if SLOT_LANGS[s] in slot_texts),
                    next(iter(slot_texts.keys())),
                )
                text_primary = slot_texts[p_lc]
                translations = {lc: val for lc, val in slot_texts.items() if lc != p_lc}
                if isinstance(tw_ch, dict) and str(li) in tw_ch and tw_ch[str(li)]:
                    translations["tw"] = str(tw_ch[str(li)])
                    tw_attached_lines += 1

                record_id = f"{work}:{category}:{book_slug}:ch{ci:03d}:u{li:05d}"
                unit_rows.append(
                    (
                        record_id,
                        doc_id,
                        sec_id,
                        li + 1,
                        unit_type,
                        speaker_raw,
                        entity_id,
                        choice_target,
                        _lang_iso(p_lc),
                        text_primary,
                        json.dumps(translations, ensure_ascii=False),
                        year_hint,
                        10,
                        "active",
                        None,
                        1,
                    )
                )
                total_units += 1

        conn.executemany(
            """
            INSERT OR REPLACE INTO sections (
                section_id, doc_id, parent_section_id, section_order,
                title_cn, title_json, source_ref, meta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            sec_rows,
        )
        conn.executemany(
            """
            INSERT OR REPLACE INTO raw_units (
                record_id, doc_id, section_id, unit_order, unit_type,
                speaker_raw, entity_id, choice_target_order, lang_primary,
                text_primary, translations_json, story_year_hint,
                canon_tier, status, superseded_by, index_in_rag
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            unit_rows,
        )

        st = per_work_counts.setdefault(work, {"documents": 0, "sections": 0, "raw_units": 0})
        st["documents"] += 1
        st["sections"] += len(sec_rows)
        st["raw_units"] += len(unit_rows)

    append_changelog(conn, "documents", "elmo:scripts_408:batch", "insert")
    conn.commit()
    return {
        "documents": total_docs,
        "sections": total_secs,
        "raw_units": total_units,
        "tw_attached_lines": tw_attached_lines,
        "by_work": per_work_counts,
    }
