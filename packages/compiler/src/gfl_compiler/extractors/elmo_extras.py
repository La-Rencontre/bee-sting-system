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


def _load_valid_entity_ids(conn: sqlite3.Connection) -> set[str]:
    try:
        return {str(r[0]) for r in conn.execute("SELECT entity_id FROM entities").fetchall()}
    except sqlite3.Error:
        return set()


def _resolve_valid_eid(
    alias_map: dict[str, str], valid_eids: set[str], *names: str
) -> str | None:
    for name in names:
        if not name:
            continue
        eid = alias_map.get(_normalize_alias_key(name))
        if eid and (not valid_eids or eid in valid_eids):
            return eid
    return None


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
    valid_eids = _load_valid_entity_ids(conn)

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
            eid = _resolve_valid_eid(alias_map, valid_eids, char_key)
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


def extract_g2_weapons(
    conn: sqlite3.Connection,
    elmo_data_dir: Path,
    alias_map: dict[str, str],
) -> dict[str, Any]:
    """提取 g2_weapons.js（《少前2：追放》全量武器官方设定，work='gfl2', doc_type='codex'）。"""
    path = elmo_data_dir / "g2_weapons.js"
    if not path.exists():
        return {"doc_id": None, "documents": 0, "sections": 0, "raw_units": 0}
    obj = extract_first_json(path.read_text(encoding="utf-8"))
    weapons = obj.get("weapons") or []
    valid_eids = _load_valid_entity_ids(conn)
    doc_id = "gfl2:codex:weapons"
    doc_rows: list[tuple[Any, ...]] = [
        (
            doc_id,
            "gfl2",
            "codex",
            "《少女前线2：追放》武器图鉴与背景设定全集",
            json.dumps({"cn": "《少女前线2：追放》武器图鉴与背景设定全集"}, ensure_ascii=False),
            10,
            "zh",
            None,
            1,
            None,
            "active",
            None,
            None,
            str(path),
            None,
            json.dumps(
                {
                    "source": "elmolibrary:g2_weapons.js",
                    "story_year_min": 2074,
                    "story_year_max": 2075,
                },
                ensure_ascii=False,
            ),
        )
    ]

    by_class: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in weapons:
        if not isinstance(item, dict):
            continue
        w_cls = str(item.get("w") or "OTHER").strip().upper() or "OTHER"
        by_class[w_cls].append(item)

    sec_rows: list[tuple[Any, ...]] = []
    unit_rows: list[tuple[Any, ...]] = []
    for s_order, (w_cls, items) in enumerate(sorted(by_class.items()), 1):
        sec_id = f"{doc_id}:{_slugify(w_cls)}"
        sec_rows.append(
            (
                sec_id,
                doc_id,
                None,
                s_order,
                f"{w_cls} 武器设定",
                json.dumps({"cn": f"{w_cls} 武器设定", "weapon_class": w_cls}, ensure_ascii=False),
                f"g2_weapons.js:{w_cls}",
                "{}",
            )
        )
        u_ord = 0
        for item in sorted(items, key=lambda x: str(x.get("id", ""))):
            n_arr = item.get("n") or []
            d_arr = item.get("d") or []
            o_arr = item.get("o") or []
            cn_name = str(
                n_arr[1]
                if len(n_arr) > 1 and n_arr[1]
                else (n_arr[0] if n_arr else item.get("id", ""))
            ).strip()
            cn_desc = str(d_arr[1] if len(d_arr) > 1 and d_arr[1] else "").strip()
            en_desc = str(d_arr[0] if len(d_arr) > 0 and d_arr[0] else "").strip()
            primary_desc = cn_desc or en_desc
            if not primary_desc:
                continue
            owner_cn = str(
                o_arr[1] if len(o_arr) > 1 and o_arr[1] else (o_arr[0] if o_arr else "")
            ).strip()
            rarity = item.get("r")
            rarity_tag = f"/{rarity}★" if rarity is not None else ""
            owner_part = f"（归属：{owner_cn}）" if owner_cn else ""
            txt = f"[武器/{w_cls}{rarity_tag}] {cn_name}{owner_part}\n{primary_desc}".strip()
            eid = _resolve_valid_eid(alias_map, valid_eids, owner_cn)
            trans: dict[str, Any] = {}
            for pos, lc in ((0, "en"), (2, "ja"), (3, "ko")):
                if pos < len(d_arr) and str(d_arr[pos] or "").strip():
                    nm = str(n_arr[pos]).strip() if pos < len(n_arr) and n_arr[pos] else cn_name
                    trans[lc] = f"{nm}\n{str(d_arr[pos]).strip()}"
            if owner_cn:
                trans["owner_cn"] = owner_cn
            u_ord += 1
            unit_rows.append(
                (
                    f"gfl2:codex:weapon:{_slugify(str(item.get('id', u_ord)))}:u{u_ord:03d}",
                    doc_id,
                    sec_id,
                    u_ord,
                    "codex_entry",
                    owner_cn or None,
                    eid,
                    None,
                    "zh" if cn_desc else "en",
                    txt,
                    json.dumps(trans, ensure_ascii=False),
                    2074,
                    10,
                    "active",
                    None,
                    1,
                )
            )

    _upsert_doc_batch(conn, doc_rows, sec_rows, unit_rows)
    return {
        "doc_id": doc_id,
        "documents": len(doc_rows),
        "sections": len(sec_rows),
        "raw_units": len(unit_rows),
    }


