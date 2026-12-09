"""内部泄露废案（少前泄露废案.zip）SHA-256 去重、文档族折叠纠偏与审核表导出。"""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import docx

from gfl_compiler.db.sqlite_store import (
    WarningLogger,
    append_changelog,
    upsert_external_id_map,
    upsert_tag_assertion,
)

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}


@dataclass
class LeakDocItem:
    """去重后唯一的泄露文本文档描述符。"""

    filename: str
    rel_path: str
    duplicate_paths: list[str]
    ext: str
    sha256: str
    size_bytes: int
    encoding_used: str
    paragraphs: list[str]
    valid_chars: int
    family_slug: str
    family_title: str
    ver_slug: str = ""
    is_primary: bool = False


def decode_txt_strict(raw: bytes) -> tuple[str, str, bool]:
    """严格按 utf-8-sig -> utf-16 -> gb18030 顺序解码泄露 TXT。"""
    for enc in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            return raw.decode(enc), enc, False
        except UnicodeDecodeError:
            continue
    return raw.decode("gb18030", errors="replace"), "gb18030-replace", True


def classify_leak_family(filename: str) -> tuple[str, str]:
    """根据架构师 4 项纠偏规则将泄露文件名稳定映射到独立文档族。"""
    stem = Path(filename).stem

    # 1) 严格区分：前史（从通古斯到北兰岛/从通古斯到第三次世界大战）vs 三战战史
    if stem.startswith("从通古斯到北兰岛") or stem.startswith("从通古斯到第三次世界大战"):
        return ("tunguska_to_ww3_prehistory", "从通古斯到北兰岛/三战前史")
    if stem.startswith("第三次世界大战"):
        return ("ww3_history", "第三次世界大战战史")

    # 2) 严格区分：第11章南线大纲 vs 第十一章剧本
    if stem == "少前第11章南线大纲":
        return ("ch11_south_outline", "少前第11章南线大纲")
    if stem.startswith("第十一章"):
        return ("ch11_script", "少前第十一章剧本")

    # 3) 其余明确多版本文档族
    if stem.startswith("信标计划——南极遗迹署"):
        return ("beacon_project_diplomacy", "信标计划——南极遗迹署与南联外交历程")
    if stem.startswith("自动战斗人形班组手册"):
        return ("doll_squad_manual", "自动战斗人形班组手册")
    if stem.startswith("2018冬活剧本"):
        return ("winter_2018_event", "2018冬活剧本")
    if stem.startswith("2044年德国起义"):
        return ("german_uprising_2044", "2044年德国起义")
    if stem.startswith("近卫集团军"):
        return ("guards_army_2060", "近卫集团军-2060")
    if stem.startswith("北兰岛事件调查报告"):
        return ("beilan_investigation", "北兰岛事件调查报告")
    if stem.startswith("将倾之厦——俄罗斯联邦简史"):
        return ("russia_history_collapse", "将倾之厦——俄罗斯联邦简史")
    if stem.startswith("德累斯顿公约后的世界"):
        return ("post_dresden_world", "德累斯顿公约后的世界")
    if stem.startswith("盗火者工程——罗克萨特主义的全球发展蓝图"):
        return ("prometheus_rossartrism", "盗火者工程——罗克萨特主义的全球发展蓝图")
    if stem.startswith("1962-1983"):
        return ("chronicle_1962_1983", "1962-1983编年史")
    if stem.startswith("三进制悼词——《全境自动化系统的起源和开发》"):
        return ("ternary_elegy_ogasm", "三进制悼词——全境自动化系统的起源和开发")
    if stem.startswith("重武器"):
        return ("heavy_weapons", "重武器")
    if stem.startswith("铁血工造与旧时代电子工业的关联信息"):
        return ("sangvis_old_electronics", "铁血工造与旧时代电子工业的关联信息")
    if stem.startswith("魔鬼与野蛮人——南联和罗联的外交历程"):
        return ("devils_barbarians_diplomacy", "魔鬼与野蛮人——南联和罗联的外交历程")
    if stem.startswith("疾病史：EILD"):
        return ("elid_disease_history", "疾病史：EILD")

    # 其余单篇独立成族（如 EILD.txt、EILD病.txt、盗火者工程.docx、人物档案.docx 等）
    safe_slug = re.sub(r"[^a-zA-Z0-9]+", "_", stem).strip("_").lower()
    if not safe_slug:
        h = hashlib.sha256(stem.encode("utf-8")).hexdigest()[:8]
        safe_slug = f"doc_{h}"
    else:
        h = hashlib.sha256(stem.encode("utf-8")).hexdigest()[:6]
        safe_slug = f"{safe_slug[:28]}_{h}"
    return (f"single_{safe_slug}", stem)


