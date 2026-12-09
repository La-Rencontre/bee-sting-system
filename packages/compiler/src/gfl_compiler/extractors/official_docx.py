"""官方机密文件英文版 (CF1/CF2) 与 2013 版《面包房少女》清洗提取器。"""

from __future__ import annotations

import io
import json
import re
import sqlite3
import zipfile
from pathlib import Path
from typing import Any

import docx

from gfl_compiler.db.sqlite_store import (
    WarningLogger,
    append_changelog,
    sha256_bytes,
    sha256_file,
)


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", value.strip()).strip("_").lower()
    return cleaned[:48] or "sec"


def _iter_docx_paragraphs(doc: docx.document.Document) -> list[str]:
    return [p.text.strip() for p in doc.paragraphs if p.text.strip()]


def _extract_cf1_en(
    conn: sqlite3.Connection,
    docx_path: Path,
    warnings: WarningLogger,
) -> dict[str, int]:
    """提取 Confidential Files.docx (canon_tier=22, 设 1 英文核验参考源)。"""
    doc = docx.Document(docx_path)
    paras = _iter_docx_paragraphs(doc)
    doc_id = "artbook:v1:en"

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
            "artbook",
            "confidential_file",
            "格里芬内部机密档案 1（英文对照与核验源）",
            json.dumps(
                {
                    "en": "Griffin Confidential Files Vol.1",
                    "cn": "格里芬内部机密档案 1（英文对照与核验源）",
                },
                ensure_ascii=False,
            ),
            22,
            "en",
            None,
            1,
            "artbook_v1",
            "active",
            None,
            "artbook_v1_confidential_files",
            str(docx_path),
            sha256_file(docx_path),
            json.dumps(
                {"role": "en_reference_and_verification", "canonical_target": "cf1_cn_clean.md"},
                ensure_ascii=False,
            ),
        ),
    )

    heading_pat = re.compile(
        r"^(?:\d+\.\s+.+|The (?:Era|First|Second)\b.+)$",
        re.IGNORECASE,
    )

    sec_rows: list[tuple[Any, ...]] = []
    unit_rows: list[tuple[Any, ...]] = []
    current_sec_id = f"{doc_id}:intro"
    current_sec_title = "Preface / Overview"
    current_sec_slug = "intro"
    sec_order = 1
    sec_rows.append(
        (
            current_sec_id,
            doc_id,
            None,
            sec_order,
            current_sec_title,
            json.dumps({"en": current_sec_title}, ensure_ascii=False),
            docx_path.name,
            "{}",
        )
    )

    unit_idx = 0
    for text in paras:
        if len(text) < 120 and heading_pat.match(text):
            sec_order += 1
            current_sec_slug = _slugify(text)
            current_sec_id = f"{doc_id}:s{sec_order:02d}_{current_sec_slug}"
            current_sec_title = text
            sec_rows.append(
                (
                    current_sec_id,
                    doc_id,
                    None,
                    sec_order,
                    current_sec_title,
                    json.dumps({"en": current_sec_title}, ensure_ascii=False),
                    f"{docx_path.name}#s{sec_order:02d}",
                    "{}",
                )
            )
            continue

        unit_idx += 1
        unit_rows.append(
            (
                f"artbook:v1:en:{current_sec_slug}:u{unit_idx:04d}",
                doc_id,
                current_sec_id,
                unit_idx,
                "prose",
                None,
                None,
                None,
                "en",
                text,
                "{}",
                None,
                22,
                "active",
                None,
                1,
            )
        )

    if not unit_rows:
        warnings.warn("official_docx", "empty_cf1_en", "Confidential Files.docx 未提取到任何正文")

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
    append_changelog(conn, "documents", doc_id, "insert")
    return {"documents": 1, "sections": len(sec_rows), "raw_units": len(unit_rows)}