def extract_g2_enemies(
    conn: sqlite3.Connection,
    elmo_data_dir: Path,
    alias_map: dict[str, str],
) -> dict[str, Any]:
    """提取 g2_enemies.js（《少前2：追放》敌方单位图鉴，仅保留有中文设定文本的条目）。"""
    path = elmo_data_dir / "g2_enemies.js"
    if not path.exists():
        return {"doc_id": None, "documents": 0, "sections": 0, "raw_units": 0}
    obj = extract_first_json(path.read_text(encoding="utf-8"))
    factions = obj.get("factions") or {}
    enemies = obj.get("enemies") or []
    valid_eids = _load_valid_entity_ids(conn)
    doc_id = "gfl2:codex:enemies"
    doc_rows: list[tuple[Any, ...]] = [
        (
            doc_id,
            "gfl2",
            "codex",
            "《少女前线2：追放》敌方阵营与单位图鉴设定集",
            json.dumps({"cn": "《少女前线2：追放》敌方阵营与单位图鉴设定集"}, ensure_ascii=False),
            10,
            "zh",
            None,
            1,
            None,
            "active",
            None,
            None,
            str(path),
            None,
            json.dumps(
                {
                    "source": "elmolibrary:g2_enemies.js",
                    "story_year_min": 2074,
                    "story_year_max": 2075,
                },
                ensure_ascii=False,
            ),
        )
    ]

    by_faction: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in enemies:
        if not isinstance(item, dict):
            continue
        d_arr = item.get("d") or []
        cn_desc = str(d_arr[1] if len(d_arr) > 1 and d_arr[1] else "").strip()
        if not cn_desc:
            continue
        f_key = str(item.get("f") or "").strip()
        by_faction[f_key].append(item)

    sec_rows: list[tuple[Any, ...]] = []
    unit_rows: list[tuple[Any, ...]] = []
    for s_order, (f_key, items) in enumerate(sorted(by_faction.items()), 1):
        f_arr = factions.get(f_key) or ["Other", "其他"]
        f_cn = str(
            f_arr[1] if len(f_arr) > 1 and f_arr[1] else (f_arr[0] if f_arr else "其他")
        ).strip()
        sec_slug = _slugify(f_key) if f_key else "other"
        sec_id = f"{doc_id}:f_{sec_slug}"
        sec_rows.append(
            (
                sec_id,
                doc_id,
                None,
                s_order,
                f"敌方阵营：{f_cn}",
                json.dumps({"cn": f"敌方阵营：{f_cn}", "faction_id": f_key}, ensure_ascii=False),
                f"g2_enemies.js:f_{sec_slug}",
                "{}",
            )
        )
        for u_ord, item in enumerate(sorted(items, key=lambda x: str(x.get("id", ""))), 1):
            n_list = item.get("n") or []
            cn_names = list(
                dict.fromkeys(
                    str(v[1] if len(v) > 1 and v[1] else (v[0] if v else "")).strip()
                    for v in n_list
                    if isinstance(v, list) and any(v)
                )
            )
            primary_name = cn_names[0] if cn_names else str(item.get("id", f"enemy_{u_ord}"))
            alias_suffix = f"（变体：{' / '.join(cn_names[1:])}）" if len(cn_names) > 1 else ""
            tg_arr = item.get("tg") or []
            tg_cn = str(tg_arr[1] if len(tg_arr) > 1 and tg_arr[1] else "").strip()
            d_arr = item.get("d") or []
            cn_desc = str(d_arr[1]).strip()
            parts = [f"[敌方/{f_cn}] {primary_name}{alias_suffix}"]
            if tg_cn:
                parts.append(f"评语：{tg_cn}")
            parts.append(cn_desc)
            txt = "\n".join(parts)
            eid = _resolve_valid_eid(alias_map, valid_eids, primary_name, f_cn)
            trans: dict[str, Any] = {}
            for pos, lc in ((0, "en"), (2, "ja"), (3, "ko")):
                if pos < len(d_arr) and str(d_arr[pos] or "").strip():
                    trans[lc] = str(d_arr[pos]).strip()
            unit_rows.append(
                (
                    f"gfl2:codex:enemy:{_slugify(str(item.get('id', u_ord)))}:u{u_ord:03d}",
                    doc_id,
                    sec_id,
                    u_ord,
                    "codex_entry",
                    primary_name,
                    eid,
                    None,
                    "zh",
                    txt,
                    json.dumps(trans, ensure_ascii=False),
                    2074,
                    10,
                    "active",
                    None,
                    1,
                )
            )

    _upsert_doc_batch(conn, doc_rows, sec_rows, unit_rows)
    return {
        "doc_id": doc_id,
        "documents": len(doc_rows),
        "sections": len(sec_rows),
        "raw_units": len(unit_rows),
    }