def _extract_version_tuple(stem: str) -> tuple[int, tuple[int, ...], int]:
    """解析语义化数字版本比较键：(阶段等级, 版本/日期整数元组, 补充优先级)。"""
    # 1) Final_V7 或 _FInal
    m_fv = re.search(r"Final[_\s-]*V(\d+(?:\.\d+)*)", stem, re.IGNORECASE)
    if m_fv:
        nums = tuple(int(p) for p in m_fv.group(1).split("."))
        return (50, nums, 0)
    if re.search(r"FInal$", stem, re.IGNORECASE):
        return (45, (1, 0), 0)

    # 2) 定稿校错[v3.6]
    m_dg = re.search(r"定稿校错[_\s-]*(?:v(\d+(?:\.\d+)*))?", stem, re.IGNORECASE)
    if m_dg:
        nums = tuple(int(p) for p in m_dg.group(1).split(".")) if m_dg.group(1) else (0,)
        return (40, nums, 0)

    # 3) 显式 v / V 版本号（确保 v3.6 > v3，v2.5 > v2）
    m_v = re.search(r"[_\s\-]?[Vv](\d+(?:\.\d+)*)(?!\d)", stem)
    if m_v:
        nums = tuple(int(p) for p in m_v.group(1).split("."))
        # 特例：前史族中《罗曼诺夫行动_V8》应高于普通 V2.2
        return (30, nums, 0)

    # 4) 年月日或年份迭代后缀
    m_ymd = re.search(r"(\d{4})[._-](\d{1,2})[._-](\d{1,2})", stem)
    if m_ymd:
        return (20, tuple(int(g) for g in m_ymd.groups()), 0)
    m_md = re.search(r"_(\d{2})_(\d{2})$", stem)
    if m_md:
        return (18, tuple(int(g) for g in m_md.groups()), 0)
    m_y = re.search(r"_(\d{4})(?:_|$)", stem)
    if m_y:
        return (15, (int(m_y.group(1)),), 0)

    # 5) 特殊非终稿辅助文档
    if "标题" in stem:
        return (5, (0,), 0)

    return (10, (0,), 0)


def parse_version_sort_key(
    item: LeakDocItem,
) -> tuple[int, int, tuple[int, ...], int, int, int, str]:
    """为同族文档计算可确定性比较的版本优先键（越大越优先为主稿）。"""
    stem = Path(item.filename).stem
    tier, ver_tuple, bonus = _extract_version_tuple(stem)

    # 前史族专属定稿偏好：《罗曼诺夫行动_V8》
    if item.family_slug == "tunguska_to_ww3_prehistory" and "罗曼诺夫行动" in stem:
        tier = 60

    # 长度补齐便于 tuple 比较 (2031 -> (2031, 0, 0), v3.6 -> (3, 6, 0))
    padded_ver = ver_tuple + (0,) * max(0, 4 - len(ver_tuple))
    # 浅路径优先（目录深度小、路径短），有效字数多优先
    depth = item.rel_path.count("/")
    return (
        tier,
        bonus,
        padded_ver[:4],
        -depth,
        item.valid_chars,
        -len(item.rel_path),
        item.sha256,
    )


def _make_ver_slug(item: LeakDocItem) -> str:
    stem = Path(item.filename).stem
    m = re.search(
        r"(Final[_\s-]*V\d+(?:\.\d+)*|定稿校错(?:v\d+(?:\.\d+)*)?|FInal|"
        r"[Vv]\d+(?:\.\d+)*|\d{4}[._-]\d{1,2}[._-]\d{1,2}|\d{2}_\d{2}|20\d{2})",
        stem,
        re.IGNORECASE,
    )
    tag = re.sub(r"[^a-zA-Z0-9]+", "_", m.group(1)).strip("_").lower() if m else "base"
    if not tag:
        tag = "base"
    return f"{tag}_{item.sha256[:8]}"


