"""支柱一：SQLite FTS5 精确剧本检索、跨作别名归一化与 PageIndex 三维目录树（只读 ?mode=ro）。"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import threading
import weakref
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

import jieba

from gfl_engine.envelope import (
    AdjacentPointer,
    BonusSignals,
    PayloadHit,
    QuarantineSample,
    QuarantineSignal,
    RetconAlert,
    SearchEnvelope,
    estimate_tokens,
    truncate_to_token_budget,
)
from gfl_engine.equivalences import EntityEquivalenceMap
from gfl_engine.glossary import GlossaryIndex
from gfl_engine.sqlite_uri import (
    apply_readonly_pragmas,
    open_sqlite_readonly,
    to_readonly_sqlite_uri,
)

_open_ro = open_sqlite_readonly
_VALID_SHORT_NUMERIC_CODES = frozenset({"416", "191", "95", "97", "15", "12", "404"})
_NON_HIGH_VALUE_FTS_RE = re.compile(
    r"[\uac00-\ud7af\u3040-\u30ff\u0e00-\u0e7f\u0400-\u04ffáéíóúñçãõàâêôûäöüß]"
)
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_FTS_LOW_IDF_STOPWORDS = frozenset(
    {
        "档案",
        "剧情",
        "档案与剧情",
        "设定",
        "设定集",
        "相关",
        "历史",
        "关系",
        "联系",
        "机制",
        "区别",
        "原因",
        "怎么",
        "什么",
        "时期",
        "资料",
        "方面",
        "核心",
        "以及",
        "演变",
        "演进",
        "成立",
        "分裂",
        "修订",
        "吃书",
        "对照",
        "情况",
        "作用",
        "故事",
        "背景",
        "概述",
        "介绍",
        "详情",
        "内容",
        "节点",
        "一下",
        "查一下",
        "查询",
        "关于",
        "条目",
        "原文",
        "检查",
        "附带",
        "路径",
        "请问",
        "帮我",
        "帮忙",
        "调出",
        "看看",
        "列出",
        "总结",
        "说明",
        "或者",
        "并且",
        "这个",
        "那个",
        "这些",
        "那些",
        "里面",
        "其中",
        "对应",
        "具体",
        "详细",
        "有没有",
        "是否",
        "哪些",
        "哪里",
        "扫图",
        "配图",
        "第一",
        "第一章",
        "属于",
        "所属",
        "隶属",
        "哪个",
        "是谁",
        "是什么",
        "怎么回事",
        "干什么",
    }
)
_LEADING_VERB_CHARS = frozenset(
    {
        "见",
        "找",
        "去",
        "到",
        "在",
        "从",
        "被",
        "把",
        "给",
        "向",
        "对",
        "跟",
        "与",
        "和",
        "问",
        "杀",
        "救",
        "抓",
    }
)
_ULTRA_HIGH_FREQ_OR_SKIP = frozenset(
    {
        "人形",
        "战术人形",
        "t doll",
        "tactical t doll",
        "指挥官",
        "指揮官",
        "commander",
        "comandante",
        "kommandant",
        "格里芬",
        "griffin",
        "第一",
        "阶段",
        "行动",
        "时代",
        "战争",
        "基地",
        "世界",
        "事件",
        "小队",
    }
)


def _norm_key(text: str) -> str:
    return re.sub(r"[\s·・\-_\"'“”‘’]+", "", text).lower()


def _sanitize_fts_token(token: str) -> str:
    cleaned = re.sub(r"[\"'*():^{}\[\]\\/.,!?;，。！？；：（）【】《》\-]+", " ", token).strip()
    return cleaned


class PillarOneEngine:
    """零向量依赖的支柱一只读检索引擎（所有数据库访问强制 ?mode=ro）。"""

    def __init__(
        self,
        *,
        ledger_db_path: Path,
        index_p1_db_path: Path,
        jieba_dict_path: Path | None = None,
        entity_equivalences_path: Path | None = None,
        glossary_path: Path | None = None,
        equivalences: EntityEquivalenceMap | None = None,
        glossary: GlossaryIndex | None = None,
    ) -> None:
        self.ledger_db_path = ledger_db_path
        self.index_p1_db_path = index_p1_db_path
        self._entity_cache: (
            tuple[
                tuple[int, int],
                dict[str, str],
                dict[str, dict[str, Any]],
                dict[str, list[str]],
                dict[str, list[dict[str, Any]]],
            ]
            | None
        ) = None
        self._tag_registry_cache: tuple[tuple[int, int], dict[str, dict[str, Any]]] | None = None
        self._retcon_cache: (
            tuple[tuple[int, int], list[tuple[str, str, str, str, int, int, str, list[str]]]] | None
        ) = None
        if equivalences is None:
            if entity_equivalences_path is None:
                cand_eq = (
                    self.ledger_db_path.resolve().parents[2] / "config" / "entity_equivalences.yaml"
                )
                entity_equivalences_path = cand_eq if cand_eq.exists() else None
            self.equivalences = EntityEquivalenceMap.from_yaml(entity_equivalences_path)
        else:
            self.equivalences = equivalences
        if glossary is None:
            if glossary_path is None:
                cand_gl = self.ledger_db_path.resolve().parents[2] / "config" / "gfl_glossary.yaml"
                glossary_path = cand_gl if cand_gl.exists() else None
            self.glossary = GlossaryIndex.from_yaml(glossary_path)
        else:
            self.glossary = glossary
        self._jieba_dict_path = jieba_dict_path
        self._jieba_loaded = False
        self._tls = threading.local()

    @contextlib.contextmanager
    def _ro_conn(self, db_path: Path, slot: str) -> Iterator[sqlite3.Connection]:
        """线程局部复用只读 SQLite 句柄，保留页缓存并在变更或销毁时自动关闭。"""
        st = db_path.stat()
        sig = (str(db_path), st.st_mtime_ns, st.st_size)
        cache: dict[str, tuple[tuple[str, int, int], sqlite3.Connection]] = getattr(
            self._tls, "conns", {}
        )
        if not hasattr(self._tls, "conns"):
            self._tls.conns = cache
        entry = cache.get(slot)
        if entry is None or entry[0] != sig:
            if entry is not None:
                with contextlib.suppress(Exception):
                    entry[1].close()
            conn = sqlite3.connect(
                to_readonly_sqlite_uri(db_path), uri=True, check_same_thread=False
            )
            apply_readonly_pragmas(conn)
            weakref.finalize(self, conn.close)
            cache[slot] = (sig, conn)
        else:
            conn = entry[1]
        yield conn

    def _ensure_jieba(self) -> None:
        if self._jieba_loaded:
            return
        jieba.initialize()
        if self._jieba_dict_path and self._jieba_dict_path.exists():
            jieba.load_userdict(str(self._jieba_dict_path))
        self._jieba_loaded = True

    def _fts_clause(self, clean_term: str) -> str | None:
        """为 jieba.cut_for_search 预分词的 chunks_fts 构造精确/复合 FTS5 子句。"""
        if not clean_term or clean_term in _FTS_LOW_IDF_STOPWORDS:
            return None
        if _CJK_CHAR_RE.search(clean_term):
            self._ensure_jieba()
            subtoks = [
                _sanitize_fts_token(t) for t in jieba.cut(clean_term) if _sanitize_fts_token(t)
            ]
            useful = [t for t in subtoks if len(t) >= 2 and t not in _FTS_LOW_IDF_STOPWORDS] or [
                t for t in subtoks if t not in _FTS_LOW_IDF_STOPWORDS
            ]
            if not useful:
                return None
            if len(useful) == 1:
                return f'"{useful[0]}"'
            if len(useful) <= 4:
                return "(" + " AND ".join(f'"{t}"' for t in useful) + ")"
            # 超过 4 个实词的未切分长句段不强行 AND 截断，交由 OR 逐词展开
            return None
        return f'"{clean_term}"'

    def _get_entity_index(
        self, conn: sqlite3.Connection
    ) -> tuple[
        dict[str, str],
        dict[str, dict[str, Any]],
        dict[str, list[str]],
        dict[str, list[dict[str, Any]]],
    ]:
        st = self.ledger_db_path.stat()
        sig = (st.st_mtime_ns, st.st_size)
        if self._entity_cache is not None and self._entity_cache[0] == sig:
            _, rmap, aent, n2e, al_by = self._entity_cache
            return rmap, aent, n2e, al_by

        ent_cols = {row[1] for row in conn.execute("PRAGMA table_info(entities)").fetchall()}
        has_merged = "merged_into_entity_id" in ent_cols
        ent_sql = (
            "SELECT entity_id, category, canonical_name_cn, names_json, "
            "attributes_json, merged_into_entity_id FROM entities"
            if has_merged
            else "SELECT entity_id, category, canonical_name_cn, names_json, "
            "attributes_json, NULL FROM entities"
        )
        raw_entities = conn.execute(ent_sql).fetchall()
        raw_merges: dict[str, str] = {
            str(r[0]): str(r[5]) for r in raw_entities if r[5] and str(r[5]) != str(r[0])
        }

        def resolve_canonical_eid(eid: str) -> str:
            cur = eid
            for _ in range(5):
                nxt = raw_merges.get(cur)
                if not nxt or nxt == cur:
                    break
                cur = nxt
            return cur

        redirect_map = {str(r[0]): resolve_canonical_eid(str(r[0])) for r in raw_entities}
        all_entities = {
            str(r[0]): {
                "entity_id": str(r[0]),
                "category": r[1],
                "canonical_name_cn": r[2],
                "names": json.loads(r[3] or "{}"),
                "attributes": json.loads(r[4] or "{}"),
                "merged_into_entity_id": str(r[5]) if r[5] else None,
            }
            for r in raw_entities
        }

        all_aliases = conn.execute(
            "SELECT alias_text, lang, entity_id, attested_count FROM entity_aliases"
        ).fetchall()

        norm_to_eids: dict[str, list[str]] = defaultdict(list)
        aliases_by_eid: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for al_txt, lang, raw_eid, cnt in all_aliases:
            canon_eid = redirect_map.get(str(raw_eid), str(raw_eid))
            aliases_by_eid[canon_eid].append({"alias": al_txt, "lang": lang, "attested_count": cnt})
            nk = _norm_key(al_txt)
            if nk and canon_eid not in norm_to_eids[nk]:
                norm_to_eids[nk].append(canon_eid)

        for raw_eid, ent in all_entities.items():
            canon_eid = redirect_map.get(raw_eid, raw_eid)
            nk_cn = _norm_key(ent["canonical_name_cn"])
            if nk_cn and canon_eid not in norm_to_eids[nk_cn]:
                norm_to_eids[nk_cn].append(canon_eid)
            if canon_eid != raw_eid:
                aliases_by_eid[canon_eid].append(
                    {"alias": ent["canonical_name_cn"], "lang": "cn", "attested_count": 1}
                )

        self._entity_cache = (sig, redirect_map, all_entities, norm_to_eids, aliases_by_eid)
        return redirect_map, all_entities, norm_to_eids, aliases_by_eid

    def warmup_cache(self) -> None:
        """预热分词词典、实体别名、标签注册表与吃书索引，消除首轮与热态冗余磁盘扫描。"""
        self._ensure_jieba()
        with self._ro_conn(self.ledger_db_path, "ledger") as conn:
            self._get_entity_index(conn)
            self._get_retcon_rows(conn)
        with self._ro_conn(self.index_p1_db_path, "index") as iconn:
            self.get_tag_registry(iconn)

    def _get_retcon_rows(
        self, lconn: sqlite3.Connection | None = None
    ) -> list[tuple[str, str, str, str, int, int, str, list[str]]]:
        st = self.ledger_db_path.stat()
        sig = (st.st_mtime_ns, st.st_size)
        if self._retcon_cache is not None and self._retcon_cache[0] == sig:
            return self._retcon_cache[1]
        rows: list[tuple[str, str, str, str, int, int, str, list[str]]] = []
        with contextlib.ExitStack() as stack:
            conn = stack.enter_context(_open_ro(self.ledger_db_path)) if lconn is None else lconn
            has_tbl = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retcon_links'"
                ).fetchone()
                is not None
            )
            if has_tbl:
                for rid, topic, old_r, new_r, old_t, new_t, summary, meta_raw in conn.execute(
                    """
                    SELECT retcon_id, topic, old_record_id, new_record_id,
                           old_canon_tier, new_canon_tier, summary, meta_json
                    FROM retcon_links
                    """
                ).fetchall():
                    try:
                        kws = [str(k).lower() for k in (json.loads(meta_raw).get("keywords") or [])]
                    except json.JSONDecodeError:
                        kws = []
                    rows.append(
                        (
                            str(rid),
                            str(topic),
                            str(old_r),
                            str(new_r),
                            int(old_t),
                            int(new_t),
                            str(summary),
                            kws,
                        )
                    )
        self._retcon_cache = (sig, rows)
        return rows

    def resolve_entities(self, names: list[str]) -> list[dict[str, Any]]:
        """批量归一化跨作角色/阵营/术语别名，支持 merged_into_entity_id 与只读等价组自动并联。"""
        results: list[dict[str, Any]] = []
        with self._ro_conn(self.ledger_db_path, "ledger") as conn:
            redirect_map, all_entities, norm_to_eids, aliases_by_eid = self._get_entity_index(conn)
            for query_name in names:
                nk = _norm_key(query_name)
                raw_matched = list(norm_to_eids.get(nk, []))
                for eq_eid in self.equivalences.lookup_alias_entity_ids(nk):
                    if eq_eid not in raw_matched:
                        raw_matched.append(eq_eid)

                # 按只读等价组归并，确保无论输入枪名还是追放名均输出同一等价集合
                grouped_anchors: list[str] = []
                for eid in raw_matched:
                    canon_eq = self.equivalences.canonical_for(eid)
                    anchor = canon_eq if canon_eq in all_entities else eid
                    if anchor in all_entities and anchor not in grouped_anchors:
                        grouped_anchors.append(anchor)

                matches: list[dict[str, Any]] = []
                for eid in grouped_anchors:
                    ent = dict(all_entities[eid])
                    cat_override = self.equivalences.category_override_for(eid)
                    if cat_override and cat_override != ent["category"]:
                        ent["raw_category"] = ent["category"]
                        ent["category"] = cat_override

                    eq_members = self.equivalences.expand_entity_ids([eid])
                    valid_members = [m for m in eq_members if m in all_entities] or [eid]
                    db_sources: list[str] = []
                    merged_aliases: set[str] = set()
                    for mem in valid_members:
                        db_sources.extend([k for k, v in redirect_map.items() if v == mem] or [mem])
                        for al_obj in aliases_by_eid.get(mem, []):
                            merged_aliases.add(str(al_obj["alias"]))
                        mem_cn = str(all_entities[mem].get("canonical_name_cn") or "")
                        if mem_cn:
                            merged_aliases.add(mem_cn)
                    for ex_al in self.equivalences.extra_aliases_for(eid):
                        merged_aliases.add(ex_al)

                    source_eids = list(dict.fromkeys(db_sources))
                    placeholders = ",".join("?" for _ in source_eids)
                    dossiers = conn.execute(
                        f"""
                        SELECT DISTINCT d.doc_id, d.work, d.title_cn
                        FROM documents d
                        JOIN raw_units u ON u.doc_id = d.doc_id
                        WHERE d.doc_type = 'dossier' AND u.entity_id IN ({placeholders})
                        LIMIT 8
                        """,
                        source_eids,
                    ).fetchall()
                    ent_media = self._collect_entity_media_refs(conn, source_eids)
                    match_obj: dict[str, Any] = {
                        **ent,
                        "equivalent_entity_ids": valid_members,
                        "aliases": sorted(a for a in merged_aliases if a),
                        "dossier_docs": [
                            {"doc_id": r[0], "work": r[1], "title_cn": r[2]} for r in dossiers
                        ],
                        "entity_media_refs": ent_media,
                    }
                    matches.append(match_obj)
                results.append(
                    {
                        "query": query_name,
                        "matched": len(matches) > 0,
                        "entities": matches,
                    }
                )
        return results

    def get_tag_registry(
        self, iconn: sqlite3.Connection | None = None
    ) -> dict[str, dict[str, Any]]:
        """运行时读取语义标签注册表（tag_registry），带只读文件签名缓存。"""
        st = self.index_p1_db_path.stat()
        sig = (st.st_mtime_ns, st.st_size)
        if self._tag_registry_cache is not None and self._tag_registry_cache[0] == sig:
            return self._tag_registry_cache[1]

        with contextlib.ExitStack() as stack:
            conn = stack.enter_context(_open_ro(self.index_p1_db_path)) if iconn is None else iconn
            has_tbl = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_registry'"
                ).fetchone()
                is not None
            )
            if not has_tbl:
                return {}
            cols = {row[1] for row in conn.execute("PRAGMA table_info(tag_registry)").fetchall()}
            extra_sel = []
            for opt in ("llm_handling_rule", "disclosure_required", "allowed_values_json"):
                if opt in cols:
                    extra_sel.append(opt)
                elif opt == "disclosure_required":
                    extra_sel.append("0 AS disclosure_required")
                elif opt == "allowed_values_json":
                    extra_sel.append("'[]' AS allowed_values_json")
                else:
                    extra_sel.append("'' AS llm_handling_rule")

            registry: dict[str, dict[str, Any]] = {}
            for row in conn.execute(
                f"""
                SELECT tag_name, namespace, display_name_cn, description_cn,
                       value_type, ui_priority, default_value_json,
                       searchable, display_mode, deprecated_alias, status,
                       {", ".join(extra_sel)}
                FROM tag_registry
                """
            ).fetchall():
                (
                    tag_name,
                    namespace,
                    display_name_cn,
                    description_cn,
                    value_type,
                    ui_priority,
                    default_value_json,
                    searchable,
                    display_mode,
                    deprecated_alias,
                    status,
                    llm_rule,
                    disc_req,
                    allowed_raw,
                ) = row
                try:
                    default_val = json.loads(default_value_json or "null")
                except json.JSONDecodeError:
                    default_val = default_value_json
                try:
                    allowed_vals = json.loads(allowed_raw or "[]")
                except json.JSONDecodeError:
                    allowed_vals = []
                registry[str(tag_name)] = {
                    "tag_name": str(tag_name),
                    "namespace": str(namespace),
                    "display_name_cn": str(display_name_cn),
                    "description_cn": str(description_cn),
                    "value_type": str(value_type),
                    "ui_priority": int(ui_priority),
                    "default_value": default_val,
                    "searchable": bool(searchable),
                    "display_mode": str(display_mode),
                    "deprecated_alias": deprecated_alias,
                    "status": str(status),
                    "llm_handling_rule": str(llm_rule or ""),
                    "disclosure_required": bool(disc_req),
                    "allowed_values": allowed_vals,
                }
            self._tag_registry_cache = (sig, registry)
            return registry

    def reflect_tags(
        self,
        facets: dict[str, Any],
        registry: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """运行时反射：按 tag_registry 自动格式化与回退默认值，容错透传未注册键。"""
        reg = registry if registry is not None else self.get_tag_registry()
        alias_map = {
            str(meta["deprecated_alias"]): tname
            for tname, meta in reg.items()
            if meta.get("deprecated_alias")
        }

        normalized_facets: dict[str, Any] = {}
        for k, v in facets.items():
            canon_k = alias_map.get(k, k)
            if canon_k not in normalized_facets:
                normalized_facets[canon_k] = v

        reflected: list[dict[str, Any]] = []
        seen: set[str] = set()

        for tname, meta in reg.items():
            if meta["status"] != "active":
                continue
            if tname in normalized_facets:
                val = normalized_facets[tname]
                from_default = False
            elif meta["default_value"] is not None and meta["display_mode"] != "internal_only":
                val = meta["default_value"]
                from_default = True
            else:
                seen.add(tname)
                continue
            seen.add(tname)
            if meta["display_mode"] == "internal_only":
                continue
            reflected.append(
                {
                    "tag_name": tname,
                    "display_name_cn": meta["display_name_cn"],
                    "namespace": meta["namespace"],
                    "value": val,
                    "ui_priority": meta["ui_priority"],
                    "display_mode": meta["display_mode"],
                    "from_default": from_default,
                }
            )

        # 未在注册表登记的扩展标签原样透传（永不报错崩溃）
        for k, v in normalized_facets.items():
            if k in seen or k in reg:
                continue
            reflected.append(
                {
                    "tag_name": k,
                    "display_name_cn": k,
                    "namespace": k.split(".", 1)[0] if "." in k else "custom",
                    "value": v,
                    "ui_priority": 10,
                    "display_mode": "inline_badge",
                    "from_default": False,
                    "unregistered_passthrough": True,
                }
            )

        reflected.sort(key=lambda item: (-int(item["ui_priority"]), str(item["tag_name"])))
        return reflected

    def browse_catalog(
        self,
        axis: Literal["work", "entity", "time"],
        *,
        parent_node_id: str | None = None,
        work: str | None = None,
        node_level: Literal["work", "doc_type", "doc", "section"] | None = None,
        entity_query: str | None = None,
        start_year: int | None = None,
        end_year: int | None = None,
        ref_source: str | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        """沿作品书册轴、实体轴或时间轴逐层浏览三维目录（支持按层级批量聚合 M3 摘要）。"""
        if axis == "work":
            with _open_ro(self.index_p1_db_path) as iconn:
                if parent_node_id:
                    where_sql = "parent_node_id = ?"
                    params: list[Any] = [parent_node_id]
                    if node_level:
                        where_sql += " AND node_level = ?"
                        params.append(node_level)
                    rows = iconn.execute(
                        f"""
                        SELECT node_id, parent_node_id, node_level, work, doc_type, doc_id,
                               section_id, title_cn, canon_tier, start_chunk_id, end_chunk_id,
                               chunk_count, char_count, cg_refs_json, summary_cn
                        FROM book_tree_nodes
                        WHERE {where_sql}
                        ORDER BY node_order
                        LIMIT ?
                        """,
                        (*params, limit),
                    ).fetchall()
                elif work:
                    levels = (
                        f"node_level = '{node_level}'"
                        if node_level in {"work", "doc_type", "doc", "section"}
                        else "node_level IN ('doc_type', 'doc')"
                    )
                    rows = iconn.execute(
                        f"""
                        SELECT node_id, parent_node_id, node_level, work, doc_type, doc_id,
                               section_id, title_cn, canon_tier, start_chunk_id, end_chunk_id,
                               chunk_count, char_count, cg_refs_json, summary_cn
                        FROM book_tree_nodes
                        WHERE work = ? AND {levels}
                        ORDER BY node_level DESC, node_order
                        LIMIT ?
                        """,
                        (work, limit),
                    ).fetchall()
                else:
                    target_lv = node_level or "work"
                    rows = iconn.execute(
                        """
                        SELECT node_id, parent_node_id, node_level, work, doc_type, doc_id,
                               section_id, title_cn, canon_tier, start_chunk_id, end_chunk_id,
                               chunk_count, char_count, cg_refs_json, summary_cn
                        FROM book_tree_nodes
                        WHERE node_level = ?
                        ORDER BY node_order
                        LIMIT ?
                        """,
                        (target_lv, limit),
                    ).fetchall()

                # 为自身 summary_cn 为空的 doc 节点按子 section 的真实 M3 摘要做只读即时聚合
                doc_ids_needing_sum = [
                    str(r[5])
                    for r in rows
                    if r[2] == "doc" and r[5] and not str(r[14] or "").strip()
                ]
                doc_agg_summaries: dict[str, str] = {}
                if doc_ids_needing_sum:
                    ph = ",".join("?" for _ in doc_ids_needing_sum)
                    sec_rows = iconn.execute(
                        f"""
                        SELECT doc_id, summary_cn
                        FROM book_tree_nodes
                        WHERE node_level = 'section' AND doc_id IN ({ph})
                          AND summary_cn IS NOT NULL AND TRIM(summary_cn) != ''
                        ORDER BY doc_id, node_order
                        """,
                        doc_ids_needing_sum,
                    ).fetchall()
                    by_doc: dict[str, list[str]] = defaultdict(list)
                    for did_s, ssum in sec_rows:
                        txt_s = str(ssum).strip()
                        if len(by_doc[str(did_s)]) < 2 and txt_s not in by_doc[str(did_s)]:
                            by_doc[str(did_s)].append(txt_s)
                    for did_s, parts in by_doc.items():
                        joined = " | ".join(parts)
                        doc_agg_summaries[did_s] = joined[:240]

            items: list[dict[str, Any]] = []
            m3_count = 0
            for r in rows:
                raw_sum = str(r[14] or "").strip()
                agg_sum = raw_sum or doc_agg_summaries.get(str(r[5] or ""), "")
                has_real = bool(agg_sum)
                if has_real:
                    m3_count += 1
                items.append(
                    {
                        "node_id": r[0],
                        "parent_node_id": r[1],
                        "node_level": r[2],
                        "work": r[3],
                        "doc_type": r[4],
                        "doc_id": r[5],
                        "section_id": r[6],
                        "title_cn": r[7],
                        "canon_tier": r[8],
                        "start_chunk_id": r[9],
                        "end_chunk_id": r[10],
                        "chunk_count": r[11],
                        "char_count": r[12],
                        "cg_refs": json.loads(r[13] or "[]"),
                        "summary_cn": agg_sum or f"[{r[3] or r[2]}] {r[7]}（{r[11]} 切片）",
                        "has_m3_summary": has_real,
                    }
                )
            return {
                "axis": "work",
                "summary_stats": {"returned": len(items), "with_m3_summary": m3_count},
                "items": items,
            }

        if axis == "entity":
            if not entity_query:
                raise ValueError("axis='entity' 必须提供 entity_query")
            resolved = self.resolve_entities([entity_query])
            base_eids = [e["entity_id"] for e in resolved[0]["entities"]] or [entity_query]
            eids = self.equivalences.expand_entity_ids(base_eids)
            placeholders = ",".join("?" for _ in eids)
            with _open_ro(self.index_p1_db_path) as iconn:
                rows = iconn.execute(
                    f"""
                    SELECT json_extract(c.facets_json, '$."core.work"') AS work,
                           json_extract(c.facets_json, '$."core.doc_type"') AS doc_type,
                           c.doc_id,
                           json_extract(c.facets_json, '$."core.title_cn"') AS title_cn,
                           c.section_id,
                           json_extract(c.facets_json, '$."core.section_title_cn"') AS sec_title_cn,
                           c.chunk_id,
                           c.canon_tier,
                           ce.role,
                           SUM(ce.mention_count) AS mentions
                    FROM chunk_entities ce
                    JOIN chunks c ON ce.chunk_id = c.chunk_id
                    WHERE ce.entity_id IN ({placeholders}) AND c.index_in_rag = 1
                    GROUP BY c.doc_id, c.section_id, ce.role
                    ORDER BY c.canon_tier ASC, mentions DESC
                    LIMIT ?
                    """,
                    (*eids, limit),
                ).fetchall()
            return {
                "axis": "entity",
                "resolved_entity_ids": eids,
                "items": [
                    {
                        "work": r[0],
                        "doc_type": r[1],
                        "doc_id": r[2],
                        "title_cn": r[3],
                        "section_id": r[4],
                        "section_title_cn": r[5],
                        "sample_chunk_id": r[6],
                        "canon_tier": r[7],
                        "role": r[8],
                        "mentions": r[9],
                        "summary_cn": f"[{r[0]}] {r[3]} / {r[5]}（role={r[8]}，提及 {r[9]} 次）",
                    }
                    for r in rows
                ],
            }

        # axis == "time"
        where = ["1=1"]
        params: list[Any] = []
        if start_year is not None:
            where.append("(end_year >= ? OR start_year >= ?)")
            params.extend([start_year, start_year])
        if end_year is not None:
            where.append("start_year <= ?")
            params.append(end_year)
        if ref_source:
            where.append("ref_source = ?")
            params.append(ref_source)

        with _open_ro(self.ledger_db_path) as lconn:
            trows = lconn.execute(
                f"""
                SELECT ref_id, ref_source, event_type, title, start_time, end_time,
                       start_year, end_year, precision_status, description, linked_doc_ids_json
                FROM timeline_refs
                WHERE {" AND ".join(where)}
                ORDER BY COALESCE(start_year, 9999), ref_source, ref_id
                LIMIT ?
                """,
                (*params, limit),
            ).fetchall()
        return {
            "axis": "time",
            "items": [
                {
                    "ref_id": r[0],
                    "ref_source": r[1],
                    "event_type": r[2],
                    "title": r[3],
                    "start_time": r[4],
                    "end_time": r[5],
                    "start_year": r[6],
                    "end_year": r[7],
                    "precision_status": r[8],
                    "description": r[9],
                    "summary_cn": (str(r[9] or "").strip()[:140])
                    or f"[{r[1]}] {r[6] or ''}{'–' + str(r[7]) if r[7] else ''} {r[3]}",
                    "linked_doc_ids": json.loads(r[10] or "[]"),
                }
                for r in trows
            ],
        }

    def _build_fts_plan(
        self, query: str, *, query_intent: str = "auto"
    ) -> tuple[str | None, str, str, list[str], list[str]]:
        """生成 (AND锚点, 封顶OR回退, 隔离探测, 扩展词日志, matched_eids)。"""
        canon_query, _ = self.equivalences.canonicalize_query(query)
        raw_parts = [
            p.strip()
            for p in re.split(
                r"[\s/|,，、。；;:：?？!！()（）\"'“”‘’《》【】]+",
                canon_query,
            )
            if p.strip()
        ]
        expansions: list[str] = []
        matched_eids: list[str] = []
        concept_groups: list[list[str]] = []
        raw_or_clauses: list[str] = []
        exp_or_clauses: list[str] = []

        # 1) 识别跨作别名与等价实体组（确定性排序，剔除小语种和停用噪声词）
        resolved = self.resolve_entities(raw_parts) if raw_parts else []
        seen_group_clauses: set[frozenset[str]] = set()
        seen_eid_groups: set[frozenset[str]] = set()

        def _append_entity_group(
            q_part_in: str, ents_in: list[dict[str, Any]], *, add_raw_part: bool = True
        ) -> None:
            grp_terms: list[str] = []
            if add_raw_part:
                clean_q = _sanitize_fts_token(q_part_in)
                if clean_q and clean_q not in _FTS_LOW_IDF_STOPWORDS:
                    clause_q = self._fts_clause(clean_q)
                    if clause_q:
                        grp_terms.append(clause_q)
                        if clean_q.lower() not in _ULTRA_HIGH_FREQ_OR_SKIP:
                            raw_or_clauses.append(clause_q)
            grp_eids: set[str] = set()
            for ent in ents_in:
                for eq_id in ent.get("equivalent_entity_ids") or [ent["entity_id"]]:
                    grp_eids.add(str(eq_id))
                    if eq_id not in matched_eids:
                        matched_eids.append(eq_id)
                cname = str(ent["canonical_name_cn"] or "").strip()
                if cname and cname not in expansions:
                    expansions.append(cname)
                clean_cn = _sanitize_fts_token(cname)
                if clean_cn:
                    clause_cn = self._fts_clause(clean_cn)
                    if clause_cn:
                        grp_terms.append(clause_cn)
                        if clean_cn.lower() not in _ULTRA_HIGH_FREQ_OR_SKIP:
                            exp_or_clauses.append(clause_cn)
                # 确定性选取最多 4 个高信噪比别名（排除小语种和纯流水号）
                cand_aliases: list[str] = []
                for al in sorted(str(a).strip() for a in ent["aliases"]):
                    if not al or _NON_HIGH_VALUE_FTS_RE.search(al):
                        continue
                    cal = _sanitize_fts_token(al)
                    if not cal or len(cal) < 2:
                        continue
                    if al.isdigit() and al not in _VALID_SHORT_NUMERIC_CODES:
                        continue
                    if len(al) > 22:
                        continue
                    cand_aliases.append(al)
                for sal in cand_aliases[:4]:
                    if sal not in expansions:
                        expansions.append(sal)
                    csal = _sanitize_fts_token(sal)
                    if csal:
                        clause_al = self._fts_clause(csal)
                        if clause_al:
                            grp_terms.append(clause_al)
                            if csal.lower() not in _ULTRA_HIGH_FREQ_OR_SKIP:
                                exp_or_clauses.append(clause_al)
            dedup_g = list(dict.fromkeys(grp_terms))
            if not dedup_g:
                return
            eid_sig = frozenset(grp_eids)
            clause_sig = frozenset(dedup_g[:5])
            if eid_sig and eid_sig in seen_eid_groups:
                return
            if clause_sig in seen_group_clauses:
                return
            if eid_sig:
                seen_eid_groups.add(eid_sig)
            seen_group_clauses.add(clause_sig)
            concept_groups.append(dedup_g[:5])

        for item in resolved:
            q_part = item["query"]
            ents = item["entities"]
            if not ents and q_part in _FTS_LOW_IDF_STOPWORDS:
                continue
            if not ents and len(q_part) >= 4 and _CJK_CHAR_RE.search(q_part):
                # 无空格中文自然语言问句（如“魏丝属于什么势力”）：先切词做二次实体解析
                self._ensure_jieba()
                sub_cands = [
                    t.strip()
                    for t in jieba.cut(q_part)
                    if len(t.strip()) >= 2 and t.strip() not in _FTS_LOW_IDF_STOPWORDS
                ]
                sub_resolved = self.resolve_entities(sub_cands) if sub_cands else []
                sub_matched = [sr for sr in sub_resolved if sr["entities"]]
                if sub_matched:
                    for sr in sub_matched:
                        _append_entity_group(sr["query"], sr["entities"], add_raw_part=True)
                    continue
            _append_entity_group(q_part, ents, add_raw_part=True)

        # 2) 对全部查询切分高信噪比中文实词（取消 len(or_clauses)<6 截断，保句中与句尾核心词）
        self._ensure_jieba()
        for tok in jieba.cut_for_search(canon_query):
            cleaned = _sanitize_fts_token(tok)
            if not cleaned:
                continue
            cand_toks = [cleaned]
            if (
                len(cleaned) >= 3
                and cleaned[0] in _LEADING_VERB_CHARS
                and re.fullmatch(r"[\u4e00-\u9fff]+", cleaned)
            ):
                tail = cleaned[1:]
                if tail not in _FTS_LOW_IDF_STOPWORDS:
                    cand_toks.append(tail)
            for c_tok in cand_toks:
                if (
                    c_tok
                    and len(c_tok) >= 2
                    and c_tok not in _FTS_LOW_IDF_STOPWORDS
                    and c_tok.lower() not in _ULTRA_HIGH_FREQ_OR_SKIP
                    and not _NON_HIGH_VALUE_FTS_RE.search(c_tok)
                    and not (
                        c_tok.isdigit()
                        and len(c_tok) <= 2
                        and c_tok not in _VALID_SHORT_NUMERIC_CODES
                    )
                ):
                    raw_or_clauses.append(f'"{c_tok}"')

        # 3) 术语对照表双向/跨语扩展
        gl_terms = self.glossary.expand_query_terms(
            canon_query,
            cross_lingual=(query_intent == "cross_lingual"),
            max_terms=8,
        )
        for gt in gl_terms:
            if gt not in expansions:
                expansions.append(gt)
            cgt = _sanitize_fts_token(gt)
            if (
                cgt
                and len(cgt) >= 2
                and not _NON_HIGH_VALUE_FTS_RE.search(gt)
                and cgt.lower() not in _ULTRA_HIGH_FREQ_OR_SKIP
            ):
                clause_gt = self._fts_clause(cgt)
                if clause_gt:
                    exp_or_clauses.append(clause_gt)

        dedup_or = list(dict.fromkeys([*raw_or_clauses, *exp_or_clauses]))[:28]
        if not dedup_or:
            fallback = _sanitize_fts_token(canon_query)
            dedup_or = [f'"{fallback}"'] if fallback else ['"格里芬"']

        or_expr = " OR ".join(dedup_or)
        quar_expr = " OR ".join(dedup_or[:8])

        and_expr: str | None = None
        if len(concept_groups) >= 2:
            top_groups = concept_groups[: min(3, len(concept_groups))]
            and_expr = " AND ".join(
                ("(" + " OR ".join(g) + ")") if len(g) > 1 else g[0] for g in top_groups[:2]
            )

        return (
            and_expr,
            or_expr,
            quar_expr,
            expansions[:16],
            list(dict.fromkeys(matched_eids)),
        )

    def extract_query_entity_groups(self, query: str) -> list[set[str]]:
        """从查询中抽取显式点名的专有实体等价组（含跨作别名与 entity_id），供精排防偏移护栏使用。"""
        canon_query, _ = self.equivalences.canonicalize_query(query)
        raw_parts = [
            p.strip()
            for p in re.split(
                r"[\s/|,，、。；;:：?？!！()（）\"'“”‘’《》【】]+",
                canon_query,
            )
            if p.strip()
        ]
        if not raw_parts:
            return []

        anchor_cats = {
            "person",
            "doll",
            "faction",
            "org",
            "organisation",
            "place",
            "event",
            "weapon",
        }
        candidates_to_resolve: list[str] = []
        self._ensure_jieba()
        for part in raw_parts:
            if part not in _FTS_LOW_IDF_STOPWORDS:
                candidates_to_resolve.append(part)
            if len(part) >= 4 and _CJK_CHAR_RE.search(part):
                for tok in jieba.cut(part):
                    t = tok.strip()
                    if len(t) >= 2 and t not in _FTS_LOW_IDF_STOPWORDS:
                        candidates_to_resolve.append(t)
        dedup_cands = list(dict.fromkeys(candidates_to_resolve))
        if not dedup_cands:
            return []

        resolved = self.resolve_entities(dedup_cands)
        groups: list[set[str]] = []
        seen_eids: set[frozenset[str]] = set()
        for item in resolved:
            q_part = str(item["query"] or "").strip()
            ents = [
                e
                for e in item["entities"]
                if str(e.get("category") or "").lower() in anchor_cats
            ]
            if not ents:
                continue
            eid_set: set[str] = set()
            tokens: set[str] = set()
            if len(q_part) >= 2:
                tokens.add(q_part.lower())
            for ent in ents:
                for eq_id in ent.get("equivalent_entity_ids") or [ent["entity_id"]]:
                    s_eid = str(eq_id).strip().lower()
                    if s_eid:
                        eid_set.add(s_eid)
                        tokens.add(s_eid)
                cname = str(ent.get("canonical_name_cn") or "").strip()
                if len(cname) >= 2:
                    tokens.add(cname.lower())
                for al in ent.get("aliases") or []:
                    s_al = str(al).strip()
                    if (
                        len(s_al) >= 2
                        and len(s_al) <= 24
                        and not _NON_HIGH_VALUE_FTS_RE.search(s_al)
                        and not (s_al.isdigit() and s_al not in _VALID_SHORT_NUMERIC_CODES)
                    ):
                        tokens.add(s_al.lower())
            sig = frozenset(eid_set)
            if sig and sig not in seen_eids and tokens:
                seen_eids.add(sig)
                groups.append(tokens)
        return groups

    def _expand_query(
        self, query: str, *, query_intent: str = "auto"
    ) -> tuple[str, list[str], list[str]]:
        """生成安全的 FTS5 查询串、扩展词日志（含术语表与等价实体）及 entity_id 列表。"""
        _and_expr, or_expr, _quar_expr, expansions, matched_eids = self._build_fts_plan(
            query, query_intent=query_intent
        )
        return (or_expr, expansions, matched_eids)

    def collect_retcon_alerts(
        self,
        query: str,
        expansions: list[str],
        hit_record_ids: set[str],
    ) -> list[RetconAlert]:
        """按查询词、等价实体与命中 record_id 收集相关官方吃书预警。"""
        scored_retcons: list[tuple[int, str, RetconAlert]] = []
        q_low = query.lower()
        q_terms = {t.lower() for t in re.split(r"\s+", query) if len(t) >= 2} | {
            e.lower() for e in expansions if len(e) >= 2
        }
        for rid, topic, old_r, new_r, old_t, new_t, summary, kws in self._get_retcon_rows():
            kw_hits = sum(1 for k in kws if k in q_low or k in q_terms)
            rec_hits = 2 if (old_r in hit_record_ids or new_r in hit_record_ids) else 0
            total_score = kw_hits + rec_hits
            if total_score > 0:
                scored_retcons.append(
                    (
                        total_score,
                        rid,
                        RetconAlert(
                            retcon_id=rid,
                            topic=topic,
                            old_record_id=old_r,
                            new_record_id=new_r,
                            old_canon_tier=old_t,
                            new_canon_tier=new_t,
                            summary=summary,
                        ),
                    )
                )
        scored_retcons.sort(key=lambda item: (-item[0], item[1]))
        return [item[2] for item in scored_retcons]

    def search_lexical(
        self,
        query: str,
        *,
        works: list[str] | None = None,
        entity_ids: list[str] | None = None,
        canon_max_tier: int = 50,
        query_intent: str = "auto",
        limit: int = 8,
        max_tokens: int = 4000,
    ) -> SearchEnvelope:
        """执行支柱一 BM25 检索，返回正文载荷与 HATEOAS Bonus 路标分离信封。"""
        and_expr, or_expr, quar_expr, expansions, _auto_eids = self._build_fts_plan(
            query, query_intent=query_intent
        )
        filter_parts = ["c.index_in_rag = 1"]
        filter_params: list[Any] = []

        if works:
            w_ph = ",".join("?" for _ in works)
            filter_parts.append(f"json_extract(c.facets_json, '$.\"core.work\"') IN ({w_ph})")
            filter_params.extend(works)

        effective_eids = self.equivalences.expand_entity_ids(list(entity_ids or []))
        if effective_eids:
            e_ph = ",".join("?" for _ in effective_eids)
            filter_parts.append(
                f"EXISTS (SELECT 1 FROM chunk_entities ce "
                f"WHERE ce.chunk_id = c.chunk_id AND ce.entity_id IN ({e_ph}))"
            )
            filter_params.extend(effective_eids)

        extra_where = " AND ".join(filter_parts)
        fetch_lim = max(limit * 3, 20)

        with self._ro_conn(self.index_p1_db_path, "index") as iconn:
            tag_registry = self.get_tag_registry(iconn)

            # 1) 两阶段快速主检索：优先用 AND 锚点锁定高精确交叉命中，再用封顶 OR 补足配额
            main_rows: list[tuple[Any, ...]] = []
            seen_cids: set[str] = set()
            if and_expr:
                and_rows = iconn.execute(
                    f"""
                    SELECT c.chunk_id, c.doc_id, c.section_id, c.start_record_id, c.end_record_id,
                           c.canon_tier, c.status, c.raw_hash, c.raw_text, c.facets_json,
                           bm25(chunks_fts, 2.0, 3.0, 1.0) - 8.0 AS rank_score
                    FROM chunks_fts
                    JOIN chunks c ON chunks_fts.chunk_id = c.chunk_id
                    WHERE chunks_fts MATCH ?
                      AND c.canon_tier <= ?
                      AND c.status = 'active'
                      AND {extra_where}
                    ORDER BY rank_score ASC, c.canon_tier ASC
                    LIMIT ?
                    """,
                    (and_expr, canon_max_tier, *filter_params, fetch_lim),
                ).fetchall()
                for row in and_rows:
                    cid = str(row[0])
                    if cid not in seen_cids:
                        seen_cids.add(cid)
                        main_rows.append(row)

            if len(main_rows) < fetch_lim:
                or_rows = iconn.execute(
                    f"""
                    SELECT c.chunk_id, c.doc_id, c.section_id, c.start_record_id, c.end_record_id,
                           c.canon_tier, c.status, c.raw_hash, c.raw_text, c.facets_json,
                           bm25(chunks_fts, 2.0, 3.0, 1.0) AS rank_score
                    FROM chunks_fts
                    JOIN chunks c ON chunks_fts.chunk_id = c.chunk_id
                    WHERE chunks_fts MATCH ?
                      AND c.canon_tier <= ?
                      AND c.status = 'active'
                      AND {extra_where}
                    ORDER BY rank_score ASC, c.canon_tier ASC
                    LIMIT ?
                    """,
                    (or_expr, canon_max_tier, *filter_params, fetch_lim),
                ).fetchall()
                for row in or_rows:
                    cid = str(row[0])
                    if cid not in seen_cids:
                        seen_cids.add(cid)
                        main_rows.append(row)
                        if len(main_rows) >= fetch_lim:
                            break

            # 2) 快速有界隔离态探测：紧致锚点+bm25排序取最相关样本，取消冗余 COUNT(*) 全扫
            quar_sample_rows: list[tuple[Any, ...]] = []
            quar_total = 0
            if canon_max_tier < 40:
                q_rows = iconn.execute(
                    f"""
                    SELECT c.chunk_id, c.doc_id,
                           COALESCE(json_extract(c.facets_json, '$."core.title_cn"'), c.doc_id),
                           c.canon_tier, c.status
                    FROM chunks_fts
                    JOIN chunks c ON chunks_fts.chunk_id = c.chunk_id
                    WHERE chunks_fts MATCH ?
                      AND (c.canon_tier > ? OR c.status != 'active')
                      AND {extra_where}
                    ORDER BY bm25(chunks_fts, 2.0, 3.0, 1.0) ASC
                    LIMIT 25
                    """,
                    (and_expr or quar_expr, canon_max_tier, *filter_params),
                ).fetchall()
                if not q_rows and and_expr:
                    q_rows = iconn.execute(
                        f"""
                        SELECT c.chunk_id, c.doc_id,
                               COALESCE(json_extract(c.facets_json, '$."core.title_cn"'), c.doc_id),
                               c.canon_tier, c.status
                        FROM chunks_fts
                        JOIN chunks c ON chunks_fts.chunk_id = c.chunk_id
                        WHERE chunks_fts MATCH ?
                          AND (c.canon_tier > ? OR c.status != 'active')
                          AND {extra_where}
                        ORDER BY bm25(chunks_fts, 2.0, 3.0, 1.0) ASC
                        LIMIT 25
                        """,
                        (quar_expr, canon_max_tier, *filter_params),
                    ).fetchall()
                quar_total = len(q_rows)
                quar_sample_rows = q_rows[:3]

            # 3) 批量元信息反查（彻底消灭循环内 N+1 SQL）
            selected_rows = main_rows[:limit]
            sel_cids = [str(r[0]) for r in selected_rows]
            eids_by_cid: dict[str, list[str]] = defaultdict(list)
            cg_by_sec: dict[tuple[str, str], list[str]] = {}
            order_by_cid: dict[str, int] = {}
            adj_by_sec_ord: dict[tuple[str, str, int], str] = {}

            if sel_cids:
                cph = ",".join("?" for _ in sel_cids)
                for cid_e, eid_e in iconn.execute(
                    f"SELECT DISTINCT chunk_id, entity_id FROM chunk_entities "
                    f"WHERE chunk_id IN ({cph})",
                    sel_cids,
                ).fetchall():
                    eids_by_cid[str(cid_e)].append(str(eid_e))

                sec_pairs = list({(str(r[1]), str(r[2])) for r in selected_rows})
                doc_ids = list({sp[0] for sp in sec_pairs})
                sec_ids = list({sp[1] for sp in sec_pairs})
                dph = ",".join("?" for _ in doc_ids)
                sph = ",".join("?" for _ in sec_ids)
                for did_b, sid_b, cg_raw in iconn.execute(
                    f"SELECT doc_id, section_id, cg_refs_json FROM book_tree_nodes "
                    f"WHERE doc_id IN ({dph}) AND section_id IN ({sph}) "
                    "AND node_level = 'section'",
                    [*doc_ids, *sec_ids],
                ).fetchall():
                    if (str(did_b), str(sid_b)) in sec_pairs and cg_raw:
                        with contextlib.suppress(json.JSONDecodeError):
                            cg_by_sec[(str(did_b), str(sid_b))] = json.loads(cg_raw)

                for cid_o, ord_v in iconn.execute(
                    f"SELECT chunk_id, chunk_order FROM chunks WHERE chunk_id IN ({cph})",
                    sel_cids,
                ).fetchall():
                    order_by_cid[str(cid_o)] = int(ord_v)

                for cid_s, did_s, sid_s, ord_s in iconn.execute(
                    f"SELECT chunk_id, doc_id, section_id, chunk_order FROM chunks "
                    f"WHERE doc_id IN ({dph}) AND section_id IN ({sph})",
                    [*doc_ids, *sec_ids],
                ).fetchall():
                    adj_by_sec_ord[(str(did_s), str(sid_s), int(ord_s))] = str(cid_s)

            # 4) 组装载荷并严格受 max_tokens 硬截断
            payload_hits: list[PayloadHit] = []
            used_tokens = 0
            adj_pointers: list[AdjacentPointer] = []
            hit_record_ids: set[str] = set()

            for row in selected_rows:
                (
                    chunk_id,
                    doc_id,
                    section_id,
                    start_rid,
                    end_rid,
                    tier,
                    status,
                    raw_hash,
                    raw_text,
                    facets_raw,
                    rank_score,
                ) = row
                try:
                    facets = json.loads(facets_raw or "{}")
                    if not isinstance(facets, dict):
                        facets = {}
                except json.JSONDecodeError:
                    facets = {}

                work = str(facets.get("core.work") or "")
                doc_type = str(facets.get("core.doc_type") or "")
                title_cn = str(facets.get("core.title_cn") or doc_id)
                sec_title = str(facets.get("core.section_title_cn") or section_id)

                meta_tokens = estimate_tokens(f"{chunk_id} {title_cn} {sec_title}") + 12
                remaining = max_tokens - used_tokens - meta_tokens
                if remaining <= 40 and payload_hits:
                    break

                bounded_text, was_trunc = truncate_to_token_budget(raw_text, max(40, remaining))
                hit_tokens = meta_tokens + estimate_tokens(bounded_text)
                if payload_hits and used_tokens + hit_tokens > max_tokens:
                    break

                if chunk_id in order_by_cid:
                    co = order_by_cid[chunk_id]
                    adj_pointers.append(
                        AdjacentPointer(
                            source_chunk_id=chunk_id,
                            prev_chunk_id=adj_by_sec_ord.get((doc_id, section_id, co - 1)),
                            next_chunk_id=adj_by_sec_ord.get((doc_id, section_id, co + 1)),
                            doc_id=doc_id,
                            section_id=section_id,
                        )
                    )

                payload_hits.append(
                    PayloadHit(
                        chunk_id=chunk_id,
                        doc_id=doc_id,
                        section_id=section_id,
                        start_record_id=start_rid,
                        end_record_id=end_rid,
                        work=work,
                        doc_type=doc_type,
                        canon_tier=tier,
                        status=status,
                        title_cn=title_cn,
                        section_title_cn=sec_title,
                        text=bounded_text,
                        score=round(-float(rank_score), 4),
                        entity_ids=eids_by_cid.get(chunk_id, []),
                        cg_refs=cg_by_sec.get((doc_id, section_id), [])[:10],
                        truncated=was_trunc,
                        raw_hash=str(raw_hash or ""),
                        facets=facets,
                        reflected_tags=self.reflect_tags(facets, tag_registry),
                    )
                )
                used_tokens += hit_tokens
                hit_record_ids.add(start_rid)
                hit_record_ids.add(end_rid)

            # 5) 内存缓存检查 retcon_links 吃书关联预警（按匹配关键词数量降序，优先精准吃书事件）
            retcon_alerts = self.collect_retcon_alerts(query, expansions, hit_record_ids)

        q_signal = QuarantineSignal(
            total_hits=quar_total,
            samples=[
                QuarantineSample(
                    chunk_id=r[0],
                    doc_id=r[1],
                    title_cn=r[2],
                    canon_tier=r[3],
                    status=r[4],
                )
                for r in quar_sample_rows
            ],
            notice=(
                f"隔离区（泄露/废弃设定）另命中 {quar_total} 个切片，已物理屏蔽于主载荷之外。"
                if quar_total > 0
                else ""
            ),
        )

        return SearchEnvelope(
            query=query,
            canon_max_tier=canon_max_tier,
            used_tokens=used_tokens,
            max_tokens=max_tokens,
            total_candidates=len(main_rows),
            payload=payload_hits,
            bonus_signals=BonusSignals(
                query_expansions=expansions,
                retcon_alerts=retcon_alerts,
                quarantine_hits=q_signal,
                adjacent_pointers=adj_pointers,
            ),
        )

    def fetch_context(
        self,
        record_id: str,
        *,
        end_record_id: str | None = None,
        before_lines: int = 10,
        after_lines: int = 10,
        include_translations: bool = True,
        max_tokens: int = 3000,
    ) -> dict[str, Any]:
        """按 record_id 与可选 end_record_id 回溯 ledger.db，拉取完整跨度前后文、四语对照及 CG。"""
        with _open_ro(self.ledger_db_path) as conn:
            target = conn.execute(
                """
                SELECT u.record_id, u.doc_id, u.section_id, u.unit_order,
                       d.work, d.doc_type, d.title_cn, d.canon_tier,
                       s.title_cn, s.meta_json
                FROM raw_units u
                JOIN documents d ON u.doc_id = d.doc_id
                JOIN sections s ON u.section_id = s.section_id
                WHERE u.record_id = ?
                """,
                (record_id,),
            ).fetchone()
            if not target:
                raise KeyError(f"未在 ledger.db 找到指定 record_id: {record_id}")

            (
                _,
                doc_id,
                sec_id,
                target_order,
                work,
                doc_type,
                doc_title,
                tier,
                sec_title,
                s_meta_raw,
            ) = target
            try:
                sec_meta = json.loads(s_meta_raw or "{}")
            except json.JSONDecodeError:
                sec_meta = {}

            start_ord = int(target_order)
            end_ord = int(target_order)
            matched_end_rid: str | None = None
            if end_record_id and end_record_id != record_id:
                end_row = conn.execute(
                    """
                    SELECT doc_id, section_id, unit_order
                    FROM raw_units
                    WHERE record_id = ?
                    """,
                    (end_record_id,),
                ).fetchone()
                if end_row and str(end_row[0]) == str(doc_id) and str(end_row[1]) == str(sec_id):
                    end_u = int(end_row[2])
                    start_ord = min(start_ord, end_u)
                    end_ord = max(end_ord, end_u)
                    matched_end_rid = end_record_id

            rows = conn.execute(
                """
                SELECT record_id, unit_order, unit_type, speaker_raw, entity_id,
                       choice_target_order, lang_primary, text_primary, translations_json,
                       story_year_hint, status
                FROM raw_units
                WHERE section_id = ? AND unit_order BETWEEN ? AND ?
                ORDER BY unit_order ASC
                """,
                (sec_id, max(1, start_ord - before_lines), end_ord + after_lines),
            ).fetchall()

            media_asset_detail: dict[str, Any] | None = None
            target_tr_raw = next(
                (str(r[8] or "{}") for r in rows if str(r[0]) == record_id),
                "{}",
            )
            try:
                target_tr = json.loads(target_tr_raw)
            except json.JSONDecodeError:
                target_tr = {}
            target_asset_id = str(target_tr.get("asset_id") or "").strip()
            if (doc_type == "media_caption" or target_asset_id) and target_asset_id:
                m_row = conn.execute(
                    """
                    SELECT asset_id, work, relative_path, canon_tier,
                           paired_caption, vlm_caption_json, vlm_summary_cn
                    FROM media_assets
                    WHERE asset_id = ?
                    """,
                    (target_asset_id,),
                ).fetchone()
                if m_row:
                    try:
                        vlm_obj = json.loads(str(m_row[5] or "{}"))
                        if not isinstance(vlm_obj, dict):
                            vlm_obj = {}
                    except json.JSONDecodeError:
                        vlm_obj = {}
                    factions = vlm_obj.get("factions") or []
                    locations = vlm_obj.get("locations") or []
                    maneuvers = (
                        vlm_obj.get("maneuvers") or vlm_obj.get("military_units_and_arrows") or []
                    )
                    zones_and_nodes = vlm_obj.get("zones_and_nodes") or {
                        "locations": locations,
                        "factions": factions,
                    }
                    hierarchy_or_flow = (
                        vlm_obj.get("hierarchy_or_flow")
                        or vlm_obj.get("paired_caption_reconcile")
                        or ""
                    )
                    m_rel = str(m_row[2])
                    m_abs = Path(self.ledger_db_path).parent / m_rel
                    m_avail = m_abs.is_file()
                    media_asset_detail = {
                        "asset_id": str(m_row[0]),
                        "work": str(m_row[1]),
                        "relative_path": m_rel,
                        "file_available": m_avail,
                        "resolved_path": str(m_abs.resolve()) if m_avail else None,
                        "canon_tier": int(m_row[3]),
                        "paired_caption": m_row[4],
                        "vlm_summary_cn": str(
                            m_row[6] or vlm_obj.get("rag_search_summary_cn") or ""
                        ),
                        "image_type": str(vlm_obj.get("image_type") or ""),
                        "title_cn": str(vlm_obj.get("title_cn") or ""),
                        "era_or_date": vlm_obj.get("era_or_date"),
                        "maneuvers": maneuvers,
                        "zones_and_nodes": zones_and_nodes,
                        "hierarchy_or_flow": hierarchy_or_flow,
                        "ocr_visible_text": vlm_obj.get("ocr_visible_text") or [],
                        "confidence": str(vlm_obj.get("confidence") or ""),
                        "raw_vlm_caption": vlm_obj,
                    }

            parsed_rows: list[tuple[int, dict[str, Any], int]] = []
            for r in rows:
                uo = int(r[1])
                tr_obj = json.loads(r[8] or "{}") if include_translations else {}
                line_txt = str(r[7] or "")
                tr_txt = " ".join(str(v) for v in tr_obj.values()) if tr_obj else ""
                cost = estimate_tokens(line_txt + " " + tr_txt) + 10
                is_tgt = (
                    (start_ord <= uo <= end_ord)
                    if matched_end_rid is not None
                    else (r[0] == record_id)
                )
                parsed_rows.append(
                    (
                        uo,
                        {
                            "record_id": r[0],
                            "unit_order": uo,
                            "is_target": is_tgt,
                            "unit_type": r[2],
                            "speaker_raw": r[3],
                            "entity_id": r[4],
                            "choice_target_order": r[5],
                            "lang_primary": r[6],
                            "text_primary": line_txt,
                            "translations": tr_obj,
                            "story_year_hint": r[9],
                            "status": r[10],
                        },
                        cost,
                    )
                )

            targets = [item for item in parsed_rows if item[1]["is_target"]]
            targets.sort(key=lambda item: (abs(item[0] - int(target_order)), item[0]))
            after_items = [item for item in parsed_rows if item[0] > end_ord]
            before_items = list(
                reversed([item for item in parsed_rows if item[0] < start_ord])
            )

            kept_items: list[tuple[int, dict[str, Any], int]] = []
            used_tokens = 0
            hit_budget = False
            for item in targets:
                if not kept_items or used_tokens + item[2] <= max_tokens:
                    kept_items.append(item)
                    used_tokens += item[2]
                else:
                    hit_budget = True
                    break

            if not hit_budget:
                after_done = False
                before_done = False
                max_side = max(len(after_items), len(before_items))
                for idx in range(max_side):
                    if idx < len(after_items) and not after_done:
                        item = after_items[idx]
                        if used_tokens + item[2] <= max_tokens:
                            kept_items.append(item)
                            used_tokens += item[2]
                        else:
                            after_done = True
                    if idx < len(before_items) and not before_done:
                        item = before_items[idx]
                        if used_tokens + item[2] <= max_tokens:
                            kept_items.append(item)
                            used_tokens += item[2]
                        else:
                            before_done = True
                    if after_done and before_done:
                        break

            kept_items.sort(key=lambda item: item[0])
            lines = [item[1] for item in kept_items]
            truncated = len(lines) < len(parsed_rows)

            line_rids = [str(ln["record_id"]) for ln in lines]
            media_refs = self._collect_media_refs(
                conn,
                str(doc_id),
                section_id=str(sec_id),
                record_ids=line_rids,
            )

        doc_story_cgs = self.collect_doc_media_refs(
            [str(doc_id)],
            roles=("story_cg",),
            limit_per_doc=16,
        ).get(str(doc_id), [])
        raw_cg_refs = [
            str(x)
            for x in (sec_meta.get("cg_refs", []) or [])
            if str(x).strip()
            and not str(x).strip().endswith("/白.webp")
            and str(x).strip() != "白.webp"
        ]
        story_cg_paths = [
            str(m.get("relative_path") or m.get("asset_id"))
            for m in media_refs
            if str(m.get("asset_role") or "") == "story_cg"
        ]
        merged_cg_refs = list(dict.fromkeys([*story_cg_paths, *raw_cg_refs]))

        res: dict[str, Any] = {
            "target_record_id": record_id,
            "target_unit_order": target_order,
            "end_record_id": matched_end_rid,
            "end_unit_order": end_ord if matched_end_rid is not None else target_order,
            "doc_id": doc_id,
            "section_id": sec_id,
            "work": work,
            "doc_type": doc_type,
            "doc_title_cn": doc_title,
            "section_title_cn": sec_title,
            "canon_tier": tier,
            "cg_refs": merged_cg_refs,
            "used_tokens": used_tokens,
            "max_tokens": max_tokens,
            "truncated": truncated,
            "lines": lines,
        }
        if media_asset_detail is not None:
            res["media_asset_detail"] = media_asset_detail
        if media_refs:
            res["media_refs"] = media_refs
        if doc_story_cgs:
            res["doc_story_cgs"] = doc_story_cgs
        return res

    def _collect_entity_media_refs(
        self,
        conn: sqlite3.Connection,
        entity_ids: list[str],
        *,
        limit: int = 6,
    ) -> list[dict[str, Any]]:
        """检索实体代表性媒体（立绘/档案图/头像，过滤换装防刷屏）并附带本机可用性检测。"""
        if not entity_ids:
            return []
        has_tbl = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entity_media_links'"
            ).fetchone()
            is not None
        )
        if not has_tbl:
            return []
        placeholders = ",".join("?" for _ in entity_ids)
        rows = conn.execute(
            f"""
            SELECT m.asset_id, m.work, m.relative_path, m.source_archive, m.file_ext,
                   m.size_bytes, m.sha256, m.paired_caption, m.meta_json, e.asset_role,
                   e.priority
            FROM entity_media_links e
            JOIN media_assets m ON m.asset_id = e.asset_id
            WHERE e.entity_id IN ({placeholders})
              AND e.asset_role != 'skin'
            GROUP BY m.asset_id
            ORDER BY MAX(e.priority) DESC, m.work ASC, m.asset_id ASC
            LIMIT ?
            """,
            [*entity_ids, limit],
        ).fetchall()
        base_dir = Path(self.ledger_db_path).parent
        refs: list[dict[str, Any]] = []
        for r in rows:
            try:
                meta = json.loads(str(r[8] or "{}"))
                if not isinstance(meta, dict):
                    meta = {}
            except json.JSONDecodeError:
                meta = {}
            rel = str(r[2])
            fpath = base_dir / rel
            avail = fpath.is_file()
            refs.append(
                {
                    "asset_id": str(r[0]),
                    "work": str(r[1]),
                    "asset_role": str(r[9] or meta.get("asset_role") or ""),
                    "relative_path": rel,
                    "source_archive": str(r[3]),
                    "file_ext": str(r[4]),
                    "size_bytes": int(r[5]),
                    "sha256": str(r[6]),
                    "file_available": avail,
                    "resolved_path": str(fpath.resolve()) if avail else None,
                    "width": meta.get("width"),
                    "height": meta.get("height"),
                    "caption_cn": str(r[7] or ""),
                }
            )
        return refs

    def _collect_media_refs(
        self,
        conn: sqlite3.Connection,
        doc_id: str,
        *,
        section_id: str | None = None,
        record_ids: list[str] | None = None,
        limit: int = 24,
    ) -> list[dict[str, Any]]:
        """收集与上下文匹配的媒体附件（行级 -> 节级 -> 文档级兜底），并严格校验本地文件可用性。"""
        cols = (
            "m.asset_id, m.work, m.relative_path, m.file_ext, m.size_bytes, m.sha256, "
            "m.canon_tier, m.paired_caption, m.vlm_summary_cn, m.meta_json, m.source_archive"
        )
        scope_by_id: dict[str, str] = {}
        scope_rank = {"line": 0, "section": 1, "doc": 2}
        role_rank = {
            "story_cg": 0,
            "chapter_cover": 1,
            "cutscene_poster": 2,
            "dossier_art": 3,
            "portrait": 4,
            "aux_unit": 5,
            "avatar": 6,
            "scene_bg": 7,
            "skin": 8,
        }

        def _mark(aid_val: Any, scope: str) -> None:
            if not aid_val:
                return
            aid = str(aid_val)
            prev = scope_by_id.get(aid)
            if prev is None or scope_rank[scope] < scope_rank[prev]:
                scope_by_id[aid] = scope

        try:
            rids_list = [r for r in (record_ids or []) if r]
            if rids_list:
                ph = ",".join("?" for _ in rids_list)
                for row in conn.execute(
                    f"""
                    SELECT DISTINCT m2.asset_id
                    FROM media_assets m2, json_each(m2.meta_json, '$.record_ids') j
                    WHERE j.value IN ({ph})
                    UNION
                    SELECT DISTINCT json_extract(u.translations_json, '$.asset_id')
                    FROM raw_units u
                    WHERE u.record_id IN ({ph}) AND u.translations_json LIKE '%asset_id%'
                    """,
                    [*rids_list, *rids_list],
                ).fetchall():
                    _mark(row[0], "line")
            if section_id:
                for row in conn.execute(
                    """
                    SELECT DISTINCT m2.asset_id
                    FROM media_assets m2, json_each(m2.meta_json, '$.section_ids') j
                    WHERE j.value = ?
                    """,
                    (section_id,),
                ).fetchall():
                    _mark(row[0], "section")
            # 文档级兜底（私有笔记附件及不含 section_ids/record_ids 的封面/立绘）
            for row in conn.execute(
                """
                SELECT m2.asset_id FROM media_assets m2, json_each(m2.meta_json, '$.doc_ids') j
                WHERE j.value = ?
                  AND (
                    json_array_length(
                        COALESCE(json_extract(m2.meta_json, '$.section_ids'), '[]')
                    ) = 0
                    OR m2.asset_id LIKE 'media:%'
                    OR m2.asset_id LIKE 'leak:%'
                  )
                UNION
                SELECT json_extract(u.translations_json, '$.asset_id') FROM raw_units u
                WHERE u.doc_id = ? AND u.translations_json LIKE '%asset_id%'
                """,
                (doc_id, doc_id),
            ).fetchall():
                _mark(row[0], "doc")
        except sqlite3.Error:
            return []

        if not scope_by_id:
            return []

        all_ids = list(scope_by_id.keys())
        all_rows: list[Any] = []
        try:
            for i in range(0, len(all_ids), 400):
                chunk = all_ids[i : i + 400]
                ph = ",".join("?" for _ in chunk)
                all_rows.extend(
                    conn.execute(
                        f"SELECT {cols} FROM media_assets m WHERE m.asset_id IN ({ph})",
                        chunk,
                    ).fetchall()
                )
        except sqlite3.Error:
            return []

        def _sort_key(row: Any) -> tuple[int, int, str, str]:
            aid = str(row[0])
            sc = scope_by_id.get(aid, "doc")
            try:
                m = json.loads(str(row[9] or "{}"))
                role = str(m.get("asset_role") or "") if isinstance(m, dict) else ""
            except json.JSONDecodeError:
                role = ""
            return (
                scope_rank.get(sc, 9),
                role_rank.get(role, 9),
                str(row[10] or ""),
                aid,
            )

        all_rows.sort(key=_sort_key)
        base_dir = Path(self.ledger_db_path).parent
        refs: list[dict[str, Any]] = []
        for r in all_rows[:limit]:
            aid = str(r[0])
            try:
                meta = json.loads(str(r[9] or "{}"))
                if not isinstance(meta, dict):
                    meta = {}
            except json.JSONDecodeError:
                meta = {}
            rel = str(r[2])
            fpath = base_dir / rel
            avail = fpath.is_file()
            resolved = str(fpath.resolve()) if avail else None
            refs.append(
                {
                    "asset_id": aid,
                    "work": str(r[1]),
                    "asset_role": str(meta.get("asset_role") or ""),
                    "match_scope": scope_by_id.get(aid, "doc"),
                    "relative_path": rel,
                    "source_archive": str(r[10] or ""),
                    "file_available": avail,
                    "resolved_path": resolved,
                    "absolute_path": resolved,
                    "file_ext": str(r[3]),
                    "size_bytes": int(r[4]),
                    "sha256": str(r[5]),
                    "canon_tier": int(r[6]),
                    "width": meta.get("width"),
                    "height": meta.get("height"),
                    "caption_cn": str(r[7] or ""),
                    "ocr_text": str(meta.get("ocr_text") or r[8] or ""),
                    "mime_type": str(meta.get("mime_type") or ""),
                }
            )
        return refs

    def get_media_asset(self, asset_id: str) -> dict[str, Any] | None:
        """按 asset_id 只读查询单条媒体资产元数据与本地可用性。"""
        with self._ro_conn(self.ledger_db_path, "ledger") as conn:
            has_tbl = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_assets'"
                ).fetchone()
                is not None
            )
            if not has_tbl:
                return None
            row = conn.execute(
                """
                SELECT asset_id, work, source_archive, relative_path, file_ext,
                       size_bytes, sha256, canon_tier, paired_caption,
                       vlm_caption_json, vlm_summary_cn, meta_json
                FROM media_assets
                WHERE asset_id = ?
                """,
                (asset_id,),
            ).fetchone()
            if row is None:
                return None
        try:
            meta = json.loads(str(row[11] or "{}"))
            if not isinstance(meta, dict):
                meta = {}
        except json.JSONDecodeError:
            meta = {}
        rel = str(row[3])
        base_dir = Path(self.ledger_db_path).parent
        fpath = base_dir / rel
        avail = fpath.is_file()
        return {
            "asset_id": str(row[0]),
            "work": str(row[1]),
            "source_archive": str(row[2]),
            "relative_path": rel,
            "file_ext": str(row[4]),
            "size_bytes": int(row[5]),
            "sha256": str(row[6]),
            "canon_tier": int(row[7]),
            "paired_caption": row[8],
            "vlm_summary_cn": row[10],
            "asset_role": str(meta.get("asset_role") or ""),
            "width": meta.get("width"),
            "height": meta.get("height"),
            "mime_type": str(meta.get("mime_type") or ""),
            "entity_id": meta.get("entity_id"),
            "doc_ids": meta.get("doc_ids") or [],
            "file_available": avail,
            "resolved_path": str(fpath.resolve()) if avail else None,
        }

    def collect_doc_media_refs(
        self,
        doc_ids: list[str],
        *,
        roles: tuple[str, ...] = ("story_cg", "chapter_cover"),
        limit_per_doc: int = 8,
    ) -> dict[str, list[dict[str, Any]]]:
        """按 doc_ids 批量聚合适用于 brief_lore 的剧情 CG / 章节封面清单。"""
        clean_docs = [str(d) for d in dict.fromkeys(doc_ids) if d]
        if not clean_docs:
            return {}
        out: dict[str, list[dict[str, Any]]] = defaultdict(list)
        base_dir = Path(self.ledger_db_path).parent
        role_rank = {r: idx for idx, r in enumerate(roles)}

        with self._ro_conn(self.ledger_db_path, "ledger") as conn:
            has_tbl = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_assets'"
                ).fetchone()
                is not None
            )
            if not has_tbl:
                return {}
            media_cols = {
                str(r[1]) for r in conn.execute("PRAGMA table_info(media_assets)").fetchall()
            }
            if "meta_json" not in media_cols:
                return {}
            sel_work = "m.work" if "work" in media_cols else "'' AS work"
            sel_rel = "m.relative_path" if "relative_path" in media_cols else "'' AS relative_path"
            sel_src = (
                "m.source_archive" if "source_archive" in media_cols else "'' AS source_archive"
            )
            sel_cap = (
                "m.paired_caption" if "paired_caption" in media_cols else "NULL AS paired_caption"
            )
            ph = ",".join("?" for _ in clean_docs)
            rows = conn.execute(
                f"""
                SELECT j.value AS doc_id, m.asset_id, {sel_work}, {sel_rel},
                       {sel_src}, {sel_cap}, m.meta_json
                FROM media_assets m, json_each(m.meta_json, '$.doc_ids') j
                WHERE j.value IN ({ph})
                ORDER BY m.asset_id ASC
                """,
                clean_docs,
            ).fetchall()

        per_doc_items: dict[str, list[tuple[int, str, dict[str, Any]]]] = defaultdict(list)
        seen_per_doc: dict[str, set[str]] = defaultdict(set)
        for did, aid, _wk, rel, src_arc, caption, meta_raw in rows:
            did_s, aid_s = str(did), str(aid)
            if aid_s in seen_per_doc[did_s]:
                continue
            try:
                meta = json.loads(str(meta_raw or "{}"))
                if not isinstance(meta, dict):
                    meta = {}
            except json.JSONDecodeError:
                meta = {}
            role = str(meta.get("asset_role") or "")
            if roles and role not in roles:
                continue
            seen_per_doc[did_s].add(aid_s)
            fpath = base_dir / str(rel)
            avail = fpath.is_file()
            item = {
                "asset_id": aid_s,
                "asset_role": role,
                "source_archive": str(src_arc or ""),
                "file_available": avail,
                "paired_caption": caption,
                "width": meta.get("width"),
                "height": meta.get("height"),
            }
            per_doc_items[did_s].append((role_rank.get(role, 99), str(src_arc or aid_s), item))

        for did_s, cands in per_doc_items.items():
            cands.sort(key=lambda x: (x[0], x[1]))
            out[did_s] = [it for _, _, it in cands[:limit_per_doc]]
        return dict(out)

    def search_media(
        self,
        *,
        query: str | None = None,
        doc_id: str | None = None,
        entity_id: str | None = None,
        work: str | None = None,
        asset_role: str | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        """跨别名/章节/关键词只读检索媒体资产清单（不返回二进制，供按需 fetch_media_asset）。"""
        capped_limit = max(1, min(int(limit), 100))
        q_clean = str(query or "").strip()
        did_clean = str(doc_id or "").strip()
        eid_clean = str(entity_id or "").strip()
        work_clean = str(work or "").strip()
        role_clean = str(asset_role or "").strip()
        if not any((q_clean, did_clean, eid_clean, work_clean, role_clean)):
            return {"total_matched": 0, "role_counts": {}, "items": []}

        roles_filter: set[str] | None = None
        if role_clean:
            roles_filter = (
                {"portrait", "full_portrait"} if role_clean == "full_portrait" else {role_clean}
            )

        with self._ro_conn(self.ledger_db_path, "ledger") as conn:
            has_tbl = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_assets'"
                ).fetchone()
                is not None
            )
            if not has_tbl:
                return {"total_matched": 0, "role_counts": {}, "items": []}
            media_cols = {
                str(r[1]) for r in conn.execute("PRAGMA table_info(media_assets)").fetchall()
            }
            has_links = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entity_media_links'"
                ).fetchone()
                is not None
            )

            redirect_map, all_entities, norm_to_eids, _al = self._get_entity_index(conn)

            def _expand_eids(seed_ids: list[str]) -> set[str]:
                out_set: set[str] = set()
                for s_eid in seed_ids:
                    canon_eq = self.equivalences.canonical_for(s_eid)
                    anchor = canon_eq if canon_eq in all_entities else s_eid
                    for mem in self.equivalences.expand_entity_ids([anchor]):
                        out_set.add(mem)
                        for k, v in redirect_map.items():
                            if v == mem:
                                out_set.add(k)
                    out_set.add(s_eid)
                return out_set

            target_eids: set[str] = _expand_eids([eid_clean]) if eid_clean else set()

            # 解析 query 中的实体别名、文档标题及词法词元
            query_eids: set[str] = set()
            query_dids: set[str] = set()
            q_low = q_clean.lower()
            q_tokens: list[str] = []
            if q_clean:
                raw_parts = [
                    p.strip()
                    for p in re.split(r"[\s/|,，、?？!！()（）:：]+", q_clean)
                    if p.strip()
                ]
                tok_seen: set[str] = set()
                for part in raw_parts:
                    for tok in (part, *jieba.lcut_for_search(part)):
                        t = tok.strip()
                        tl = t.lower()
                        if len(t) >= 2 and tl not in tok_seen:
                            tok_seen.add(tl)
                            q_tokens.append(tl)

                # (a) 实体别名展开（整串 + 各词元，涵盖 416 / 可露凯 / 海伦娜 等）
                matched_seeds: list[str] = []
                for probe in [q_clean, *raw_parts, *q_tokens]:
                    nk = _norm_key(probe)
                    if not nk:
                        continue
                    for e in norm_to_eids.get(nk, []):
                        if e not in matched_seeds:
                            matched_seeds.append(e)
                    for e in self.equivalences.lookup_alias_entity_ids(nk):
                        if e not in matched_seeds:
                            matched_seeds.append(e)
                if matched_seeds:
                    query_eids = _expand_eids(matched_seeds)

                # (b) 文档标题 / doc_id 匹配（如 "偏振光" -> gfl1:main:g1-ep-12.5）
                doc_probes = [p for p in [q_low, *[t for t in q_tokens if len(t) >= 2]] if p]
                for probe in doc_probes:
                    for row_d in conn.execute(
                        """
                        SELECT doc_id FROM documents
                        WHERE status = 'active'
                          AND (LOWER(doc_id) = ? OR LOWER(title_cn) LIKE ?)
                        LIMIT 24
                        """,
                        (probe, f"%{probe}%"),
                    ).fetchall():
                        query_dids.add(str(row_d[0]))

            # 采集 entity_media_links（asset_id -> [(entity_id, priority)]）
            asset_links: dict[str, list[tuple[str, int]]] = defaultdict(list)
            if has_links:
                for l_eid, l_aid, l_prio in conn.execute(
                    "SELECT entity_id, asset_id, priority FROM entity_media_links"
                ).fetchall():
                    asset_links[str(l_aid)].append((str(l_eid), int(l_prio or 0)))

            sel_work = "work" if "work" in media_cols else "'' AS work"
            sel_src = "source_archive" if "source_archive" in media_cols else "'' AS source_archive"
            sel_rel = "relative_path" if "relative_path" in media_cols else "'' AS relative_path"
            sel_cap = (
                "paired_caption" if "paired_caption" in media_cols else "NULL AS paired_caption"
            )
            sel_vlm = (
                "vlm_summary_cn" if "vlm_summary_cn" in media_cols else "NULL AS vlm_summary_cn"
            )
            sel_meta = "meta_json" if "meta_json" in media_cols else "'{}' AS meta_json"
            sql = (
                f"SELECT asset_id, {sel_work}, {sel_src}, {sel_rel}, "
                f"{sel_cap}, {sel_vlm}, {sel_meta} "
                "FROM media_assets"
            )
            params: list[Any] = []
            if work_clean and "work" in media_cols:
                sql += " WHERE work = ?"
                params.append(work_clean)
            elif work_clean:
                return {"total_matched": 0, "role_counts": {}, "items": []}
            all_rows = conn.execute(sql, params).fetchall()

        base_dir = Path(self.ledger_db_path).parent
        story_query_dids = {d for d in query_dids if ":doll:" not in d and ":voice:" not in d}
        role_priority = {
            "story_cg": 100,
            "chapter_cover": 90,
            "portrait": 80,
            "full_portrait": 78,
            "dossier_art": 75,
            "skin": 70,
            "avatar": 60,
            "aux_unit": 55,
            "cutscene_poster": 50,
            "scene_bg": 20,
        }

        role_counts: dict[str, int] = defaultdict(int)
        scored: list[tuple[int, int, str, str, dict[str, Any]]] = []
        for aid, wk, src_arc, rel, caption, vlm_sum, meta_raw in all_rows:
            aid_s = str(aid)
            try:
                meta = json.loads(str(meta_raw or "{}"))
                if not isinstance(meta, dict):
                    meta = {}
            except json.JSONDecodeError:
                meta = {}

            role = str(meta.get("asset_role") or "")
            if roles_filter is not None and role not in roles_filter:
                continue

            doc_ids = [str(d) for d in (meta.get("doc_ids") or []) if d]
            if did_clean and did_clean not in doc_ids:
                continue

            link_pairs = asset_links.get(aid_s, [])
            ent_ids_list: list[str] = []
            for le, _lp in link_pairs:
                if le not in ent_ids_list:
                    ent_ids_list.append(le)
            for me in meta.get("entity_ids") or []:
                if me and str(me) not in ent_ids_list:
                    ent_ids_list.append(str(me))
            if meta.get("entity_id") and str(meta["entity_id"]) not in ent_ids_list:
                ent_ids_list.append(str(meta["entity_id"]))

            if target_eids and not (set(ent_ids_list) & target_eids):
                continue

            match_tier = 0
            if q_clean:
                ent_hit = bool(set(ent_ids_list) & query_eids)
                doc_hit = bool(set(doc_ids) & query_dids)
                story_doc_hit = bool(set(doc_ids) & story_query_dids)
                haystack = (
                    f"{src_arc or ''} {caption or ''} {vlm_sum or ''} {meta_raw or ''}"
                ).lower()
                exact_str_hit = q_low in haystack
                tok_hits = sum(1 for tok in q_tokens if tok in haystack)

                if not (ent_hit or doc_hit or exact_str_hit or tok_hits > 0):
                    continue
                if ent_hit or story_doc_hit or exact_str_hit:
                    match_tier = 3
                elif doc_hit:
                    match_tier = 2
                else:
                    match_tier = 1

            fpath = base_dir / str(rel)
            avail = fpath.is_file()
            role_w = role_priority.get(role, 10)
            fname = Path(str(src_arc or aid_s)).name.lower()
            role_counts[role or "other"] += 1
            scored.append(
                (
                    -match_tier,
                    -role_w,
                    fname,
                    aid_s,
                    {
                        "_match_tier": match_tier,
                        "_role_w": role_w,
                        "_fname": fname,
                        "asset_id": aid_s,
                        "work": str(wk),
                        "asset_role": role,
                        "source_archive": str(src_arc or ""),
                        "width": meta.get("width"),
                        "height": meta.get("height"),
                        "file_available": avail,
                        "doc_ids": doc_ids,
                        "entity_ids": ent_ids_list,
                        "paired_caption": caption,
                    },
                )
            )

        scored.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
        return {
            "total_matched": len(scored),
            "role_counts": dict(sorted(role_counts.items())),
            "items": [item for _, _, _, _, item in scored[:capped_limit]],
        }