def _extract_cf2_en_zip(
    conn: sqlite3.Connection,
    zip_path: Path,
    warnings: WarningLogger,
) -> dict[str, int]:
    """提取 Confidential Files 2 英文版 5 份 DOCX (canon_tier=21, 核验对照源)。"""
    heading_pat = re.compile(
        r"^(?:Chapter\s+\d+\s*:|Section\s+\d+\s*:|Appendix\s+[A-Z]\s*:|"
        r"Epilogue\s*:|FM\s+\d|File\s+(?:Number|No\.|Name|Title)\b)",
        re.IGNORECASE,
    )
    docs_n = 0
    secs_n = 0
    units_n = 0

    with zipfile.ZipFile(zip_path) as zf:
        entries = sorted(
            [i for i in zf.infolist() if not i.is_dir() and i.filename.lower().endswith(".docx")],
            key=lambda x: x.filename,
        )
        for ch_idx, info in enumerate(entries, 1):
            raw_bytes = zf.read(info)
            doc = docx.Document(io.BytesIO(raw_bytes))
            paras = _iter_docx_paragraphs(doc)
            base_title = Path(info.filename).stem
            doc_id = f"artbook:v2:en:ch{ch_idx:02d}"
            cluster_id = f"artbook_v2_ch{ch_idx:02d}"

            conn.execute(
                """
                INSERT OR REPLACE INTO documents (
                    doc_id, work, doc_type, title_cn, title_json, canon_tier,
                    lang_primary, draft_family, is_primary_in_family, release_ver,
                    status, superseded_by, canonical_cluster_id, source_path,
                    source_sha256, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc_id,
                    "artbook",
                    "confidential_file",
                    f"设2英文对照：{base_title}",
                    json.dumps({"en": base_title}, ensure_ascii=False),
                    21,
                    "en",
                    None,
                    1,
                    "artbook_v2",
                    "active",
                    None,
                    cluster_id,
                    f"{zip_path}::{info.filename}",
                    sha256_bytes(raw_bytes),
                    json.dumps(
                        {
                            "role": "en_reference_and_verification",
                            "zip_entry": info.filename,
                            "canonical_target": "cf2_cn_clean.md",
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
            docs_n += 1

            sec_rows: list[tuple[Any, ...]] = []
            unit_rows: list[tuple[Any, ...]] = []
            sec_order = 1
            cur_sec_slug = "head"
            cur_sec_id = f"{doc_id}:s{sec_order:02d}_{cur_sec_slug}"
            sec_rows.append(
                (
                    cur_sec_id,
                    doc_id,
                    None,
                    sec_order,
                    base_title,
                    json.dumps({"en": base_title}, ensure_ascii=False),
                    info.filename,
                    "{}",
                )
            )
            unit_idx = 0
            for text in paras:
                if len(text) < 120 and heading_pat.match(text):
                    sec_order += 1
                    cur_sec_slug = _slugify(text)
                    cur_sec_id = f"{doc_id}:s{sec_order:02d}_{cur_sec_slug}"
                    sec_rows.append(
                        (
                            cur_sec_id,
                            doc_id,
                            None,
                            sec_order,
                            text,
                            json.dumps({"en": text}, ensure_ascii=False),
                            f"{info.filename}#s{sec_order:02d}",
                            "{}",
                        )
                    )
                    # File 元信息头保留原文条目，同时切节便于定位
                    if not text.lower().startswith("file "):
                        continue

                unit_idx += 1
                unit_rows.append(
                    (
                        f"artbook:v2:en:ch{ch_idx:02d}_{cur_sec_slug}:u{unit_idx:04d}",
                        doc_id,
                        cur_sec_id,
                        unit_idx,
                        "prose",
                        None,
                        None,
                        None,
                        "en",
                        text,
                        "{}",
                        None,
                        21,
                        "active",
                        None,
                        1,
                    )
                )

            if not unit_rows:
                warnings.warn(
                    "official_docx",
                    "empty_cf2_en_docx",
                    f"{info.filename} 未提取到任何正文",
                    source_path=str(zip_path),
                )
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
            append_changelog(conn, "documents", doc_id, "insert")
            secs_n += len(sec_rows)
            units_n += len(unit_rows)

    return {"documents": docs_n, "sections": secs_n, "raw_units": units_n}


def _extract_bakery_girl_docx(
    conn: sqlite3.Connection,
    docx_path: Path,
    warnings: WarningLogger,
) -> dict[str, Any]:
    """提取 2013 原版 Bakery Girl.docx：彻底剥离 25+ 处噪音并拆分为剧本与 10 节机密文件。"""
    doc = docx.Document(docx_path)
    paras = _iter_docx_paragraphs(doc)
    file_sha = sha256_file(docx_path)

    chapter_pat = re.compile(
        r"^(?:PROLOGUE|CHAPTER\s+\d+\b.*|BAD END|NORMAL END|GOOD END)$",
        re.IGNORECASE,
    )
    cf_sec_pat = re.compile(r"^\d+\.\s+.+$")
    noise_header_pat = re.compile(
        r"^(?:NOTICE|MOVEMENT TUTORIAL|ATTACK TUTORIAL|ITEM SYNTHESIS TUTORIAL|"
        r"TERRAIN DESCRIPTIONS)$",
        re.IGNORECASE,
    )
    dialogue_pat = re.compile(r"^([A-Za-z][A-Za-z0-9\s\.\-\?\']{0,25}):\s+(.+)$")
    stage_pat = re.compile(r"^\(.+\)$")
    tl_note_inline_pat = re.compile(r"\(TL Note:[^)]*\)", re.IGNORECASE)
    url_pat = re.compile(r"https?://\S+", re.IGNORECASE)

    # 先寻找 PROLOGUE 与 CONFIDENTIAL FILES 的精确切分锚点
    prologue_idx = next((i for i, t in enumerate(paras) if t.upper() == "PROLOGUE"), 0)
    cf_idx = next((i for i, t in enumerate(paras) if t.upper() == "CONFIDENTIAL FILES"), len(paras))

    stripped_stats = {
        "pre_prologue_lines": prologue_idx,
        "noise_blocks_stripped": 0,
        "noise_lines_skipped": prologue_idx,
        "tl_notes_stripped": 0,
        "terrain_lines_stripped": 0,
    }

    # --- 1) 剧本部分 (canon_tier=25) ---
    script_doc_id = "legacy:bakery_2013:script"
    conn.execute(
        """
        INSERT OR REPLACE INTO documents (
            doc_id, work, doc_type, title_cn, title_json, canon_tier,
            lang_primary, draft_family, is_primary_in_family, release_ver,
            status, superseded_by, canonical_cluster_id, source_path, source_sha256, meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            script_doc_id,
            "bakery_legacy",
            "script",
            "2013原版《面包房少女》剧本（英文清洗版）",
            json.dumps(
                {"en": "Operation Bakery Girl (2013 Script)", "cn": "2013原版《面包房少女》剧本"},
                ensure_ascii=False,
            ),
            25,
            "en",
            None,
            1,
            "2013_legacy",
            "active",
            None,
            None,
            str(docx_path),
            file_sha,
            json.dumps({"role": "remaked_legacy_script"}, ensure_ascii=False),
        ),
    )

    script_secs: list[tuple[Any, ...]] = []
    script_units: list[tuple[Any, ...]] = []
    sec_order = 0
    cur_sec_id = ""
    cur_sec_slug = "prologue"
    unit_idx = 0
    in_noise_block = False
    in_terrain_block = False

    for idx in range(prologue_idx, cf_idx):
        line = paras[idx]
        if in_terrain_block:
            stripped_stats["terrain_lines_stripped"] += 1
            stripped_stats["noise_lines_skipped"] += 1
            continue

        if noise_header_pat.match(line):
            stripped_stats["noise_blocks_stripped"] += 1
            stripped_stats["noise_lines_skipped"] += 1
            if line.upper() == "TERRAIN DESCRIPTIONS":
                in_terrain_block = True
            else:
                in_noise_block = True
            continue

        if in_noise_block:
            # 遇到章节、对话或括号舞台旁白即恢复正剧解析
            if chapter_pat.match(line) or dialogue_pat.match(line) or stage_pat.match(line):
                in_noise_block = False
            else:
                stripped_stats["noise_lines_skipped"] += 1
                continue

        if url_pat.search(line):
            stripped_stats["noise_lines_skipped"] += 1
            continue

        if tl_note_inline_pat.search(line):
            stripped_stats["tl_notes_stripped"] += 1
            line = tl_note_inline_pat.sub("", line).strip()
            if not line:
                stripped_stats["noise_lines_skipped"] += 1
                continue

        if chapter_pat.match(line):
            sec_order += 1
            cur_sec_slug = _slugify(line)
            cur_sec_id = f"{script_doc_id}:{cur_sec_slug}"
            script_secs.append(
                (
                    cur_sec_id,
                    script_doc_id,
                    None,
                    sec_order,
                    line,
                    json.dumps({"en": line}, ensure_ascii=False),
                    f"{docx_path.name}#{line}",
                    "{}",
                )
            )
            continue

        if not cur_sec_id:
            sec_order += 1
            cur_sec_id = f"{script_doc_id}:prologue"
            script_secs.append(
                (cur_sec_id, script_doc_id, None, sec_order, "PROLOGUE", "{}", docx_path.name, "{}")
            )

        m_dlg = dialogue_pat.match(line)
        if m_dlg:
            speaker_raw: str | None = m_dlg.group(1).strip()
            clean_text = m_dlg.group(2).strip()
            unit_type = "dialogue"
        else:
            speaker_raw = None
            clean_text = line
            unit_type = "narration"

        unit_idx += 1
        script_units.append(
            (
                f"legacy:bakery_2013:script:{cur_sec_slug}:u{unit_idx:04d}",
                script_doc_id,
                cur_sec_id,
                unit_idx,
                unit_type,
                speaker_raw,
                None,
                None,
                "en",
                clean_text,
                "{}",
                None,
                25,
                "active",
                None,
                1,
            )
        )

    conn.executemany(
        """
        INSERT OR REPLACE INTO sections (
            section_id, doc_id, parent_section_id, section_order,
            title_cn, title_json, source_ref, meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        script_secs,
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
        script_units,
    )
    append_changelog(conn, "documents", script_doc_id, "insert")

    # --- 2) 机密文件部分 (canon_tier=25, 与设 1 对照聚类) ---
    cf_doc_id = "legacy:bakery_2013:confidential_files"
    conn.execute(
        """
        INSERT OR REPLACE INTO documents (
            doc_id, work, doc_type, title_cn, title_json, canon_tier,
            lang_primary, draft_family, is_primary_in_family, release_ver,
            status, superseded_by, canonical_cluster_id, source_path, source_sha256, meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cf_doc_id,
            "bakery_legacy",
            "confidential_file",
            "2013原版《面包房少女》机密文件（10节）",
            json.dumps({"en": "Bakery Girl Confidential Files (1-10)"}, ensure_ascii=False),
            25,
            "en",
            None,
            1,
            "2013_legacy",
            "active",
            None,
            "artbook_v1_confidential_files",
            str(docx_path),
            file_sha,
            json.dumps({"role": "remaked_legacy_cf_comparison"}, ensure_ascii=False),
        ),
    )

    cf_secs: list[tuple[Any, ...]] = []
    cf_units: list[tuple[Any, ...]] = []
    cf_sec_order = 0
    cur_cf_sec_id = ""
    cur_cf_slug = "cf_01"
    cf_unit_idx = 0

    for idx in range(cf_idx + 1, len(paras)):
        line = paras[idx]
        if url_pat.search(line):
            stripped_stats["noise_lines_skipped"] += 1
            continue
        if tl_note_inline_pat.search(line):
            stripped_stats["tl_notes_stripped"] += 1
            line = tl_note_inline_pat.sub("", line).strip()
            if not line:
                continue

        if cf_sec_pat.match(line) and len(line) < 120:
            cf_sec_order += 1
            cur_cf_slug = _slugify(line)
            cur_cf_sec_id = f"{cf_doc_id}:s{cf_sec_order:02d}_{cur_cf_slug}"
            cf_secs.append(
                (
                    cur_cf_sec_id,
                    cf_doc_id,
                    None,
                    cf_sec_order,
                    line,
                    json.dumps({"en": line}, ensure_ascii=False),
                    f"{docx_path.name}#CF-{cf_sec_order}",
                    "{}",
                )
            )
            continue

        if not cur_cf_sec_id:
            cf_sec_order += 1
            cur_cf_sec_id = f"{cf_doc_id}:s01_intro"
            cf_secs.append(
                (cur_cf_sec_id, cf_doc_id, None, 1, "CF Section 1", "{}", docx_path.name, "{}")
            )

        cf_unit_idx += 1
        cf_units.append(
            (
                f"legacy:bakery_2013:cf:{cur_cf_slug}:u{cf_unit_idx:04d}",
                cf_doc_id,
                cur_cf_sec_id,
                cf_unit_idx,
                "prose",
                None,
                None,
                None,
                "en",
                line,
                "{}",
                None,
                25,
                "active",
                None,
                1,
            )
        )

    conn.executemany(
        """
        INSERT OR REPLACE INTO sections (
            section_id, doc_id, parent_section_id, section_order,
            title_cn, title_json, source_ref, meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        cf_secs,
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
        cf_units,
    )
    append_changelog(conn, "documents", cf_doc_id, "insert")

    warnings.warn(
        "official_docx",
        "bakery_girl_noise_stripped",
        "已完成 Bakery Girl.docx 搬运链接、教程块、地形说明与 TL Note 剥离",
        source_path=str(docx_path),
        details=stripped_stats,
    )

    return {
        "documents": 2,
        "sections": len(script_secs) + len(cf_secs),
        "raw_units": len(script_units) + len(cf_units),
        "script_sections": len(script_secs),
        "script_units": len(script_units),
        "cf_sections": len(cf_secs),
        "cf_units": len(cf_units),
        "stripped_stats": stripped_stats,
    }


def extract_official_docx(
    conn: sqlite3.Connection,
    *,
    artbook_v1_en_docx: Path,
    artbook_v2_en_zip: Path,
    bakery_girl_en_docx: Path,
    warnings: WarningLogger,
) -> dict[str, Any]:
    """统一提取设 1 英文、设 2 英文 5 DOCX 与 2013 原版面包房英文 DOCX。"""
    s_cf1 = _extract_cf1_en(conn, artbook_v1_en_docx, warnings)
    s_cf2 = _extract_cf2_en_zip(conn, artbook_v2_en_zip, warnings)
    s_bg = _extract_bakery_girl_docx(conn, bakery_girl_en_docx, warnings)
    conn.commit()
    return {
        "cf1_en": s_cf1,
        "cf2_en": s_cf2,
        "bakery_legacy": s_bg,
    }