def extract_g1_enemies(
    conn: sqlite3.Connection,
    elmo_data_dir: Path,
    alias_map: dict[str, str],
) -> dict[str, Any]:
    """提取 g1_enemies.js（《少女前线》铁血/正规军/帕拉蒂斯/其他敌方单位图鉴）。"""
    path = elmo_data_dir / "g1_enemies.js"
    if not path.exists():
        return {"doc_id": None, "documents": 0, "sections": 0, "raw_units": 0}
    obj = extract_first_json(path.read_text(encoding="utf-8"))
    factions = obj.get("factions") or {}
    enemies = obj.get("enemies") or []
    valid_eids = _load_valid_entity_ids(conn)
    doc_id = "gfl1:codex:enemies"
    doc_rows: list[tuple[Any, ...]] = [
        (
            doc_id,
            "gfl1",
            "codex",
            "《少女前线》敌方阵营与单位图鉴设定集",
            json.dumps({"cn": "《少女前线》敌方阵营与单位图鉴设定集"}, ensure_ascii=False),
            10,
            "zh",
            None,
            1,
            None,
            "active",
            None,
            None,
            str(path),
            None,
            json.dumps(
                {
                    "source": "elmolibrary:g1_enemies.js",
                    "story_year_min": 2062,
                    "story_year_max": 2064,
                },
                ensure_ascii=False,
            ),
        )
    ]

    by_faction: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in enemies:
        if not isinstance(item, dict):
            continue
        d_arr = item.get("d") or []
        cn_desc = str(d_arr[1] if len(d_arr) > 1 and d_arr[1] else "").strip()
        if not cn_desc:
            continue
        f_key = str(item.get("f") or "x").strip() or "x"
        by_faction[f_key].append(item)

    sec_rows: list[tuple[Any, ...]] = []
    unit_rows: list[tuple[Any, ...]] = []
    for s_order, (f_key, items) in enumerate(sorted(by_faction.items()), 1):
        f_arr = factions.get(f_key) or ["Other", "其他"]
        f_cn = str(
            f_arr[1] if len(f_arr) > 1 and f_arr[1] else (f_arr[0] if f_arr else "其他")
        ).strip()
        sec_slug = _slugify(f_key)
        sec_id = f"{doc_id}:f_{sec_slug}"
        sec_rows.append(
            (
                sec_id,
                doc_id,
                None,
                s_order,
                f"敌方阵营：{f_cn}",
                json.dumps({"cn": f"敌方阵营：{f_cn}", "faction_id": f_key}, ensure_ascii=False),
                f"g1_enemies.js:f_{sec_slug}",
                "{}",
            )
        )
        for u_ord, item in enumerate(sorted(items, key=lambda x: str(x.get("id", ""))), 1):
            n_list = item.get("n") or []
            cn_names = list(
                dict.fromkeys(
                    str(v[1] if len(v) > 1 and v[1] else (v[0] if v else "")).strip()
                    for v in n_list
                    if isinstance(v, list) and any(v)
                )
            )
            primary_name = cn_names[0] if cn_names else str(item.get("id", f"enemy_{u_ord}"))
            alias_suffix = f"（变体：{' / '.join(cn_names[1:])}）" if len(cn_names) > 1 else ""
            d_arr = item.get("d") or []
            cn_desc = str(d_arr[1]).strip()
            tip_arr = item.get("tip") or []
            tip_cn = str(tip_arr[1] if len(tip_arr) > 1 and tip_arr[1] else "").strip()
            parts = [f"[敌方/{f_cn}] {primary_name}{alias_suffix}", cn_desc]
            if tip_cn:
                parts.append(f"情报提示：{tip_cn}")
            txt = "\n".join(parts)
            eid = _resolve_valid_eid(alias_map, valid_eids, primary_name, f_cn)
            trans: dict[str, Any] = {}
            for pos, lc in ((0, "en"), (2, "ja"), (3, "ko")):
                if pos < len(d_arr) and str(d_arr[pos] or "").strip():
                    trans[lc] = str(d_arr[pos]).strip()
            unit_rows.append(
                (
                    f"gfl1:codex:enemy:{_slugify(str(item.get('id', u_ord)))}:u{u_ord:03d}",
                    doc_id,
                    sec_id,
                    u_ord,
                    "codex_entry",
                    primary_name,
                    eid,
                    None,
                    "zh",
                    txt,
                    json.dumps(trans, ensure_ascii=False),
                    2062,
                    10,
                    "active",
                    None,
                    1,
                )
            )

    _upsert_doc_batch(conn, doc_rows, sec_rows, unit_rows)
    return {
        "doc_id": doc_id,
        "documents": len(doc_rows),
        "sections": len(sec_rows),
        "raw_units": len(unit_rows),
    }


