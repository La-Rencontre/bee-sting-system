"""泄露情报图 Colab VLM 语义解析回填器 (`leak_maps_captions.json` -> `ledger.db`)。"""

from __future__ import annotations

import json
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


def extract_media_captions(
    conn: sqlite3.Connection,
    *,
    captions_json_path: Path,
    warnings: WarningLogger,
) -> dict[str, Any]:
    """将 Colab VLM 输出的 leak_maps_captions.json 回填 media_assets 并投影进可检索单元。"""
    if not captions_json_path.exists():
        warnings.warn(
            "media_captions",
            "leak_maps_captions_not_ready",
            f"尚未就位 {captions_json_path.name}，跳过情报图 VLM 回填（等待 Colab 运行后补录）",
            source_path=str(captions_json_path),
        )
        return {"status": "skipped", "updated_assets": 0, "raw_units": 0}

    payload = json.loads(captions_json_path.read_text(encoding="utf-8"))
    items = payload.get("items", payload) if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise ValueError(f"不支持的 leak_maps_captions.json 结构: {type(items)}")

    doc_id = "leak:media_captions:vlm"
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
            "leak",
            "media_caption",
            "内部泄露情报图与战役态势图视觉解析汇编",
            json.dumps({"cn": "内部泄露情报图与战役态势图视觉解析汇编"}, ensure_ascii=False),
            40,
            "zh",
            "leak_media_captions",
            1,
            "vlm_batch_v1",
            "active",
            None,
            None,
            str(captions_json_path),
            sha256_file(captions_json_path),
            json.dumps({"role": "vlm_visual_captions"}, ensure_ascii=False),
        ),
    )

    sec_id = f"{doc_id}:all"
    conn.execute(
        """
        INSERT OR REPLACE INTO sections (
            section_id, doc_id, parent_section_id, section_order,
            title_cn, title_json, source_ref, meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (sec_id, doc_id, None, 1, "53张情报图结构化解析", "{}", captions_json_path.name, "{}"),
    )

    asset_rows = conn.execute(
        "SELECT asset_id, relative_path, meta_json FROM media_assets"
    ).fetchall()
    by_asset_id: dict[str, str] = {}
    by_rel_path: dict[str, str] = {}
    by_filename: dict[str, str] = {}
    for a_id, rel_p, m_raw in asset_rows:
        a_id_s = str(a_id)
        rel_s = str(rel_p)
        by_asset_id[a_id_s] = rel_s
        by_rel_path[rel_s] = a_id_s
        by_filename[Path(rel_s).name] = a_id_s
        try:
            meta_obj = json.loads(m_raw or "{}")
            for dup_p in meta_obj.get("duplicate_paths") or []:
                by_rel_path[str(dup_p)] = a_id_s
                by_filename[Path(str(dup_p)).name] = a_id_s
        except json.JSONDecodeError:
            pass

    updated = 0
    unit_rows: list[tuple[Any, ...]] = []
    for idx, entry in enumerate(items, 1):
        vlm = entry.get("vlm_result") if isinstance(entry.get("vlm_result"), dict) else entry
        asset_id = str(entry.get("asset_id") or "").strip()
        rel_candidate = str(
            entry.get("relative_path") or entry.get("filename") or vlm.get("filename") or ""
        ).strip()
        if not asset_id and rel_candidate:
            asset_id = (
                by_rel_path.get(rel_candidate) or by_filename.get(Path(rel_candidate).name) or ""
            )
        if not asset_id:
            warnings.warn(
                "media_captions",
                "unmatched_caption_asset",
                f"第 {idx} 条 VLM 解析记录无法匹配 media_assets（filename={rel_candidate}）",
                source_path=str(captions_json_path),
            )
            continue

        rel_path = by_asset_id.get(asset_id) or rel_candidate
        summary_cn = str(vlm.get("rag_search_summary_cn") or "").strip()
        image_type = str(vlm.get("image_type") or "情报图").strip()
        title_in_image = str(vlm.get("title_cn") or vlm.get("title_in_image") or "").strip()
        time_period_hint = str(vlm.get("era_or_date") or vlm.get("time_period_hint") or "").strip()
        factions = vlm.get("factions") or []
        locations = vlm.get("locations") or []
        mil_units = vlm.get("military_units_and_arrows") or []
        visible_texts = vlm.get("ocr_visible_text") or vlm.get("ocr_all_visible_texts") or []

        conn.execute(
            """
            UPDATE media_assets
            SET vlm_caption_json = ?, vlm_summary_cn = ?
            WHERE asset_id = ?
            """,
            (json.dumps(vlm, ensure_ascii=False), summary_cn, asset_id),
        )
        upsert_external_id_map(
            conn,
            external_source="leak_vlm_captions",
            external_id=rel_candidate or asset_id,
            internal_table="media_assets",
            internal_id=asset_id,
            meta={"relative_path": rel_path},
        )
        updated += 1

        if summary_cn or visible_texts or locations or mil_units:
            parts = [f"[{image_type} | {rel_path}]"]
            if title_in_image:
                parts.append(f"图题：{title_in_image}")
            if time_period_hint:
                parts.append(f"时间线索：{time_period_hint}")
            if isinstance(factions, list) and factions:
                joined_fac = "、".join(str(x).strip() for x in factions if str(x).strip())
                if joined_fac:
                    parts.append(f"涉及阵营：{joined_fac}")
            if isinstance(locations, list) and locations:
                joined_loc = "、".join(str(x).strip() for x in locations if str(x).strip())
                if joined_loc:
                    parts.append(f"涉及地名与战区：{joined_loc}")
            if isinstance(mil_units, list) and mil_units:
                joined_mil = "；".join(str(x).strip() for x in mil_units if str(x).strip())
                if joined_mil:
                    parts.append(f"番号与兵力动向：{joined_mil}")
            if summary_cn:
                parts.append(summary_cn)
            if isinstance(visible_texts, list) and visible_texts:
                joined_ocr = "；".join(str(x).strip() for x in visible_texts if str(x).strip())
                if joined_ocr:
                    parts.append(f"图面可见文字：{joined_ocr}")
            full_text = "\n".join(parts)
            unit_id = f"leak:media_caption:{asset_id.split(':')[-1]}:u{idx:03d}"
            unit_rows.append(
                (
                    unit_id,
                    doc_id,
                    sec_id,
                    idx,
                    "prose",
                    None,
                    None,
                    None,
                    "zh",
                    full_text,
                    json.dumps(
                        {
                            "asset_id": asset_id,
                            "relative_path": rel_path,
                            "image_type": image_type,
                        },
                        ensure_ascii=False,
                    ),
                    None,
                    40,
                    "active",
                    None,
                    1,
                )
            )
            upsert_tag_assertion(
                conn,
                assertion_id=f"assert:unit:{unit_id}:lore.asset_id",
                target_table="raw_units",
                target_id=unit_id,
                tag_name="lore.asset_id",
                tag_value=asset_id,
                source="media_captions_extractor",
                priority=75,
            )
            upsert_tag_assertion(
                conn,
                assertion_id=f"assert:unit:{unit_id}:lore.image_type",
                target_table="raw_units",
                target_id=unit_id,
                tag_name="lore.image_type",
                tag_value=image_type,
                source="media_captions_extractor",
                priority=75,
            )
            norm_media_type = (
                image_type
                if image_type
                in {"战役态势图", "地图地理图", "军事编制图", "机制图示", "其他"}
                else "其他"
            )
            upsert_tag_assertion(
                conn,
                assertion_id=f"assert:unit:{unit_id}:lore.media_type",
                target_table="raw_units",
                target_id=unit_id,
                tag_name="lore.media_type",
                tag_value=norm_media_type,
                source="media_captions_extractor",
                priority=75,
            )

    if unit_rows:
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
    conn.commit()
    return {"status": "imported", "updated_assets": updated, "raw_units": len(unit_rows)}
