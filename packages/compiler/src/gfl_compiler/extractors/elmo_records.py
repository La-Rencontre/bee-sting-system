"""艾莫图书馆客观档案、实体别名种子、官方漫画与《逆向坍塌》机密图鉴提取器。"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

from gfl_compiler.db.sqlite_store import (
    WarningLogger,
    append_changelog,
    extract_first_json,
    sha256_bytes,
    sha256_file,
    upsert_external_id_map,
)

LANG_PRIORITY = ("cn", "en", "ja", "ko")


def _slugify(value: str) -> str:
    """生成稳定、ASCII 友好的短标识片段。"""
    cleaned = re.sub(r"[^a-zA-Z0-9_.\-]+", "_", value.strip())
    cleaned = cleaned.strip("_").lower()
    return cleaned or "item"


def _normalize_alias_key(text: str) -> str:
    """用于归并实体的最小规范化键（去除空格与大小写差异）。"""
    return re.sub(r"[\s·・\-_\"'“”‘’]+", "", text).lower()


def _is_valid_jieba_term(term: str) -> bool:
    """过滤不适合注入 jieba 自定义词典的过短或纯标点/数字字符串。"""
    t = term.strip()
    if len(t) < 2 or len(t) > 40:
        return False
    if re.fullmatch(r"[\d\s\W_]+", t):
        return False
    # 至少包含一个汉字或连续两个英文字母
    return bool(re.search(r"[\u4e00-\u9fff]{2}|[a-zA-Z]{2}", t))


def _seed_entities_and_aliases(
    conn: sqlite3.Connection,
    elmo_data_dir: Path,
    seed_alias_path: Path,
    generated_alias_path: Path,
    jieba_dict_path: Path,
    warnings: WarningLogger,
) -> tuple[dict[str, int], dict[str, str]]:
    """合并种子词典、glossary.json、dolls.js 与 doll_predecessors.js 写入实体与别名表。"""
    entities_map: dict[str, dict[str, Any]] = {}
    alias_lookup: dict[str, str] = {}
    alias_records: list[tuple[str, str, str, str, int]] = []
    jieba_terms: set[str] = set()

    def register_alias(
        entity_id: str, alias_text: str, lang: str, source: str, count: int = 1
    ) -> None:
        cleaned = alias_text.strip()
        if not cleaned:
            return
        alias_records.append((cleaned, lang, entity_id, source, max(1, int(count))))
        key = _normalize_alias_key(cleaned)
        if key and key not in alias_lookup:
            alias_lookup[key] = entity_id
        if _is_valid_jieba_term(cleaned):
            jieba_terms.add(cleaned)

    def ensure_entity(
        entity_id: str,
        category: str,
        canonical_cn: str,
        names: dict[str, Any] | None = None,
        attrs: dict[str, Any] | None = None,
    ) -> None:
        if entity_id not in entities_map:
            entities_map[entity_id] = {
                "entity_id": entity_id,
                "category": category,
                "canonical_name_cn": canonical_cn or entity_id,
                "names_json": dict(names or {}),
                "attributes_json": dict(attrs or {}),
            }
        else:
            ent = entities_map[entity_id]
            if names:
                ent["names_json"].update({k: v for k, v in names.items() if v})
            if attrs:
                ent["attributes_json"].update(attrs)

    # 1) config/alias_map.json 手工种子
    if seed_alias_path.exists():
        seed = json.loads(seed_alias_path.read_text(encoding="utf-8"))
        for item in seed.get("entities", []):
            eid = str(item["canonical_id"])
            cname = str(item["canonical_name"])
            ensure_entity(
                eid,
                str(item.get("category", "character")),
                cname,
                {"cn": cname},
                {"works": item.get("works", [])},
            )
            register_alias(eid, cname, "cn", "seed_alias_map", 10)
            for al in item.get("aliases", []):
                lang = "cn" if re.search(r"[\u4e00-\u9fff]", str(al)) else "en"
                register_alias(eid, str(al), lang, "seed_alias_map", 5)
        for jt in seed.get("jieba_extra_terms", []):
            if _is_valid_jieba_term(str(jt)):
                jieba_terms.add(str(jt).strip())

    # 2) doll_predecessors.js 优先于 glossary.json 加载，防止《追放》改名落地角色在词条阶段分裂
    pred_path = elmo_data_dir / "doll_predecessors.js"
    pred_data: dict[str, Any] = {}
    if pred_path.exists():
        pred_data = extract_first_json(pred_path.read_text(encoding="utf-8"))
        for g2_name, info in pred_data.items():
            g1_name = str(info.get("name") or "").strip()
            matched_eid = None
            for cand in [g2_name, g1_name, *(info.get("names") or [])]:
                k = _normalize_alias_key(str(cand))
                if k in alias_lookup:
                    matched_eid = alias_lookup[k]
                    break
            eid = matched_eid or f"doll:{_slugify(g1_name or g2_name)}"
            ensure_entity(
                eid,
                "character",
                str(g2_name),
                {"cn": g2_name, "gfl1_name": g1_name},
                {"gfl1_no": info.get("g1no"), "predecessor_source": info.get("source")},
            )
            register_alias(eid, str(g2_name), "cn", "elmo_predecessors", 10)
            if g1_name:
                register_alias(eid, g1_name, "cn", "elmo_predecessors", 10)
            for idx, nm in enumerate(info.get("names") or []):
                lang = ("en", "cn", "ja", "ko")[idx] if idx < 4 else "other"
                register_alias(eid, str(nm), lang, "elmo_predecessors", 3)

    # 3) feat/glossary.json (986 词条)
    glossary_path = elmo_data_dir / "feat" / "glossary.json"
    glossary_count = 0
    if glossary_path.exists():
        gdata = json.loads(glossary_path.read_text(encoding="utf-8"))
        for entry in gdata.get("entries", []):
            glossary_count += 1
            pri = entry.get("pri") or {}
            cn_name = str(pri.get("cn") or pri.get("en") or entry["id"]).strip()
            # 检查是否已在种子/前身别名里
            matched_eid = None
            for cand in [cn_name, *pri.values()]:
                if isinstance(cand, str):
                    k = _normalize_alias_key(cand)
                    if k in alias_lookup:
                        matched_eid = alias_lookup[k]
                        break
            eid = matched_eid or f"{entry.get('cat', 'entity')}:{entry['id']}"
            ensure_entity(
                eid,
                str(entry.get("cat", "entity")),
                cn_name,
                pri,
                {"glossary_id": entry["id"], "curated_by": entry.get("cb")},
            )
            for lang, val in pri.items():
                if isinstance(val, str) and val.strip():
                    register_alias(eid, val, lang, "elmo_glossary_pri", 5)
            for lang, forms in (entry.get("f") or {}).items():
                if not isinstance(forms, list):
                    continue
                for form_item in forms:
                    if isinstance(form_item, list) and form_item:
                        text_form = str(form_item[0]).strip()
                        freq = (
                            int(form_item[2])
                            if len(form_item) > 2 and isinstance(form_item[2], (int, float))
                            else 1
                        )
                        register_alias(eid, text_form, lang, "elmo_glossary", freq)
    else:
        warnings.warn("elmo_records", "missing_glossary", "缺少 feat/glossary.json")

    # 4) dolls.js（确保跨作同名/前身人形聚拢到同一 entity_id）

    dolls_path = elmo_data_dir / "dolls.js"
    dolls_seeded = 0
    if dolls_path.exists():
        dolls_obj = extract_first_json(dolls_path.read_text(encoding="utf-8"))
        for game_key in ("g2", "g1"):
            for item in dolls_obj.get(game_key, []):
                dolls_seeded += 1
                k_name = str(item.get("k") or "").strip()
                names_arr = item.get("n") or []
                cn_name = str(names_arr[1] if len(names_arr) > 1 else k_name).strip() or k_name
                matched_eid = None
                for cand in [k_name, cn_name, *names_arr]:
                    nk = _normalize_alias_key(str(cand))
                    if nk in alias_lookup:
                        matched_eid = alias_lookup[nk]
                        break
                eid = matched_eid or f"doll:{game_key}_{_slugify(k_name or cn_name)}"
                aff_arr = item.get("aff") or []
                ensure_entity(
                    eid,
                    "character",
                    cn_name,
                    {
                        lang: str(names_arr[idx])
                        for idx, lang in enumerate(("en", "cn", "ja", "ko"))
                        if idx < len(names_arr) and names_arr[idx]
                    },
                    {
                        f"{game_key}_book": item.get("book"),
                        f"{game_key}_affiliation": aff_arr[1] if len(aff_arr) > 1 else None,
                    },
                )
                if k_name:
                    register_alias(eid, k_name, "cn", f"elmo_dolls_{game_key}", 5)
                for idx, nm in enumerate(names_arr):
                    lang = ("en", "cn", "ja", "ko")[idx] if idx < 4 else "other"
                    if nm:
                        register_alias(eid, str(nm), lang, f"elmo_dolls_{game_key}", 5)

    # 3b) nc/dolls.js (93 云图人形) & rc/dolls_rc.js (27 逆向坍塌角色)
    nc_dolls_path = elmo_data_dir / "nc" / "dolls.js"
    if nc_dolls_path.exists():
        nc_dolls = extract_first_json(nc_dolls_path.read_text(encoding="utf-8"))
        for item in nc_dolls:
            k_slug = str(item.get("k") or "").strip()
            names_arr = item.get("n") or []
            cn_name = str(names_arr[1] if len(names_arr) > 1 else k_slug).strip() or k_slug
            matched_eid = None
            for cand in [cn_name, k_slug, *names_arr]:
                nk = _normalize_alias_key(str(cand))
                if nk in alias_lookup:
                    matched_eid = alias_lookup[nk]
                    break
            eid = matched_eid or f"doll:nc_{_slugify(k_slug or cn_name)}"
            ensure_entity(
                eid,
                "character",
                cn_name,
                {
                    lang: str(names_arr[idx])
                    for idx, lang in enumerate(("en", "cn", "ja", "ko"))
                    if idx < len(names_arr) and names_arr[idx]
                },
                {"nc_key": k_slug, "nc_role": item.get("role")},
            )
            if k_slug:
                register_alias(eid, k_slug, "en", "elmo_nc_dolls", 3)
            for idx, nm in enumerate(names_arr):
                lang = ("en", "cn", "ja", "ko")[idx] if idx < 4 else "other"
                if nm:
                    register_alias(eid, str(nm), lang, "elmo_nc_dolls", 5)

    rc_dolls_path = elmo_data_dir / "rc" / "dolls_rc.js"
    if rc_dolls_path.exists():
        rc_dolls = extract_first_json(rc_dolls_path.read_text(encoding="utf-8"))
        for item in rc_dolls:
            k_slug = str(item.get("k") or "").strip()
            names_arr = item.get("n") or []
            cn_name = str(names_arr[1] if len(names_arr) > 1 else k_slug).strip() or k_slug
            matched_eid = None
            for cand in [cn_name, k_slug, *names_arr]:
                nk = _normalize_alias_key(str(cand))
                if nk in alias_lookup:
                    matched_eid = alias_lookup[nk]
                    break
            eid = matched_eid or f"doll:rc_{_slugify(k_slug or cn_name)}"
            ensure_entity(
                eid,
                "character",
                cn_name,
                {
                    lang: str(names_arr[idx])
                    for idx, lang in enumerate(("en", "cn", "ja", "ko"))
                    if idx < len(names_arr) and names_arr[idx]
                },
                {"rc_key": k_slug, "rc_uid": item.get("uid")},
            )
            if k_slug:
                register_alias(eid, k_slug, "en", "elmo_rc_dolls", 3)
            for idx, nm in enumerate(names_arr):
                lang = ("en", "cn", "ja", "ko")[idx] if idx < 4 else "other"
                if nm:
                    register_alias(eid, str(nm), lang, "elmo_rc_dolls", 5)

    # 3c) doll_versions.js（跨 g1/g2/nc 精确绑定同一角色别名）
    dv_path = elmo_data_dir / "doll_versions.js"
    if dv_path.exists():
        dv_obj = extract_first_json(dv_path.read_text(encoding="utf-8"))
        for key_label, mapping in dv_obj.items():
            if not isinstance(mapping, dict):
                continue
            cands = [
                str(mapping.get("g2") or "").strip(),
                str(mapping.get("nc") or "").strip(),
                str(key_label).split(":", 1)[-1].strip(),
            ]
            hit_eid = next(
                (
                    alias_lookup[nk]
                    for c in cands
                    if c and (nk := _normalize_alias_key(c)) in alias_lookup
                ),
                None,
            )
            if hit_eid:
                for c in cands:
                    if c:
                        lang = "cn" if re.search(r"[\u4e00-\u9fff]", c) else "en"
                        register_alias(hit_eid, c, lang, "elmo_doll_versions", 6)

    # 写入 SQLite entities 与 entity_aliases
    conn.executemany(
        """
        INSERT OR REPLACE INTO entities (
            entity_id, category, canonical_name_cn, names_json, attributes_json
        ) VALUES (?, ?, ?, ?, ?)
        """,
        [
            (
                e["entity_id"],
                e["category"],
                e["canonical_name_cn"],
                json.dumps(e["names_json"], ensure_ascii=False),
                json.dumps(e["attributes_json"], ensure_ascii=False),
            )
            for e in entities_map.values()
        ],
    )
    for e in entities_map.values():
        attrs = e.get("attributes_json") or {}
        for attr_key, ext_src in (
            ("g1_book", "elmo_dolls_g1"),
            ("g2_book", "elmo_dolls_g2"),
            ("nc_key", "elmo_nc_dolls"),
            ("rc_key", "elmo_rc_dolls"),
        ):
            ext_val = attrs.get(attr_key)
            if ext_val:
                upsert_external_id_map(
                    conn,
                    external_source=ext_src,
                    external_id=str(ext_val),
                    internal_table="entities",
                    internal_id=str(e["entity_id"]),
                )
    conn.executemany(
        """
        INSERT OR IGNORE INTO entity_aliases (
            alias_text, lang, entity_id, source, attested_count
        ) VALUES (?, ?, ?, ?, ?)
        """,
        alias_records,
    )

    # 构建只保留无歧义的反向映射 (norm_alias -> entity_id) 供剧本说话人链接
    norm_to_eids: dict[str, set[str]] = defaultdict(set)
    for alias_text, _lang, eid, _src, _cnt in alias_records:
        nk = _normalize_alias_key(alias_text)
        if nk:
            norm_to_eids[nk].add(eid)
    unambiguous_map = {nk: next(iter(eids)) for nk, eids in norm_to_eids.items() if len(eids) == 1}

    # 导出 config/alias_map.generated.json & config/jieba_gfl_dict.txt
    generated_payload = {
        "schema_version": "1.0",
        "generated_from": [
            "config/alias_map.json",
            "feat/glossary.json",
            "dolls.js",
            "doll_predecessors.js",
        ],
        "entity_count": len(entities_map),
        "entities": [
            {
                "entity_id": e["entity_id"],
                "category": e["category"],
                "canonical_name_cn": e["canonical_name_cn"],
                "names": e["names_json"],
                "attributes": e["attributes_json"],
            }
            for e in sorted(entities_map.values(), key=lambda x: x["entity_id"])
        ],
    }
    generated_alias_path.parent.mkdir(parents=True, exist_ok=True)
    generated_alias_path.write_text(
        json.dumps(generated_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    jieba_lines = [f"{term} 9999 n" for term in sorted(jieba_terms)]
    jieba_dict_path.write_text("\n".join(jieba_lines) + "\n", encoding="utf-8")

    return (
        {
            "entities": len(entities_map),
            "glossary_entries_seen": glossary_count,
            "dolls_js_seen": dolls_seeded,
            "predecessors_seen": len(pred_data),
            "jieba_terms": len(jieba_terms),
        },
        unambiguous_map,
    )


def _extract_doll_records(
    conn: sqlite3.Connection,
    elmo_data_dir: Path,
    warnings: WarningLogger,
    alias_map: dict[str, str],
) -> tuple[int, int, int]:
    """提取 doll-records/ 全部 678 名人形的多语档案与语音/履历条目。"""
    rec_dir = elmo_data_dir / "doll-records"
    index_path = rec_dir / "index.js"
    index_obj = extract_first_json(index_path.read_text(encoding="utf-8"))
    dolls_meta: dict[str, Any] = index_obj.get("dolls", {})

    # 一次性读取所有分片到内存字典：{doll_key: {lang: rec_obj}}
    by_doll_lang: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    decoder = json.JSONDecoder()
    for shard_path in sorted((rec_dir / "shards").glob("*.js")):
        raw_text = shard_path.read_text(encoding="utf-8")
        for line in raw_text.splitlines():
            stripped = line.strip()
            if not stripped.startswith("window.ELMO_RECORD_TEXT["):
                continue
            eq_idx = stripped.find("=")
            if eq_idx == -1:
                continue
            key_part = stripped[len("window.ELMO_RECORD_TEXT[") : stripped.find("]", 20)].strip(
                "\"'"
            )
            if "|" not in key_part:
                warnings.warn(
                    "doll_records",
                    "unexpected_record_key",
                    f"无法识别人形记录键: {key_part}",
                    source_path=str(shard_path),
                )
                continue
            doll_key, lang = key_part.rsplit("|", 1)
            obj_start = stripped.find("{", eq_idx)
            rec_obj, _ = decoder.raw_decode(stripped, obj_start)
            by_doll_lang[doll_key][lang] = rec_obj

    doc_rows: list[tuple[Any, ...]] = []
    sec_rows: list[tuple[Any, ...]] = []
    unit_rows: list[tuple[Any, ...]] = []

    for doll_key, meta in sorted(dolls_meta.items()):
        lang_records = by_doll_lang.get(doll_key, {})
        if not lang_records:
            warnings.warn(
                "doll_records",
                "missing_doll_shard_records",
                f"索引中的人形 {doll_key} 未在分片中找到正文",
                source_path=str(index_path),
            )
            continue

        work_prefix, raw_slug = doll_key.split(":", 1) if ":" in doll_key else ("gfl1", doll_key)
        work = "nc" if work_prefix == "nc" else work_prefix
        if re.fullmatch(r"[a-zA-Z0-9_.\-]+", raw_slug):
            doll_slug = raw_slug.lower()
        else:
            ascii_part = re.sub(r"[^a-zA-Z0-9]+", "_", raw_slug).strip("_").lower()
            h8 = sha256_bytes(doll_key.encode("utf-8"))[:8]
            src_id = meta.get("sourceId")
            prefix = ascii_part or (f"id{src_id}" if src_id is not None else "doll")
            doll_slug = f"{prefix}_{h8}"

        primary_lang_code = next(
            (lc for lc in LANG_PRIORITY if lc in lang_records),
            next(iter(sorted(lang_records.keys()))),
        )
        primary_obj = lang_records[primary_lang_code]
        lang_primary_iso = "zh" if primary_lang_code == "cn" else primary_lang_code

        title_cn = str(
            (lang_records.get("cn") or {}).get("name") or primary_obj.get("name") or doll_key
        )
        names_dict = {lc: obj.get("name") for lc, obj in lang_records.items() if obj.get("name")}
        doc_id = f"{work}:doll:{doll_slug}"

        matched_entity = None
        for cand in [title_cn, raw_slug, *names_dict.values()]:
            if isinstance(cand, str):
                nk = _normalize_alias_key(cand)
                if nk in alias_map:
                    matched_entity = alias_map[nk]
                    break

        doc_rows.append(
            (
                doc_id,
                work,
                "dossier",
                title_cn,
                json.dumps(names_dict, ensure_ascii=False),
                10,
                lang_primary_iso,
                None,
                1,
                None,
                "active",
                None,
                None,
                str(index_path),
                None,
                json.dumps(
                    {
                        "doll_key": doll_key,
                        "source_id": meta.get("sourceId"),
                        "languages": sorted(lang_records.keys()),
                    },
                    ensure_ascii=False,
                ),
            )
        )

        # 构建 3 个固定分节：intro, facts, records（仅在存在内容时写入单元）
        unit_counter = 0

        # 1) intro
        intro_texts: dict[str, str] = {}
        intro_source = ""
        for lc, obj in lang_records.items():
            intro = obj.get("intro")
            if isinstance(intro, dict) and (intro.get("text") or "").strip():
                intro_texts[lc] = str(intro["text"]).strip()
                if not intro_source and intro.get("source"):
                    intro_source = str(intro["source"])
        if intro_texts:
            sec_id = f"{doc_id}:intro"
            sec_rows.append(
                (
                    sec_id,
                    doc_id,
                    None,
                    0,
                    "角色简介",
                    json.dumps({"cn": "角色简介", "en": "Introduction"}, ensure_ascii=False),
                    intro_source,
                    "{}",
                )
            )
            p_text = intro_texts.get(primary_lang_code) or next(iter(intro_texts.values()))
            trans = {lc: t for lc, t in intro_texts.items() if lc != primary_lang_code}
            unit_counter += 1
            unit_rows.append(
                (
                    f"{work}:doll:{doll_slug}:intro:u{unit_counter:04d}",
                    doc_id,
                    sec_id,
                    1,
                    "dossier_record",
                    title_cn,
                    matched_entity,
                    None,
                    lang_primary_iso,
                    p_text,
                    json.dumps(trans, ensure_ascii=False),
                    None,
                    10,
                    "active",
                    None,
                    1,
                )
            )

        # 2) facts (按 idx/kind 聚合多语言)
        p_facts = primary_obj.get("facts") or []
        max_facts = max((len(obj.get("facts") or []) for obj in lang_records.values()), default=0)
        if max_facts > 0:
            sec_id = f"{doc_id}:facts"
            sec_rows.append(
                (
                    sec_id,
                    doc_id,
                    None,
                    1,
                    "基础档案属性",
                    json.dumps({"cn": "基础档案属性", "en": "Profile Facts"}, ensure_ascii=False),
                    doll_key,
                    "{}",
                )
            )
            for idx in range(max_facts):
                per_lang: dict[str, str] = {}
                kind = ""
                for lc, obj in lang_records.items():
                    f_list = obj.get("facts") or []
                    if idx < len(f_list) and isinstance(f_list[idx], dict):
                        txt = str(f_list[idx].get("text") or "").strip()
                        if txt:
                            k = str(f_list[idx].get("kind") or "")
                            if not kind and k:
                                kind = k
                            per_lang[lc] = f"[{k}] {txt}" if k else txt
                if not per_lang:
                    continue
                p_txt = per_lang.get(primary_lang_code) or next(iter(per_lang.values()))
                trans = {lc: t for lc, t in per_lang.items() if lc != primary_lang_code}
                if idx < len(p_facts) and not kind and isinstance(p_facts[idx], dict):
                    kind = str(p_facts[idx].get("kind") or "")
                unit_counter += 1
                unit_rows.append(
                    (
                        f"{work}:doll:{doll_slug}:facts:u{unit_counter:04d}",
                        doc_id,
                        sec_id,
                        idx + 1,
                        "dossier_record",
                        title_cn,
                        matched_entity,
                        None,
                        lang_primary_iso,
                        p_txt,
                        json.dumps(trans, ensure_ascii=False),
                        None,
                        10,
                        "active",
                        None,
                        1,
                    )
                )

        # 3) records (武器设定/好感档案/个人记录等)
        max_recs = max((len(obj.get("records") or []) for obj in lang_records.values()), default=0)
        if max_recs > 0:
            sec_id = f"{doc_id}:records"
            sec_rows.append(
                (
                    sec_id,
                    doc_id,
                    None,
                    2,
                    "详细履历与语音记录",
                    json.dumps({"cn": "详细履历与语音记录", "en": "Records"}, ensure_ascii=False),
                    doll_key,
                    "{}",
                )
            )
            for idx in range(max_recs):
                per_lang_rec: dict[str, str] = {}
                sub_id = "rec"
                for lc, obj in lang_records.items():
                    r_list = obj.get("records") or []
                    if idx < len(r_list) and isinstance(r_list[idx], dict):
                        item = r_list[idx]
                        r_txt = str(item.get("text") or "").strip()
                        r_title = str(item.get("title") or "").strip()
                        r_kind = str(item.get("kind") or item.get("id") or "").strip()
                        if sub_id == "rec" and r_kind:
                            sub_id = _slugify(r_kind)
                        combined = f"{r_title}\n{r_txt}".strip() if r_title else r_txt
                        if combined:
                            per_lang_rec[lc] = combined
                if not per_lang_rec:
                    continue
                p_txt = per_lang_rec.get(primary_lang_code) or next(iter(per_lang_rec.values()))
                trans = {lc: t for lc, t in per_lang_rec.items() if lc != primary_lang_code}
                unit_counter += 1
                unit_rows.append(
                    (
                        f"{work}:doll:{doll_slug}:{sub_id}:u{unit_counter:04d}",
                        doc_id,
                        sec_id,
                        idx + 1,
                        "dossier_record",
                        title_cn,
                        matched_entity,
                        None,
                        lang_primary_iso,
                        p_txt,
                        json.dumps(trans, ensure_ascii=False),
                        None,
                        10,
                        "active",
                        None,
                        1,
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
    for d_row in doc_rows:
        try:
            d_meta = json.loads(str(d_row[15]))
            d_key = d_meta.get("doll_key")
            if d_key:
                upsert_external_id_map(
                    conn,
                    external_source="elmo_doll_records",
                    external_id=str(d_key),
                    internal_table="documents",
                    internal_id=str(d_row[0]),
                )
        except json.JSONDecodeError:
            continue
    append_changelog(conn, "documents", "elmo:doll-records:batch", "insert")
    return len(doc_rows), len(sec_rows), len(unit_rows)


def _extract_rc_codex(
    conn: sqlite3.Connection,
    elmo_data_dir: Path,
) -> tuple[int, int, int]:
    """提取 rc/codex_rc.js 的 55 个关键术语词条与 48 份机密文件档案元数据。"""
    codex_path = elmo_data_dir / "rc" / "codex_rc.js"
    codex = extract_first_json(codex_path.read_text(encoding="utf-8"))
    codex_sha = sha256_file(codex_path)

    doc_id = "rc:codex:main"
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
            "rc",
            "codex",
            "《逆向坍塌》图鉴词条与机密文件档案",
            json.dumps({"cn": "《逆向坍塌》图鉴词条与机密文件档案"}, ensure_ascii=False),
            10,
            "zh",
            None,
            1,
            None,
            "active",
            None,
            None,
            str(codex_path),
            codex_sha,
            json.dumps(
                {k: len(v) for k, v in codex.items() if isinstance(v, list)},
                ensure_ascii=False,
            ),
        ),
    )

    sec_rows: list[tuple[Any, ...]] = [
        (
            f"{doc_id}:keywords",
            doc_id,
            None,
            0,
            "核心术语词典 (Keywords)",
            json.dumps({"cn": "核心术语词典", "en": "Keywords"}, ensure_ascii=False),
            "codex_rc.keywords",
            "{}",
        ),
        (
            f"{doc_id}:secrets",
            doc_id,
            None,
            1,
            "机密文件索引档案 (Secrets)",
            json.dumps({"cn": "机密文件索引档案", "en": "Secrets"}, ensure_ascii=False),
            "codex_rc.secrets",
            "{}",
        ),
        (
            f"{doc_id}:units",
            doc_id,
            None,
            2,
            "我方单位与换装档案 (Units)",
            json.dumps({"cn": "我方单位与换装档案", "en": "Units"}, ensure_ascii=False),
            "codex_rc.units",
            "{}",
        ),
        (
            f"{doc_id}:enemies",
            doc_id,
            None,
            3,
            "敌方单位图鉴 (Enemies)",
            json.dumps({"cn": "敌方单位图鉴", "en": "Enemies"}, ensure_ascii=False),
            "codex_rc.enemies",
            "{}",
        ),
        (
            f"{doc_id}:items",
            doc_id,
            None,
            4,
            "关键道具与情报物品 (Items)",
            json.dumps({"cn": "关键道具与情报物品", "en": "Items"}, ensure_ascii=False),
            "codex_rc.items",
            "{}",
        ),
        (
            f"{doc_id}:tips",
            doc_id,
            None,
            5,
            "世界观与战术贴士 (Tips)",
            json.dumps({"cn": "世界观与战术贴士", "en": "Tips"}, ensure_ascii=False),
            "codex_rc.tips",
            "{}",
        ),
        (
            f"{doc_id}:voices",
            doc_id,
            None,
            6,
            "角色语音索引 (Voices)",
            json.dumps({"cn": "角色语音索引", "en": "Voices"}, ensure_ascii=False),
            "codex_rc.voices",
            "{}",
        ),
    ]

    def _fmt_kw(t_list: list[Any], c_list: list[Any], d_list: list[Any], pos: int) -> str:
        t_v = t_list[pos] if pos < len(t_list) else ""
        c_v = c_list[pos] if pos < len(c_list) else ""
        d_v = d_list[pos] if pos < len(d_list) else ""
        if not (t_v or d_v):
            return ""
        head = f"[{c_v}] {t_v}" if c_v else str(t_v)
        return f"{head}\n{d_v}".strip()

    def _fmt_sec(pkg_list: list[Any], t_list: list[Any], pos: int) -> str:
        p_v = pkg_list[pos] if pos < len(pkg_list) else ""
        t_v = t_list[pos] if pos < len(t_list) else ""
        if not (p_v or t_v):
            return ""
        return f"{p_v} — {t_v}".strip(" —")

    def _fmt_pair(title_list: list[Any], body_list: list[Any], pos: int) -> str:
        t_v = title_list[pos] if pos < len(title_list) else ""
        b_v = body_list[pos] if pos < len(body_list) else ""
        if not (t_v or b_v):
            return ""
        return f"{t_v}\n{b_v}".strip()

    unit_rows: list[tuple[Any, ...]] = []
    # 55 keywords
    for idx, kw in enumerate(codex.get("keywords", []), 1):
        t_arr = kw.get("t") or []
        c_arr = kw.get("c") or []
        d_arr = kw.get("d") or []
        tw_t = kw.get("tw") or ""

        cn_text = _fmt_kw(t_arr, c_arr, d_arr, 1) or _fmt_kw(t_arr, c_arr, d_arr, 0)
        trans = {}
        for pos, lc in ((0, "en"), (2, "ja"), (3, "ko")):
            val = _fmt_kw(t_arr, c_arr, d_arr, pos)
            if val:
                trans[lc] = val
        if tw_t:
            trans["tw_title"] = str(tw_t)

        unit_rows.append(
            (
                f"rc:codex:keyword:{kw.get('id', idx)}:u{idx:03d}",
                doc_id,
                f"{doc_id}:keywords",
                idx,
                "codex_entry",
                None,
                None,
                None,
                "zh" if _fmt_kw(t_arr, c_arr, d_arr, 1) else "en",
                cn_text,
                json.dumps(trans, ensure_ascii=False),
                None,
                10,
                "active",
                None,
                1,
            )
        )

    # 48 secrets
    for idx, sec in enumerate(codex.get("secrets", []), 1):
        pkg = sec.get("pkg") or []
        t_arr = sec.get("t") or []

        cn_text = _fmt_sec(pkg, t_arr, 1) or _fmt_sec(pkg, t_arr, 0)
        trans = {
            lc: val
            for pos, lc in ((0, "en"), (2, "ja"), (3, "ko"))
            if (val := _fmt_sec(pkg, t_arr, pos))
        }
        trans["meta"] = {
            "secret_id": sec.get("id"),
            "pid": sec.get("pid"),
            "rc_secret_ch_idx": sec.get("ci"),
        }
        unit_rows.append(
            (
                f"rc:codex:secret:{sec.get('id', idx)}:u{idx:03d}",
                doc_id,
                f"{doc_id}:secrets",
                idx,
                "codex_entry",
                None,
                None,
                None,
                "zh" if _fmt_sec(pkg, t_arr, 1) else "en",
                cn_text,
                json.dumps(trans, ensure_ascii=False),
                None,
                10,
                "active",
                None,
                1,
            )
        )

    # 18 units
    for idx, item in enumerate(codex.get("units", []), 1):
        role_arr = item.get("role") or []
        skin_arr = item.get("skin") or []
        des_arr = item.get("des") or []
        t_titles = [
            f"{role_arr[i] if i < len(role_arr) else ''} - "
            f"{skin_arr[i] if i < len(skin_arr) else ''}".strip(" -")
            for i in range(4)
        ]
        cn_text = _fmt_pair(t_titles, des_arr, 1) or _fmt_pair(t_titles, des_arr, 0)
        trans = {
            lc: val
            for pos, lc in ((0, "en"), (2, "ja"), (3, "ko"))
            if (val := _fmt_pair(t_titles, des_arr, pos))
        }
        unit_rows.append(
            (
                f"rc:codex:units:{item.get('id', idx)}:u{idx:03d}",
                doc_id,
                f"{doc_id}:units",
                idx,
                "codex_entry",
                role_arr[1] if len(role_arr) > 1 else None,
                None,
                None,
                "zh" if _fmt_pair(t_titles, des_arr, 1) else "en",
                cn_text,
                json.dumps(trans, ensure_ascii=False),
                None,
                10,
                "active",
                None,
                1,
            )
        )

    # 145 enemies
    for idx, item in enumerate(codex.get("enemies", []), 1):
        t_arr = item.get("t") or []
        b_arr = item.get("b") or []
        cn_text = _fmt_pair(t_arr, b_arr, 1) or _fmt_pair(t_arr, b_arr, 0)
        trans = {
            lc: val
            for pos, lc in ((0, "en"), (2, "ja"), (3, "ko"))
            if (val := _fmt_pair(t_arr, b_arr, pos))
        }
        unit_rows.append(
            (
                f"rc:codex:enemies:{item.get('id', idx)}:u{idx:03d}",
                doc_id,
                f"{doc_id}:enemies",
                idx,
                "codex_entry",
                None,
                None,
                None,
                "zh" if _fmt_pair(t_arr, b_arr, 1) else "en",
                cn_text,
                json.dumps(trans, ensure_ascii=False),
                None,
                10,
                "active",
                None,
                1,
            )
        )

    # 100 items
    for idx, item in enumerate(codex.get("items", []), 1):
        t_arr = item.get("t") or []
        d_arr = item.get("d") or []
        cn_text = _fmt_pair(t_arr, d_arr, 1) or _fmt_pair(t_arr, d_arr, 0)
        trans = {
            lc: val
            for pos, lc in ((0, "en"), (2, "ja"), (3, "ko"))
            if (val := _fmt_pair(t_arr, d_arr, pos))
        }
        unit_rows.append(
            (
                f"rc:codex:items:{item.get('id', idx)}:u{idx:03d}",
                doc_id,
                f"{doc_id}:items",
                idx,
                "codex_entry",
                None,
                None,
                None,
                "zh" if _fmt_pair(t_arr, d_arr, 1) else "en",
                cn_text,
                json.dumps(trans, ensure_ascii=False),
                None,
                10,
                "active",
                None,
                1,
            )
        )

    # 278 tips
    for idx, tip_arr in enumerate(codex.get("tips", []), 1):
        if not isinstance(tip_arr, list):
            continue
        cn_text = (tip_arr[1] if len(tip_arr) > 1 and tip_arr[1] else "") or (
            tip_arr[0] if tip_arr else ""
        )
        if not cn_text:
            continue
        trans = {
            lc: str(tip_arr[pos])
            for pos, lc in ((0, "en"), (2, "ja"), (3, "ko"))
            if pos < len(tip_arr) and tip_arr[pos]
        }
        unit_rows.append(
            (
                f"rc:codex:tips:{idx}:u{idx:03d}",
                doc_id,
                f"{doc_id}:tips",
                idx,
                "codex_entry",
                None,
                None,
                None,
                "zh" if (len(tip_arr) > 1 and tip_arr[1]) else "en",
                str(cn_text),
                json.dumps(trans, ensure_ascii=False),
                None,
                10,
                "active",
                None,
                1,
            )
        )

    # 20 voices (角色语音索引表)
    voices_dict = codex.get("voices") or {}
    for idx, (char_key, clips) in enumerate(sorted(voices_dict.items()), 1):
        labels = [str(c.get("l") or c.get("k") or "") for c in clips if isinstance(c, dict)]
        summary_text = f"[{char_key}] 语音条目 ({len(clips)} 项): " + ", ".join(labels)
        unit_rows.append(
            (
                f"rc:codex:voices:{_slugify(char_key)}:u{idx:03d}",
                doc_id,
                f"{doc_id}:voices",
                idx,
                "codex_entry",
                char_key,
                None,
                None,
                "en",
                summary_text,
                json.dumps(
                    {"clip_count": len(clips), "keys": [c.get("k") for c in clips]},
                    ensure_ascii=False,
                ),
                None,
                10,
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
    append_changelog(conn, "documents", doc_id, "insert")
    return 1, len(sec_rows), len(unit_rows)


def _extract_comics(
    conn: sqlite3.Connection,
    elmo_data_dir: Path,
    warnings: WarningLogger,
    alias_map: dict[str, str],
) -> tuple[int, int, int]:
    """提取 comics.js 与 comics_tr.js 官方漫画系列的多语气泡台词。"""
    comics_meta_path = elmo_data_dir / "comics.js"
    comics_tr_path = elmo_data_dir / "comics_tr.js"
    series_list: list[dict[str, Any]] = extract_first_json(
        comics_meta_path.read_text(encoding="utf-8")
    )
    tr_map: dict[str, Any] = extract_first_json(comics_tr_path.read_text(encoding="utf-8"))

    doc_rows: list[tuple[Any, ...]] = []
    sec_rows: list[tuple[Any, ...]] = []
    unit_rows: list[tuple[Any, ...]] = []

    work_norm = {"g1": "gfl1", "gfl1": "gfl1", "g2": "gfl2", "gfl2": "gfl2", "nc": "nc", "rc": "rc"}

    for s_meta in series_list:
        sid = str(s_meta["id"])
        work = work_norm.get(str(s_meta.get("g", "gfl1")), "gfl1")
        tr_vols = tr_map.get(sid)
        if not tr_vols:
            warnings.warn(
                "comics",
                "comic_series_without_text_bubbles",
                f"漫画系列 {sid} 在 comics_tr.js 中无气泡文本（仅含图片），跳过文本抽取",
                source_path=str(comics_meta_path),
                details={"series_id": sid, "kind": s_meta.get("kind")},
            )
            continue

        doc_id = f"{work}:comic:{_slugify(sid)}"
        doc_rows.append(
            (
                doc_id,
                work,
                "comic",
                f"官方漫画 {sid}",
                json.dumps(
                    {"id": sid, "kind": s_meta.get("kind"), "by": s_meta.get("by")},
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
                str(comics_tr_path),
                None,
                json.dumps({"series_id": sid, "kind": s_meta.get("kind")}, ensure_ascii=False),
            )
        )

        # 排序卷号（支持数字字符串或非纯数字）
        def vol_sort_key(item: tuple[str, Any]) -> tuple[int, int, str]:
            k = item[0]
            return (0, int(k), k) if k.isdigit() else (1, 0, k)

        for v_order, (vol_key, vol_data) in enumerate(sorted(tr_vols.items(), key=vol_sort_key), 1):
            titles = vol_data.get("titles") or {}
            title_cn = str(
                titles.get("cn") or titles.get("en") or titles.get("ja") or f"{sid} #{vol_key}"
            )
            sec_id = f"{doc_id}:v{vol_key}"
            sec_rows.append(
                (
                    sec_id,
                    doc_id,
                    None,
                    v_order,
                    title_cn,
                    json.dumps(titles, ensure_ascii=False),
                    f"{sid}:vol:{vol_key}",
                    "{}",
                )
            )
            bubble_order = 0
            for page_idx, page_bubbles in enumerate(vol_data.get("pages") or [], 1):
                if not isinstance(page_bubbles, list):
                    continue
                for b_idx, bubble in enumerate(page_bubbles, 1):
                    t_dict = bubble.get("t") or {}
                    p_lc = next((lc for lc in LANG_PRIORITY if (t_dict.get(lc) or "").strip()), "")
                    if not p_lc:
                        continue
                    p_txt = str(t_dict[p_lc]).strip()
                    speaker = str(bubble.get("s") or "").strip() or None
                    eid = alias_map.get(_normalize_alias_key(speaker)) if speaker else None
                    trans = {
                        lc: str(val).strip()
                        for lc, val in t_dict.items()
                        if lc != p_lc and str(val or "").strip()
                    }
                    bubble_order += 1
                    unit_rows.append(
                        (
                            f"{work}:comic:{_slugify(sid)}:v{vol_key}:p{page_idx:03d}:b{b_idx:03d}",
                            doc_id,
                            sec_id,
                            bubble_order,
                            "comic_bubble",
                            speaker,
                            eid,
                            None,
                            "zh" if p_lc == "cn" else p_lc,
                            p_txt,
                            json.dumps(trans, ensure_ascii=False),
                            None,
                            10,
                            "active",
                            None,
                            1,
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
    append_changelog(conn, "documents", "elmo:comics:batch", "insert")
    return len(doc_rows), len(sec_rows), len(unit_rows)


def extract_elmo_records(
    conn: sqlite3.Connection,
    *,
    elmo_data_dir: Path,
    seed_alias_path: Path,
    generated_alias_path: Path,
    jieba_dict_path: Path,
    warnings: WarningLogger,
) -> dict[str, Any]:
    """执行艾莫实体种子构建与客观档案（人形/图鉴/漫画）全量提取。"""
    entity_stats, alias_map = _seed_entities_and_aliases(
        conn,
        elmo_data_dir=elmo_data_dir,
        seed_alias_path=seed_alias_path,
        generated_alias_path=generated_alias_path,
        jieba_dict_path=jieba_dict_path,
        warnings=warnings,
    )
    d_docs, d_secs, d_units = _extract_doll_records(conn, elmo_data_dir, warnings, alias_map)
    c_docs, c_secs, c_units = _extract_rc_codex(conn, elmo_data_dir)
    m_docs, m_secs, m_units = _extract_comics(conn, elmo_data_dir, warnings, alias_map)
    conn.commit()
    return {
        "entities": entity_stats,
        "doll_records": {"documents": d_docs, "sections": d_secs, "raw_units": d_units},
        "rc_codex": {"documents": c_docs, "sections": c_secs, "raw_units": c_units},
        "comics": {"documents": m_docs, "sections": m_secs, "raw_units": m_units},
        "unambiguous_alias_map": alias_map,
    }