def extract_leaks_zip(
    conn: sqlite3.Connection,
    *,
    leaks_zip_path: Path,
    review_md_path: Path,
    warnings: WarningLogger,
) -> dict[str, Any]:
    """按 SHA-256 去重并严格落实 4 项纠偏，无损提取泄露废案至 ledger.db。"""
    archive_name = leaks_zip_path.name
    empty_files: list[str] = []
    txt_docx_groups: dict[str, list[tuple[str, bytes]]] = defaultdict(list)
    image_groups: dict[str, list[tuple[str, bytes]]] = defaultdict(list)
    other_files: list[str] = []

    with zipfile.ZipFile(leaks_zip_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            raw = zf.read(info)
            if len(raw) == 0:
                empty_files.append(info.filename)
                warnings.warn(
                    "leaks_zip",
                    "empty_file_skipped",
                    f"跳过 0 字节泄露文件: {info.filename}",
                    source_path=f"{leaks_zip_path}::{info.filename}",
                )
                continue

            digest = hashlib.sha256(raw).hexdigest()
            ext = Path(info.filename).suffix.lower()
            if ext in (".txt", ".docx"):
                txt_docx_groups[digest].append((info.filename, raw))
            elif ext in IMAGE_EXTS:
                image_groups[digest].append((info.filename, raw))
            else:
                other_files.append(info.filename)
                warnings.warn(
                    "leaks_zip",
                    "unhandled_extension_skipped",
                    f"跳过非文非图泄露条目: {info.filename}",
                    source_path=f"{leaks_zip_path}::{info.filename}",
                )

    # 1) 先解析唯一文本 (.txt + .docx)，以便提取 4 份战役短注并配对 media_assets
    too_short_stubs = {"新建文本文档.txt", "2045-2090编年史.txt"}
    caption_to_map_stems = {
        "西欧战役第一阶段.txt": {"西欧战役第一阶段V2", "西欧战役第一阶段_原图", "第一次西欧战役"},
        "环地中海战争.txt": {"环地中海战争", "环地中海战争_V2", "环地中海战役第一阶段"},
        "中国战争.txt": {"中国战争_V2", "中国战争_原图"},
        "波兰战役.txt": {"波兰战役", "波兰战役_V2 原图", "波兰战役_V2", "波兰战役_V3"},
    }
    map_caption_texts: dict[str, str] = {}

    unique_docs: list[LeakDocItem] = []
    decode_fallback_count = 0
    for digest, items in txt_docx_groups.items():
        items.sort(key=lambda x: (x[0].count("/"), len(x[0]), x[0]))
        rel_path, raw = items[0]
        dup_paths = [p for p, _ in items[1:]]
        ext = Path(rel_path).suffix.lower()
        filename = Path(rel_path).name

        if ext == ".txt":
            decoded, enc, used_fallback = decode_txt_strict(raw)
            if used_fallback:
                decode_fallback_count += 1
                warnings.warn(
                    "leaks_zip",
                    "txt_decode_replace_fallback",
                    f"TXT 解码降级 replace: {rel_path}",
                    source_path=f"{leaks_zip_path}::{rel_path}",
                )
            paragraphs = [
                ln.strip() for ln in decoded.replace("\r\n", "\n").splitlines() if ln.strip()
            ]
        else:
            enc = "docx"
            doc_obj = docx.Document(io.BytesIO(raw))
            paragraphs = [p.text.strip() for p in doc_obj.paragraphs if p.text.strip()]
            for tbl in doc_obj.tables:
                for row in tbl.rows:
                    cells = [c.text.strip() for c in row.cells if c.text.strip()]
                    if cells:
                        paragraphs.append(" | ".join(cells))

        if filename in caption_to_map_stems:
            map_caption_texts[filename] = "\n".join(paragraphs)

        valid_chars = sum(len(p) for p in paragraphs)
        fam_slug, fam_title = classify_leak_family(filename)
        item = LeakDocItem(
            filename=filename,
            rel_path=rel_path,
            duplicate_paths=dup_paths,
            ext=ext,
            sha256=digest,
            size_bytes=len(raw),
            encoding_used=enc,
            paragraphs=paragraphs,
            valid_chars=valid_chars,
            family_slug=fam_slug,
            family_title=fam_title,
        )
        item.ver_slug = _make_ver_slug(item)
        unique_docs.append(item)

    # 2) 唯一图片写入 media_assets（关联 4 份战役短注 paired_caption，不入 raw_units）
    media_rows: list[tuple[Any, ...]] = []
    paired_media_count = 0
    for digest, items in sorted(image_groups.items()):
        items.sort(key=lambda x: (x[0].count("/"), len(x[0]), x[0]))
        rel_path, raw = items[0]
        ext = Path(rel_path).suffix.lower()
        img_stem = Path(rel_path).stem
        paired_caption: str | None = None
        for cap_file, target_stems in caption_to_map_stems.items():
            if img_stem in target_stems and cap_file in map_caption_texts:
                paired_caption = map_caption_texts[cap_file]
                paired_media_count += 1
                break

        asset_id = f"leak:media:{digest[:12]}"
        media_rows.append(
            (
                asset_id,
                "leak",
                archive_name,
                rel_path,
                ext,
                len(raw),
                digest,
                40,
                paired_caption,
                None,
                None,
                json.dumps(
                    {
                        "duplicate_paths": [p for p, _ in items[1:]],
                        "copy_count": len(items),
                    },
                    ensure_ascii=False,
                ),
            )
        )
    conn.executemany(
        """
        INSERT OR REPLACE INTO media_assets (
            asset_id, work, source_archive, relative_path,
            file_ext, size_bytes, sha256, canon_tier,
            paired_caption, vlm_caption_json, vlm_summary_cn, meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        media_rows,
    )
    for row in media_rows:
        upsert_external_id_map(
            conn,
            external_source="leaks_zip_media",
            external_id=str(row[3]),
            internal_table="media_assets",
            internal_id=str(row[0]),
            meta={"sha256": str(row[6])},
        )

    # 3) 按族聚类 + 语义版本裁决主/副稿
    by_family: dict[str, list[LeakDocItem]] = defaultdict(list)
    for item in unique_docs:
        by_family[item.family_slug].append(item)

    doc_rows: list[tuple[Any, ...]] = []
    sec_rows: list[tuple[Any, ...]] = []
    unit_rows: list[tuple[Any, ...]] = []

    families_report: list[dict[str, Any]] = []
    for fam_slug, members in sorted(by_family.items(), key=lambda x: (-len(x[1]), x[0])):
        members.sort(key=parse_version_sort_key, reverse=True)
        members[0].is_primary = True
        fam_title = members[0].family_title

        families_report.append(
            {
                "family_slug": fam_slug,
                "family_title": fam_title,
                "member_count": len(members),
                "primary": members[0],
                "members": members,
            }
        )

        for item in members:
            doc_id = f"leak:{item.family_slug}:{item.ver_slug}"
            status = "active" if item.is_primary else "intermediate_draft"
            is_stub = item.filename in too_short_stubs
            is_cap = item.filename in caption_to_map_stems
            idx_rag = 1 if (item.is_primary and not is_stub and not is_cap) else 0
            doc_meta: dict[str, Any] = {
                "family_title": fam_title,
                "relative_path": item.rel_path,
                "duplicate_paths": item.duplicate_paths,
                "encoding": item.encoding_used,
                "valid_chars": item.valid_chars,
                "size_bytes": item.size_bytes,
            }
            if is_stub:
                doc_meta["excluded_from_rag_reason"] = "too_short_stub"
            if is_cap:
                doc_meta["is_map_caption"] = True

            doc_rows.append(
                (
                    doc_id,
                    "leak",
                    "leak_draft",
                    Path(item.filename).stem,
                    json.dumps(
                        {"cn": Path(item.filename).stem, "filename": item.filename},
                        ensure_ascii=False,
                    ),
                    40,
                    "zh",
                    item.family_slug,
                    1 if item.is_primary else 0,
                    item.ver_slug,
                    status,
                    None,
                    item.family_slug,
                    f"{leaks_zip_path}::{item.rel_path}",
                    item.sha256,
                    json.dumps(doc_meta, ensure_ascii=False),
                )
            )
            upsert_external_id_map(
                conn,
                external_source="leaks_zip_doc",
                external_id=item.rel_path,
                internal_table="documents",
                internal_id=doc_id,
                meta={"family_slug": item.family_slug, "sha256": item.sha256},
            )
            if is_cap:
                upsert_tag_assertion(
                    conn,
                    assertion_id=f"assert:doc:{doc_id}:lore.is_map_caption",
                    target_table="documents",
                    target_id=doc_id,
                    tag_name="lore.is_map_caption",
                    tag_value=True,
                    source="leaks_zip_extractor",
                    priority=70,
                    reason="caption file paired with leak intelligence map",
                )
            if idx_rag == 0:
                reason = (
                    "too_short_stub"
                    if is_stub
                    else ("map_caption_stub" if is_cap else "intermediate_draft")
                )
                upsert_tag_assertion(
                    conn,
                    assertion_id=f"assert:doc:{doc_id}:sys.index_in_rag",
                    target_table="documents",
                    target_id=doc_id,
                    tag_name="sys.index_in_rag",
                    tag_value=False,
                    source="leaks_zip_extractor",
                    priority=70,
                    reason=reason,
                )
            sec_id = f"{doc_id}:body"
            sec_rows.append(
                (
                    sec_id,
                    doc_id,
                    None,
                    1,
                    item.filename,
                    json.dumps({"cn": item.filename}, ensure_ascii=False),
                    item.rel_path,
                    "{}",
                )
            )
            for u_idx, p_text in enumerate(item.paragraphs, 1):
                unit_rows.append(
                    (
                        f"leak:{item.family_slug}:{item.ver_slug}:u{u_idx:04d}",
                        doc_id,
                        sec_id,
                        u_idx,
                        "prose",
                        None,
                        None,
                        None,
                        "zh",
                        p_text,
                        "{}",
                        None,
                        40,
                        status,
                        None,
                        idx_rag,
                    )
                )

    conn.executemany(
        """
        INSERT OR REPLACE INTO documents (
            doc_id, work, doc_type, title_cn, title_json, canon_tier,
            lang_primary, draft_family, is_primary_in_family, release_ver,
            status, superseded_by, canonical_cluster_id, source_path, source_sha256, meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        doc_rows,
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
    append_changelog(conn, "documents", "leaks:zip:batch", "insert")
    conn.commit()

    # 4) 导出 docs/leak_families_review.md 供人类审阅
    multi_fams = [f for f in families_report if f["member_count"] > 1]
    single_fams = [f for f in families_report if f["member_count"] == 1]

    md_lines: list[str] = [
        "# 内部泄露废案文档族主/副稿判定审阅表（WO-03）",
        "",
        (
            "> **信源等级：** `40_LEAK_INTERNAL_DRAFT`"
            "（仅每族主稿 `is_primary_in_family=1, index_in_rag=1`；"
            "过程稿 `index_in_rag=0` 静默归档）。"
        ),
        (
            f"> **去重统计：** 唯一文本文档 `{len(unique_docs)}` 份"
            f"（合并为 `{len(multi_fams)}` 个多版本族 + `{len(single_fams)}` 个单文件），"
            f"唯一图片 `{len(media_rows)}` 张（已记入 `media_assets`），"
            f"跳过 0 字节文件 `{len(empty_files)}` 个。"
        ),
        "",
        "## 一、多版本文档族主/副稿裁决明细",
        "",
    ]
    for f in multi_fams:
        md_lines.append(
            f"### {f['family_title']} (`{f['family_slug']}`, 共 {f['member_count']} 版)"
        )
        md_lines.append("")
        md_lines.append(
            "| 角色 | 文件名 | 相对路径 | 有效字符数 | SHA-256 (前10) | `index_in_rag` |"
        )
        md_lines.append("| :--- | :--- | :--- | :---: | :---: | :---: |")
        for m in f["members"]:
            role = "**主稿 (primary)**" if m.is_primary else "过程稿 (draft)"
            short_rel = m.rel_path.replace("少前设定集/少前设定集/设定/设定/", "")
            rag = "1" if m.is_primary else "0"
            sha10 = m.sha256[:10]
            md_lines.append(
                f"| {role} | `{m.filename}` | `{short_rel}`"
                f" | {m.valid_chars:,} | `{sha10}` | `{rag}` |"
            )
        md_lines.append("")

    md_lines.extend(
        [
            "## 二、单文件独立文档清单（全部 `is_primary_in_family=1, index_in_rag=1`）",
            "",
            "| 族标识 (`family_slug`) | 文件名 | 相对路径 | 有效字符数 | SHA-256 (前10) |",
            "| :--- | :--- | :--- | :---: | :---: |",
        ]
    )
    for f in single_fams:
        m = f["primary"]
        short_rel = m.rel_path.replace("少前设定集/少前设定集/设定/设定/", "")
        sha10 = m.sha256[:10]
        md_lines.append(
            f"| `{m.family_slug}` | `{m.filename}` | `{short_rel}`"
            f" | {m.valid_chars:,} | `{sha10}` |"
        )

    review_md_path.parent.mkdir(parents=True, exist_ok=True)
    review_md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    return {
        "unique_text_docs": len(unique_docs),
        "primary_docs": sum(1 for d in unique_docs if d.is_primary),
        "draft_docs": sum(1 for d in unique_docs if not d.is_primary),
        "multi_version_families": len(multi_fams),
        "singleton_families": len(single_fams),
        "media_assets": len(media_rows),
        "paired_media_assets": paired_media_count,
        "empty_files_skipped": len(empty_files),
        "decode_fallback_count": decode_fallback_count,
        "sections": len(sec_rows),
        "raw_units": len(unit_rows),
    }