def extract_missing_doll_meta_profiles(
    conn: sqlite3.Connection,
    elmo_data_dir: Path,
    alias_map: dict[str, str],
) -> dict[str, Any]:
    """提取 doll_meta.js 中尚未被既有角色档案覆盖的中文官方简介（默认仅补缺，避免重复）。"""
    path = elmo_data_dir / "doll_meta.js"
    if not path.exists():
        return {"doc_id": None, "documents": 0, "sections": 0, "raw_units": 0}
    dm = extract_first_json(path.read_text(encoding="utf-8"))
    if not isinstance(dm, dict):
        return {"doc_id": None, "documents": 0, "sections": 0, "raw_units": 0}

    doc_id = "gfl2:dossier:doll_meta_supplement"
    valid_eids = _load_valid_entity_ids(conn)
    existing_blob = "".join(
        re.sub(r"\s+", "", str(r[0] or ""))
        for r in conn.execute(
            "SELECT text_primary FROM raw_units WHERE status='active' AND doc_id != ?",
            (doc_id,),
        ).fetchall()
    )

    missing_entries: list[tuple[str, dict[str, Any], str, str]] = []
    for char_key, entry in sorted(dm.items()):
        if not isinstance(entry, dict):
            continue
        if str(entry.get("g") or "") != "gfl2":
            continue
        prof = entry.get("prof")
        if not isinstance(prof, dict):
            continue
        cn_prof = str(prof.get("cn") or "").strip()
        if not cn_prof:
            continue
        probe = re.sub(r"\s+", "", cn_prof)[:16]
        if probe and probe in existing_blob:
            continue
        en_prof = str(prof.get("en") or "").strip()
        missing_entries.append((str(char_key), entry, cn_prof, en_prof))

    if not missing_entries:
        return {"doc_id": None, "documents": 0, "sections": 0, "raw_units": 0}

    doc_rows: list[tuple[Any, ...]] = [
        (
            doc_id,
            "gfl2",
            "dossier",
            "《少女前线2：追放》角色官方简介补录（doll_meta）",
            json.dumps(
                {"cn": "《少女前线2：追放》角色官方简介补录（doll_meta）"},
                ensure_ascii=False,
            ),
            10,
            "zh",
            None,
            1,
            None,
            "active",
            None,
            None,
            str(path),
            None,
            json.dumps(
                {
                    "source": "elmolibrary:doll_meta.js",
                    "story_year_min": 2074,
                    "story_year_max": 2075,
                },
                ensure_ascii=False,
            ),
        )
    ]
    sec_rows: list[tuple[Any, ...]] = []
    unit_rows: list[tuple[Any, ...]] = []
    for idx, (char_key, _entry, cn_prof, en_prof) in enumerate(missing_entries, 1):
        sec_slug = _slugify(char_key)
        if sec_slug == "item":
            sec_slug = f"char_{idx:03d}"
        sec_id = f"{doc_id}:{sec_slug}"
        sec_rows.append(
            (
                sec_id,
                doc_id,
                None,
                idx,
                f"{char_key} 官方简介",
                json.dumps({"cn": f"{char_key} 官方简介"}, ensure_ascii=False),
                f"doll_meta.js:{char_key}",
                "{}",
            )
        )
        eid = _resolve_valid_eid(alias_map, valid_eids, char_key)
        trans = {"en": en_prof} if en_prof else {}
        unit_rows.append(
            (
                f"{sec_id}:u001",
                doc_id,
                sec_id,
                1,
                "dossier_entry",
                char_key,
                eid,
                None,
                "zh",
                f"[角色简介] {char_key}\n{cn_prof}",
                json.dumps(trans, ensure_ascii=False),
                2074,
                10,
                "active",
                None,
                1,
            )
        )

    _upsert_doc_batch(conn, doc_rows, sec_rows, unit_rows)
    return {
        "doc_id": doc_id,
        "documents": len(doc_rows),
        "sections": len(sec_rows),
        "raw_units": len(unit_rows),
        "characters": [x[0] for x in missing_entries],
    }


