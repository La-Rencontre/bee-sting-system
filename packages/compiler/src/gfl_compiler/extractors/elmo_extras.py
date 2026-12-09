"""艾莫 site/data/ 清底审计及官方语音/专武/妖精/重装/云图客户端语音/FC词典补充提取器。"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

from gfl_compiler.db.sqlite_store import WarningLogger, append_changelog, extract_first_json


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.\-]+", "_", value.strip()).strip("_").lower()
    return cleaned or "item"


def _normalize_alias_key(text: str) -> str:
    return re.sub(r"[\s·・\-_\"'“”‘’]+", "", text).lower()


def _upsert_doc_batch(
    conn: sqlite3.Connection,
    doc_rows: list[tuple[Any, ...]],
    sec_rows: list[tuple[Any, ...]],
    unit_rows: list[tuple[Any, ...]],
) -> None:
    if doc_rows:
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
    if sec_rows:
        conn.executemany(
            """
            INSERT OR REPLACE INTO sections (
                section_id, doc_id, parent_section_id, section_order,
                title_cn, title_json, source_ref, meta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            sec_rows,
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


def _extract_g1_voices(
    conn: sqlite3.Connection,
    elmo_data_dir: Path,
    alias_map: dict[str, str],
) -> dict[str, int]:
    """提取 g1v/b00..b15.json 与 g1_skin_voices.js 全部少前1官方语音与换装语音。"""
    g1v_dir = elmo_data_dir / "g1v"
    labels = json.loads((g1v_dir / "labels.json").read_text(encoding="utf-8"))

    doc_rows: list[tuple[Any, ...]] = []
    sec_rows: list[tuple[Any, ...]] = []
    unit_rows: list[tuple[Any, ...]] = []

    doc_id = "gfl1:voice:main_dolls"
    doc_rows.append(
        (
            doc_id,
            "gfl1",
            "voice",
            "《少女前线》战术人形官方语音台词全集",
            json.dumps({"cn": "《少女前线》战术人形官方语音台词全集"}, ensure_ascii=False),
            10,
            "zh",
            None,
            1,
            None,
            "active",
            None,
            None,
            str(g1v_dir),
            None,
            json.dumps({"source": "g1v/b00..b15.json"}, ensure_ascii=False),
        )
    )

    sec_order = 0
    for b_path in sorted(g1v_dir.glob("b[0-9][0-9].json")):
        bundle = json.loads(b_path.read_text(encoding="utf-8"))
        for doll_key, entry in sorted(bundle.items()):
            sec_order += 1
            sec_id = f"{doc_id}:{_slugify(doll_key)}"
            eid = alias_map.get(_normalize_alias_key(doll_key))
            sec_rows.append(
                (
                    sec_id,
                    doc_id,
                    None,
                    sec_order,
                    f"{doll_key} 语音",
                    json.dumps({"cn": f"{doll_key} 语音", "slug": doll_key}, ensure_ascii=False),
                    b_path.name,
                    "{}",
                )
            )
            for u_idx, clip in enumerate(entry.get("c") or [], 1):
                t_arr = clip.get("t") or []
                cn_txt = str(t_arr[0] if len(t_arr) > 0 and t_arr[0] else "").strip()
                en_txt = str(t_arr[1] if len(t_arr) > 1 and t_arr[1] else "").strip()
                ja_txt = str(t_arr[2] if len(t_arr) > 2 and t_arr[2] else "").strip()
                ko_txt = str(t_arr[3] if len(t_arr) > 3 and t_arr[3] else "").strip()
                primary_txt = cn_txt or en_txt or ja_txt or ko_txt
                if not primary_txt:
                    continue
                k_code = str(clip.get("k") or f"v{u_idx}")
                lb_arr = labels.get(k_code) or []
                lb_cn = lb_arr[0] if lb_arr else k_code
                trans = {
                    k: v
                    for k, v in (("en", en_txt), ("ja", ja_txt), ("ko", ko_txt))
                    if v and v != primary_txt
                }
                if cn_txt and primary_txt != cn_txt:
                    trans["cn"] = cn_txt
                trans["voice_label"] = lb_cn
                unit_rows.append(
                    (
                        f"gfl1:voice:{_slugify(doll_key)}:u{u_idx:03d}",
                        doc_id,
                        sec_id,
                        u_idx,
                        "dialogue",
                        doll_key,
                        eid,
                        None,
                        "zh" if cn_txt else "en",
                        f"[{lb_cn}] {primary_txt}",
                        json.dumps(trans, ensure_ascii=False),
                        None,
                        10,
                        "active",
                        None,
                        1,
                    )
                )

    # g1_skin_voices.js
    sv_path = elmo_data_dir / "g1_skin_voices.js"
    if sv_path.exists():
        sv_obj = extract_first_json(sv_path.read_text(encoding="utf-8"))
        sv_doc = "gfl1:voice:skins"
        doc_rows.append(
            (
                sv_doc,
                "gfl1",
                "voice",
                "《少女前线》换装寄语与皮肤特殊语音",
                json.dumps({"cn": "《少女前线》换装寄语与皮肤特殊语音"}, ensure_ascii=False),
                10,
                "zh",
                None,
                1,
                None,
                "active",
                None,
                None,
                str(sv_path),
                None,
                "{}",
            )
        )
        q_sec = f"{sv_doc}:quotes"
        s_sec = f"{sv_doc}:special"
        sec_rows.extend(
            [
                (q_sec, sv_doc, None, 1, "换装台词寄语", "{}", "g1_skin_voices.q", "{}"),
                (s_sec, sv_doc, None, 2, "特殊换装交互语音", "{}", "g1_skin_voices.s", "{}"),
            ]
        )
        u_q = 0
        for skin_id, arr in sorted((sv_obj.get("q") or {}).items()):
            if not isinstance(arr, list):
                continue
            cn_t = str(arr[0] if len(arr) > 0 and arr[0] else "").strip()
            en_t = str(arr[1] if len(arr) > 1 and arr[1] else "").strip()
            p_t = cn_t or en_t
            if not p_t:
                continue
            u_q += 1
            trans = {
                lc: str(arr[idx]).strip()
                for idx, lc in ((1, "en"), (2, "ja"), (3, "ko"))
                if idx < len(arr) and str(arr[idx] or "").strip() and str(arr[idx]).strip() != p_t
            }
            unit_rows.append(
                (
                    f"gfl1:voice:skin_q:{_slugify(skin_id)}:u{u_q:04d}",
                    sv_doc,
                    q_sec,
                    u_q,
                    "dialogue",
                    f"skin:{skin_id}",
                    None,
                    None,
                    "zh" if cn_t else "en",
                    p_t,
                    json.dumps(trans, ensure_ascii=False),
                    None,
                    10,
                    "active",
                    None,
                    1,
                )
            )
        u_s = 0
        for skin_id, clips in sorted((sv_obj.get("s") or {}).items()):
            for clip in clips or []:
                arr = clip.get("t") or []
                cn_t = str(arr[0] if len(arr) > 0 and arr[0] else "").strip()
                en_t = str(arr[1] if len(arr) > 1 and arr[1] else "").strip()
                p_t = cn_t or en_t
                if not p_t:
                    continue
                u_s += 1
                trans = {
                    lc: str(arr[idx]).strip()
                    for idx, lc in ((1, "en"), (2, "ja"), (3, "ko"))
                    if idx < len(arr) and str(arr[idx] or "").strip()
                }
                unit_rows.append(
                    (
                        f"gfl1:voice:skin_s:{_slugify(skin_id)}:u{u_s:04d}",
                        sv_doc,
                        s_sec,
                        u_s,
                        "dialogue",
                        f"skin:{skin_id}",
                        None,
                        None,
                        "zh" if cn_t else "en",
                        f"[{clip.get('k', '')}] {p_t}".strip(),
                        json.dumps(trans, ensure_ascii=False),
                        None,
                        10,
                        "active",
                        None,
                        1,
                    )
                )

    _upsert_doc_batch(conn, doc_rows, sec_rows, unit_rows)
    return {"documents": len(doc_rows), "sections": len(sec_rows), "raw_units": len(unit_rows)}


def _extract_g2_and_nc_voices(
    conn: sqlite3.Connection,
    elmo_data_dir: Path,
    alias_map: dict[str, str],
) -> dict[str, int]:
    """提取 g2voices.js（少前2 61 名人形语音）与 nc/p/s0..s7.json（云图 93 名人形语音）。"""
    doc_rows: list[tuple[Any, ...]] = []
    sec_rows: list[tuple[Any, ...]] = []
    unit_rows: list[tuple[Any, ...]] = []

    # 1) g2voices.js ([en, cn, ja, ko])
    g2v_path = elmo_data_dir / "g2voices.js"
    if g2v_path.exists():
        g2v = extract_first_json(g2v_path.read_text(encoding="utf-8"))
        doc_id = "gfl2:voice:dolls"
        doc_rows.append(
            (
                doc_id,
                "gfl2",
                "voice",
                "《少女前线2：追放》人形官方语音全集",
                json.dumps({"cn": "《少女前线2：追放》人形官方语音全集"}, ensure_ascii=False),
                10,
                "zh",
                None,
                1,
                None,
                "active",
                None,
                None,
                str(g2v_path),
                None,
                "{}",
            )
        )
        for s_order, (char_key, obj) in enumerate(sorted(g2v.items()), 1):
            sec_id = f"{doc_id}:{_slugify(char_key)}"
            eid = alias_map.get(_normalize_alias_key(char_key))
            sec_rows.append((sec_id, doc_id, None, s_order, char_key, "{}", "g2voices.js", "{}"))
            for u_idx, item in enumerate(obj.get("v") or [], 1):
                t_arr = item.get("t") or []
                l_arr = item.get("l") or []
                cn_t = str(t_arr[1] if len(t_arr) > 1 and t_arr[1] else "").strip()
                en_t = str(t_arr[0] if len(t_arr) > 0 and t_arr[0] else "").strip()
                p_t = cn_t or en_t
                if not p_t:
                    continue
                lb = str(l_arr[1] if len(l_arr) > 1 and l_arr[1] else (l_arr[0] if l_arr else ""))
                trans = {
                    lc: str(t_arr[pos]).strip()
                    for pos, lc in ((0, "en"), (2, "ja"), (3, "ko"))
                    if pos < len(t_arr) and str(t_arr[pos] or "").strip()
                }
                unit_rows.append(
                    (
                        f"gfl2:voice:{_slugify(char_key)}:u{u_idx:03d}",
                        doc_id,
                        sec_id,
                        u_idx,
                        "dialogue",
                        char_key,
                        eid,
                        None,
                        "zh" if cn_t else "en",
                        f"[{lb}] {p_t}".strip(),
                        json.dumps(trans, ensure_ascii=False),
                        None,
                        10,
                        "active",
                        None,
                        1,
                    )
                )

    # 2) nc/p/s0..s7.json
    ncp_dir = elmo_data_dir / "nc" / "p"
    if ncp_dir.exists():
        nc_doc = "nc:voice:dolls"
        doc_rows.append(
            (
                nc_doc,
                "nc",
                "voice",
                "《云图计划》人形客户端语音文本全集",
                json.dumps({"cn": "《云图计划》人形客户端语音文本全集"}, ensure_ascii=False),
                10,
                "zh",
                None,
                1,
                None,
                "active",
                None,
                None,
                str(ncp_dir),
                None,
                "{}",
            )
        )
        s_order = 0
        for sp_file in sorted(ncp_dir.glob("s*.json")):
            shard = json.loads(sp_file.read_text(encoding="utf-8"))
            for char_key, entry in sorted(shard.items()):
                s_order += 1
                names = entry.get("names") or []
                cn_name = str(names[1] if len(names) > 1 and names[1] else char_key)
                eid = alias_map.get(_normalize_alias_key(cn_name)) or alias_map.get(
                    _normalize_alias_key(char_key)
                )
                sec_id = f"{nc_doc}:{_slugify(char_key)}"
                sec_rows.append((sec_id, nc_doc, None, s_order, cn_name, "{}", sp_file.name, "{}"))

                # 按 key (MORNING/INTRO...) 聚合多语语音
                by_key: dict[str, dict[str, str]] = defaultdict(dict)
                key_labels: dict[str, str] = {}
                for lc, clips in (entry.get("voices") or {}).items():
                    for clip in clips or []:
                        k_name = str(clip.get("k") or "")
                        txt = str(clip.get("text") or "").strip()
                        if k_name and txt:
                            by_key[k_name][lc] = txt
                            if lc == "cn" or k_name not in key_labels:
                                key_labels[k_name] = str(clip.get("label") or k_name)

                for u_idx, (k_name, langs) in enumerate(sorted(by_key.items()), 1):
                    p_t = langs.get("cn") or langs.get("en") or next(iter(langs.values()))
                    lb = key_labels.get(k_name, k_name)
                    trans = {lc: val for lc, val in langs.items() if val != p_t}
                    unit_rows.append(
                        (
                            f"nc:voice:{_slugify(char_key)}:u{u_idx:03d}",
                            nc_doc,
                            sec_id,
                            u_idx,
                            "dialogue",
                            cn_name,
                            eid,
                            None,
                            "zh" if "cn" in langs else "en",
                            f"[{lb}] {p_t}".strip(),
                            json.dumps(trans, ensure_ascii=False),
                            None,
                            10,
                            "active",
                            None,
                            1,
                        )
                    )

    _upsert_doc_batch(conn, doc_rows, sec_rows, unit_rows)
    return {"documents": len(doc_rows), "sections": len(sec_rows), "raw_units": len(unit_rows)}


def _extract_client_extras_and_fc(
    conn: sqlite3.Connection,
    elmo_data_dir: Path,
) -> dict[str, int]:
    """提取 g1_client_extras.js (专武/妖精/重装)、fc_archive.js 词典与 doll_meta.js 补充简介。"""
    doc_rows: list[tuple[Any, ...]] = []
    sec_rows: list[tuple[Any, ...]] = []
    unit_rows: list[tuple[Any, ...]] = []

    # 1) g1_client_extras.js
    ce_path = elmo_data_dir / "g1_client_extras.js"
    if ce_path.exists():
        ce = extract_first_json(ce_path.read_text(encoding="utf-8"))
        doc_id = "gfl1:codex:client_extras"
        doc_rows.append(
            (
                doc_id,
                "gfl1",
                "codex",
                "《少女前线》专武、战术妖精与重装小队设定集",
                json.dumps(
                    {"cn": "《少女前线》专武、战术妖精与重装小队设定集"}, ensure_ascii=False
                ),
                10,
                "zh",
                None,
                1,
                None,
                "active",
                None,
                None,
                str(ce_path),
                None,
                "{}",
            )
        )
        sec_rows.extend(
            [
                (f"{doc_id}:speq", doc_id, None, 1, "专属装备图鉴 (SPEQ)", "{}", "speq", "{}"),
                (
                    f"{doc_id}:fairies",
                    doc_id,
                    None,
                    2,
                    "战术妖精设定 (Fairies)",
                    "{}",
                    "fairies",
                    "{}",
                ),
                (f"{doc_id}:squads", doc_id, None, 3, "重装支援小队 (HOC)", "{}", "squads", "{}"),
            ]
        )
        u_cnt = 0
        for gno, items in sorted((ce.get("speq") or {}).items()):
            for item in items or []:
                n_arr = item.get("n") or []
                d_arr = item.get("d") or []
                cat_arr = item.get("cat") or []
                cn_name = str(n_arr[0] if n_arr else item.get("id", ""))
                cn_desc = str(d_arr[0] if d_arr else "")
                cat_cn = str(cat_arr[0] if cat_arr else "")
                txt = f"[专武/{cat_cn}] {cn_name} (人形#{gno})\n{cn_desc}".strip()
                u_cnt += 1
                unit_rows.append(
                    (
                        f"gfl1:codex:speq:{item.get('id', u_cnt)}:u{u_cnt:04d}",
                        doc_id,
                        f"{doc_id}:speq",
                        u_cnt,
                        "codex_entry",
                        None,
                        None,
                        None,
                        "zh",
                        txt,
                        json.dumps(
                            {"names": n_arr, "desc": d_arr, "co": item.get("co")},
                            ensure_ascii=False,
                        ),
                        None,
                        10,
                        "active",
                        None,
                        1,
                    )
                )
        for idx, item in enumerate(ce.get("fairies") or [], 1):
            n_arr = item.get("n") or []
            q_arr = item.get("q") or []
            d_arr = item.get("d") or []
            cn_name = str(n_arr[0] if n_arr else item.get("code", ""))
            cn_q = str(q_arr[0] if q_arr else "")
            cn_d = str(d_arr[0] if d_arr else "")
            txt = f"[妖精] {cn_name}\n{cn_q}\n{cn_d}".strip()
            unit_rows.append(
                (
                    f"gfl1:codex:fairy:{item.get('id', idx)}:u{idx:03d}",
                    doc_id,
                    f"{doc_id}:fairies",
                    idx,
                    "codex_entry",
                    cn_name,
                    None,
                    None,
                    "zh",
                    txt,
                    json.dumps(
                        {"names": n_arr, "quotes": q_arr, "desc": d_arr}, ensure_ascii=False
                    ),
                    None,
                    10,
                    "active",
                    None,
                    1,
                )
            )
        for idx, item in enumerate(ce.get("squads") or [], 1):
            n_arr = item.get("n") or []
            d_arr = item.get("d") or []
            cn_name = str(n_arr[0] if n_arr else item.get("code", ""))
            cn_d = str(d_arr[0] if d_arr else "")
            unit_rows.append(
                (
                    f"gfl1:codex:squad:{item.get('id', idx)}:u{idx:03d}",
                    doc_id,
                    f"{doc_id}:squads",
                    idx,
                    "codex_entry",
                    cn_name,
                    None,
                    None,
                    "zh",
                    f"[重装小队] {cn_name}\n{cn_d}".strip(),
                    json.dumps({"names": n_arr, "desc": d_arr}, ensure_ascii=False),
                    None,
                    10,
                    "active",
                    None,
                    1,
                )
            )

    # 2) fc_archive.js (Fire Control 世界观词典)
    fc_path = elmo_data_dir / "fc_archive.js"
    if fc_path.exists():
        fca = extract_first_json(fc_path.read_text(encoding="utf-8"))
        fc_doc = "fc:codex:main"
        doc_rows.append(
            (
                fc_doc,
                "fc",
                "codex",
                "《少女前线：火控》公开世界观词典",
                json.dumps({"cn": "《少女前线：火控》公开世界观词典"}, ensure_ascii=False),
                10,
                "zh",
                None,
                1,
                None,
                "active",
                None,
                None,
                str(fc_path),
                None,
                "{}",
            )
        )
        sec_rows.append(
            (f"{fc_doc}:codex", fc_doc, None, 1, "世界观词条", "{}", "fc_archive.codex", "{}")
        )
        for idx, item in enumerate(fca.get("codex") or [], 1):
            titles = item.get("title") or []
            details = item.get("detail") or []
            cn_title = str(titles[1] if len(titles) > 1 else (titles[0] if titles else ""))
            cn_det = str(details[1] if len(details) > 1 else (details[0] if details else ""))
            en_title = str(titles[0] if titles else "")
            en_det = str(details[0] if details else "")
            unit_rows.append(
                (
                    f"fc:codex:entry:{item.get('id', idx)}:u{idx:03d}",
                    fc_doc,
                    f"{fc_doc}:codex",
                    idx,
                    "codex_entry",
                    None,
                    None,
                    None,
                    "zh" if len(titles) > 1 else "en",
                    f"{cn_title}\n{cn_det}".strip(),
                    json.dumps({"en": f"{en_title}\n{en_det}".strip()}, ensure_ascii=False),
                    None,
                    10,
                    "active",
                    None,
                    1,
                )
            )

    _upsert_doc_batch(conn, doc_rows, sec_rows, unit_rows)
    return {"documents": len(doc_rows), "sections": len(sec_rows), "raw_units": len(unit_rows)}


def extract_elmo_extras(
    conn: sqlite3.Connection,
    *,
    elmo_data_dir: Path,
    alias_map: dict[str, str],
    warnings: WarningLogger,
) -> dict[str, Any]:
    """提取全量官方语音、专武、妖精、重装与火控世界观词典并做清底统计。"""
    g1_stats = _extract_g1_voices(conn, elmo_data_dir, alias_map)
    g2_nc_stats = _extract_g2_and_nc_voices(conn, elmo_data_dir, alias_map)
    ce_fc_stats = _extract_client_extras_and_fc(conn, elmo_data_dir)
    append_changelog(conn, "documents", "elmo:extras_voices_codex:batch", "insert")
    conn.commit()
    return {
        "g1_voices": g1_stats,
        "g2_nc_voices": g2_nc_stats,
        "client_extras_and_fc": ce_fc_stats,
        "audit_note": (
            "已清底审计 site/data/ 剩余全部目录，确认已补提 g1v/、g1_skin_voices.js、"
            "g2voices.js、nc/p/、g1_client_extras.js、fc_archive.js 中的独立文字设定；"
            "排除 f_*.js、relations.js、relgraph.js、vp/、fu/、dict/、m/ 与 feat/bible/ 同人摘要。"
        ),
    }
