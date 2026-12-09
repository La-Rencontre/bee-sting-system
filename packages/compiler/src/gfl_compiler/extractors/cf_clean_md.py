"""《机密文件 1/2/3》Colab 视觉重排中文 Markdown 补录器。"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from gfl_compiler.db.sqlite_store import (
    WarningLogger,
    append_changelog,
    sha256_file,
    upsert_external_id_map,
    upsert_tag_assertion,
)

VOL_SPECS = (
    ("cf1", 22, "格里芬内部机密档案 1（中文视觉OCR精排版）", "artbook_v1_confidential_files"),
    (
        "cf2",
        21,
        "少女前线官方公式设定集 2 内部机密档案（中文视觉OCR精排版）",
        "artbook_v2_confidential_files",
    ),
    (
        "cf3",
        20,
        "少女前线官方设定集 3 内部机密档案（中文视觉OCR精排版）",
        "artbook_v3_confidential_files",
    ),
)


def _slugify(text: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", text.strip()).strip("_").lower()
    return cleaned[:40] or "sec"


def _parse_clean_md(md_text: str) -> list[tuple[str, list[str]]]:
    """按 Markdown #/## 标题切分章节与正文段落（保留 <!-- source_page --> 元定位）。"""
    sections: list[tuple[str, list[str]]] = []
    cur_title = "正文导言"
    cur_paras: list[str] = []
    buf: list[str] = []

    def flush_buf() -> None:
        if buf:
            joined = "\n".join(buf).strip()
            if joined:
                cur_paras.append(joined)
            buf.clear()

    for line in md_text.splitlines():
        s = line.strip()
        if not s:
            flush_buf()
            continue
        if s.startswith("<!-- source_page:"):
            flush_buf()
            continue
        m_h = re.match(r"^(#{1,3})\s+(.+)$", s)
        if m_h and len(m_h.group(1)) <= 2:
            flush_buf()
            if cur_paras:
                sections.append((cur_title, list(cur_paras)))
                cur_paras.clear()
            cur_title = m_h.group(2).strip()
            continue
        buf.append(line.rstrip())

    flush_buf()
    if cur_paras:
        sections.append((cur_title, cur_paras))
    return sections


def extract_cf_clean_md(
    conn: sqlite3.Connection,
    *,
    intermediate_dir: Path,
    warnings: WarningLogger,
) -> dict[str, Any]:
    """扫描 data/intermediate/{cf1,cf2,cf3}_cn_clean.md 并幂等回填至 ledger.db。"""
    imported: dict[str, Any] = {}
    skipped: list[str] = []

    for vol, tier, title_cn, cluster_id in VOL_SPECS:
        md_path = intermediate_dir / f"{vol}_cn_clean.md"
        if not md_path.exists():
            skipped.append(vol)
            warnings.warn(
                "cf_clean_md",
                "cf_clean_md_not_ready",
                f"尚未就位 {md_path.name}，跳过该卷中文 OCR 补录（等待 Colab 运行后回填）",
                source_path=str(md_path),
            )
            continue

        raw_text = md_path.read_text(encoding="utf-8")
        sections = _parse_clean_md(raw_text)
        doc_id = f"artbook:{vol.replace('cf', 'v')}:cn"
        doc_sha = sha256_file(md_path)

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
                title_cn,
                json.dumps({"cn": title_cn}, ensure_ascii=False),
                tier,
                "zh",
                None,
                1,
                f"artbook_{vol}_cn_ocr",
                "active",
                None,
                cluster_id,
                str(md_path),
                doc_sha,
                json.dumps({"role": "canonical_cn_ocr"}, ensure_ascii=False),
            ),
        )

        # 将同聚类（或同 canon_tier 的英文对照文档）index_in_rag 降为 0，避免双语重复向量化
        en_sibling_rows = conn.execute(
            """
            SELECT doc_id FROM documents
            WHERE work = 'artbook' AND canon_tier = ? AND lang_primary = 'en'
            """,
            (tier,),
        ).fetchall()
        conn.execute(
            """
            UPDATE raw_units SET index_in_rag = 0
            WHERE doc_id IN (
                SELECT doc_id FROM documents
                WHERE work = 'artbook' AND canon_tier = ? AND lang_primary = 'en'
            )
            """,
            (tier,),
        )
        conn.execute(
            """
            UPDATE documents SET canonical_cluster_id = ?
            WHERE work = 'artbook' AND canon_tier = ?
            """,
            (cluster_id, tier),
        )
        upsert_external_id_map(
            conn,
            external_source="cf_ocr_md",
            external_id=vol,
            internal_table="documents",
            internal_id=doc_id,
            meta={"cluster_id": cluster_id, "canon_tier": tier},
        )
        upsert_tag_assertion(
            conn,
            assertion_id=f"assert:doc:{doc_id}:core.canonical_cluster_id",
            target_table="documents",
            target_id=doc_id,
            tag_name="core.canonical_cluster_id",
            tag_value=cluster_id,
            source="cf_clean_md_extractor",
            priority=80,
            reason="canonical Chinese OCR edition",
        )
        for (en_doc_id,) in en_sibling_rows:
            upsert_tag_assertion(
                conn,
                assertion_id=f"assert:doc:{en_doc_id}:sys.index_in_rag",
                target_table="documents",
                target_id=str(en_doc_id),
                tag_name="sys.index_in_rag",
                tag_value=False,
                source="cf_clean_md_extractor",
                priority=85,
                reason="superseded_by_cn_ocr_in_canonical_cluster",
            )
            upsert_tag_assertion(
                conn,
                assertion_id=f"assert:doc:{en_doc_id}:core.canonical_cluster_id",
                target_table="documents",
                target_id=str(en_doc_id),
                tag_name="core.canonical_cluster_id",
                tag_value=cluster_id,
                source="cf_clean_md_extractor",
                priority=80,
            )

        sec_rows: list[tuple[Any, ...]] = []
        unit_rows: list[tuple[Any, ...]] = []
        u_idx = 0
        for s_order, (sec_title, paras) in enumerate(sections, 1):
            sec_slug = _slugify(sec_title)
            sec_id = f"{doc_id}:s{s_order:02d}_{sec_slug}"
            sec_rows.append(
                (
                    sec_id,
                    doc_id,
                    None,
                    s_order,
                    sec_title,
                    json.dumps({"cn": sec_title}, ensure_ascii=False),
                    md_path.name,
                    "{}",
                )
            )
            for p_txt in paras:
                u_idx += 1
                unit_rows.append(
                    (
                        f"artbook:{vol.replace('cf', 'v')}:cn:s{s_order:02d}:u{u_idx:04d}",
                        doc_id,
                        sec_id,
                        u_idx,
                        "prose",
                        None,
                        None,
                        None,
                        "zh",
                        p_txt,
                        "{}",
                        None,
                        tier,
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
        append_changelog(conn, "documents", doc_id, "upsert")
        imported[vol] = {"doc_id": doc_id, "sections": len(sec_rows), "raw_units": len(unit_rows)}

    conn.commit()
    return {"imported": imported, "skipped": skipped}