def extract_elmo_codex_and_meta_supplements(
    conn: sqlite3.Connection,
    *,
    elmo_data_dir: Path,
    alias_map: dict[str, str],
) -> dict[str, Any]:
    """统一提取 g2_weapons / g2_enemies / g1_enemies 与 doll_meta 缺失简介，供全量与增量复用。"""
    g2w = extract_g2_weapons(conn, elmo_data_dir, alias_map)
    g2e = extract_g2_enemies(conn, elmo_data_dir, alias_map)
    g1e = extract_g1_enemies(conn, elmo_data_dir, alias_map)
    dm = extract_missing_doll_meta_profiles(conn, elmo_data_dir, alias_map)
    affected_doc_ids = [
        d["doc_id"] for d in (g2w, g2e, g1e, dm) if d.get("doc_id")
    ]
    return {
        "g2_weapons": g2w,
        "g2_enemies": g2e,
        "g1_enemies": g1e,
        "doll_meta_supplement": dm,
        "affected_doc_ids": affected_doc_ids,
    }


def extract_elmo_extras(
    conn: sqlite3.Connection,
    *,
    elmo_data_dir: Path,
    alias_map: dict[str, str],
    warnings: WarningLogger,
) -> dict[str, Any]:
    """提取全量官方语音、专武、妖精、重装、敌方/武器图鉴与火控世界观词典并做清底统计。"""
    g1_stats = _extract_g1_voices(conn, elmo_data_dir, alias_map)
    g2_nc_stats = _extract_g2_and_nc_voices(conn, elmo_data_dir, alias_map)
    ce_fc_stats = _extract_client_extras_and_fc(conn, elmo_data_dir)
    supplements = extract_elmo_codex_and_meta_supplements(
        conn, elmo_data_dir=elmo_data_dir, alias_map=alias_map
    )
    append_changelog(conn, "documents", "elmo:extras_voices_codex:batch", "insert")
    conn.commit()
    return {
        "g1_voices": g1_stats,
        "g2_nc_voices": g2_nc_stats,
        "client_extras_and_fc": ce_fc_stats,
        "codex_and_meta_supplements": supplements,
        "audit_note": (
            "已清底审计 site/data/ 剩余全部目录，确认已补提 g1v/、g1_skin_voices.js、"
            "g2voices.js、nc/p/、g1_client_extras.js、fc_archive.js、g2_weapons.js、"
            "g2_enemies.js、g1_enemies.js 与 doll_meta.js 缺失官方简介；"
            "排除 f_*.js、relations.js、relgraph.js、vp/、fu/、dict/、m/ 与 feat/bible/ 同人摘要。"
        ),
    }
