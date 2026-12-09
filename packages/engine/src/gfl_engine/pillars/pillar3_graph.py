"""支柱三：原生 HippoRAG 2 只读跨作多跳知识图谱检索（igraph PPR / 纯 SQLite 2-hop 降级）。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import pickle
import re
import sys
import threading
from collections import defaultdict
from pathlib import Path
from typing import Any

from gfl_engine.envelope import (
    BonusSignals,
    PayloadHit,
    SearchEnvelope,
    estimate_tokens,
    truncate_to_token_budget,
)
from gfl_engine.pillars.script_index import PillarOneEngine
from gfl_engine.sqlite_uri import open_sqlite_readonly

_LOW_INFO_PREDICATES = frozenset(
    {
        "画师",
        "日语配音",
        "配音",
        "声优",
        "cv",
        "使用弹药",
        "枪械类型",
        "供弹方式",
        "有效射程",
        "枪机种类",
        "武器类型",
        "口径",
        "射速",
        "重量",
        "全长",
        "全高",
        "别名",
        "别称",
        "英文名",
        "日文名",
        "韩文名",
        "状态",
        "职业",
        "提及",
        "身份",
    }
)


def _load_igraph() -> Any | None:
    try:
        import igraph as ig

        return ig
    except ImportError:
        return None


def _load_pyarrow_parquet() -> Any | None:
    try:
        import pyarrow.parquet as pq

        return pq
    except ImportError:
        return None


def _load_numpy() -> Any | None:
    try:
        import numpy as np

        return np
    except ImportError:
        return None


def normalize_cjk_ocr_spaces(s: str) -> str:
    """折叠中文字间异常 OCR 空白（不影响英文单词间空格）。"""
    if not s:
        return ""
    return re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", s)


def _norm_key(text: str) -> str:
    cleaned = normalize_cjk_ocr_spaces(text)
    return re.sub(r"[\s·・\-_\"'“”‘’]+", "", cleaned).lower()


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


class PillarThreeGraphEngine:
    """只读 HippoRAG 2 图谱检索引擎（基于 igraph PPR 多跳联想，零重推理依赖）。"""

    def __init__(
        self,
        *,
        hipporag_dir: Path,
        index_p1_db_path: Path,
        ledger_db_path: Path,
        runtime_cache_dir: Path | None = None,
        entity_equivalences_path: Path | None = None,
        glossary_path: Path | None = None,
        p1_helper: PillarOneEngine | None = None,
    ) -> None:
        self.hipporag_dir = hipporag_dir
        self.index_p1_db_path = index_p1_db_path
        self.ledger_db_path = ledger_db_path
        self.runtime_cache_dir = runtime_cache_dir
        self.entity_equivalences_path = entity_equivalences_path
        self.glossary_path = glossary_path
        self._loaded = False
        self._cache_hit = False
        self._graph: Any = None
        # 紧凑缓存结构：仅保留检索所需最小元组与 intern 字符串
        self._node_labels: list[str] = []
        self._triples_by_cid: dict[str, list[tuple[str, str, str]]] = {}
        self._triples_by_norm: dict[str, list[tuple[str, str, str]]] = {}
        self._phrase_vecs: tuple[list[int], Any] | None = None
        self._eid_to_phrase_indices: dict[str, list[int]] = {}
        self._phrase_nodes: list[tuple[int, str]] = []
        self._registered_phrase_indices: set[int] = set()
        self._node_degrees: list[int] = []
        self._ocr_truncated_fragments: set[str] = set()
        self._passage_nodes: list[tuple[int, str, int]] = []
        self._p1: PillarOneEngine | None = p1_helper
        self._load_lock = threading.Lock()

    @staticmethod
    def dependency_available() -> bool:
        return (
            _load_igraph() is not None
            and _load_pyarrow_parquet() is not None
            and _load_numpy() is not None
        )

    def _parquet_ready(self) -> bool:
        return (self.hipporag_dir / "nodes.parquet").exists() and (
            self.hipporag_dir / "edges.parquet"
        ).exists()

    def _make_p1(self) -> PillarOneEngine:
        if self._p1 is not None:
            return self._p1
        return PillarOneEngine(
            ledger_db_path=self.ledger_db_path,
            index_p1_db_path=self.index_p1_db_path,
            entity_equivalences_path=self.entity_equivalences_path,
            glossary_path=self.glossary_path,
        )

    def is_ready(self) -> bool:
        if self.dependency_available():
            return self._parquet_ready()
        return self.index_p1_db_path.exists() and self.ledger_db_path.exists()

    def _cache_file_path(self) -> Path | None:
        if self.runtime_cache_dir is None:
            return None
        sig_parts = ["v4", str(self.hipporag_dir.resolve())]
        for fname in (
            "nodes.parquet",
            "edges.parquet",
            "triples.parquet",
            "node_embeddings.parquet",
        ):
            fpath = self.hipporag_dir / fname
            if fpath.exists():
                st = fpath.stat()
                sig_parts.append(f"{fname}:{st.st_size}:{st.st_mtime_ns}")
            else:
                sig_parts.append(f"{fname}:missing")
        digest = hashlib.sha256("|".join(sig_parts).encode()).hexdigest()[:16]
        return self.runtime_cache_dir / f"hipporag_v4_{digest}.pkl"

    def warmup(self) -> bool:
        """预热图谱并建立紧凑派生二进制缓存（无可选依赖时仅预热纯 SQLite 轻量共现引擎）。"""
        if self.dependency_available():
            if self._parquet_ready():
                self._ensure_loaded()
                return self._loaded
            return False
        if self.index_p1_db_path.exists() and self.ledger_db_path.exists():
            self._p1 = self._make_p1()
            self._p1.warmup_cache()
            return True
        return False

    def _ensure_loaded(self) -> None:
        if self._loaded or not (self.dependency_available() and self._parquet_ready()):
            return
        with self._load_lock:
            self._ensure_loaded_locked()

    def _ensure_loaded_locked(self) -> None:
        if self._loaded or not (self.dependency_available() and self._parquet_ready()):
            return
        ig = _load_igraph()
        pq = _load_pyarrow_parquet()
        np = _load_numpy()
        assert ig is not None and pq is not None and np is not None
        cache_path = self._cache_file_path()
        if cache_path is not None and cache_path.exists():
            try:
                with cache_path.open("rb") as fh:
                    snap = pickle.load(fh)
                self._graph = snap["graph"]
                self._node_labels = snap["node_labels"]
                self._triples_by_cid = snap["triples_by_cid"]
                self._triples_by_norm = snap["triples_by_norm"]
                self._phrase_vecs = snap["phrase_vecs"]
                self._eid_to_phrase_indices = snap["eid_to_phrase_indices"]
                self._phrase_nodes = snap["phrase_nodes"]
                self._registered_phrase_indices = set(snap.get("registered_phrase_indices") or ())
                self._node_degrees = list(snap.get("node_degrees") or ())
                self._ocr_truncated_fragments = set(snap.get("ocr_truncated_fragments") or ())
                self._passage_nodes = snap["passage_nodes"]
                self._p1 = self._make_p1()
                self._p1.warmup_cache()
                self._loaded = True
                self._cache_hit = True
                return
            except Exception:
                pass

        self._p1 = self._make_p1()
        self._p1.warmup_cache()

        # 从底账实体与术语表收集已注册专名规范键（纯结构化，零硬编码停用词）
        registered_norms: set[str] = set()
        with open_sqlite_readonly(self.ledger_db_path) as lconn:
            _rmap, _aent, norm_to_eids, _al = self._p1._get_entity_index(lconn)
            registered_norms.update(norm_to_eids.keys())
        registered_norms.update(self._p1.glossary._norm_to_terms.keys())

        nodes_py = pq.read_table(self.hipporag_dir / "nodes.parquet").to_pylist()
        edges_py = pq.read_table(self.hipporag_dir / "edges.parquet").to_pylist()
        node_idx = {str(n["node_id"]): i for i, n in enumerate(nodes_py)}
        self._node_labels = [
            sys.intern(normalize_cjk_ocr_spaces(str(n.get("label") or "")).strip())
            for n in nodes_py
        ]

        g = ig.Graph(n=len(nodes_py), directed=False)
        edge_pairs: list[tuple[int, int]] = []
        weights: list[float] = []
        for e in edges_py:
            u = node_idx.get(str(e["src"]))
            v = node_idx.get(str(e["dst"]))
            if u is not None and v is not None:
                edge_pairs.append((u, v))
                weights.append(max(0.05, float(e.get("weight") or 1.0)))
        if edge_pairs:
            g.add_edges(edge_pairs)
            g.es["weight"] = weights
        self._graph = g
        self._node_degrees = list(g.degree()) if len(nodes_py) > 0 else []

        # 识别长度 <= 3 且为某个更长注册专名真后缀的 OCR 断头碎片（如 "蝶事件" -> "蝴蝶事件"）
        long_cjk_proper: set[str] = {nk for nk in registered_norms if len(nk) >= 4 and _has_cjk(nk)}
        for i, n in enumerate(nodes_py):
            if n.get("node_type") == "phrase":
                lbl_n = _norm_key(self._node_labels[i])
                if (
                    len(lbl_n) >= 4
                    and _has_cjk(lbl_n)
                    and (n.get("entity_id") or lbl_n in registered_norms)
                ):
                    long_cjk_proper.add(lbl_n)
        ocr_frags: set[str] = set()
        for i, n in enumerate(nodes_py):
            if n.get("node_type") != "phrase":
                continue
            lbl_n = _norm_key(self._node_labels[i])
            if (
                2 <= len(lbl_n) <= 3
                and _has_cjk(lbl_n)
                and not n.get("entity_id")
                and lbl_n not in registered_norms
                and any(lp.endswith(lbl_n) and len(lp) > len(lbl_n) for lp in long_cjk_proper)
            ):
                ocr_frags.add(lbl_n)
        self._ocr_truncated_fragments = ocr_frags

        tri_path = self.hipporag_dir / "triples.parquet"
        self._triples_by_cid = {}
        if tri_path.exists():
            tri_tbl = pq.read_table(
                tri_path,
                columns=["chunk_id", "subject_label", "predicate", "object_label"],
            )
            cids_col = tri_tbl["chunk_id"].to_pylist()
            subs_col = tri_tbl["subject_label"].to_pylist()
            preds_col = tri_tbl["predicate"].to_pylist()
            objs_col = tri_tbl["object_label"].to_pylist()
            for c_raw, s_raw, p_raw, o_raw in zip(
                cids_col, subs_col, preds_col, objs_col, strict=True
            ):
                s = normalize_cjk_ocr_spaces(str(s_raw or "")).strip()
                p = normalize_cjk_ocr_spaces(str(p_raw or "")).strip()
                o = normalize_cjk_ocr_spaces(str(o_raw or "")).strip()
                if not (s and p and o):
                    continue
                if p.lower() in _LOW_INFO_PREDICATES:
                    continue
                if _norm_key(s) in ocr_frags or _norm_key(o) in ocr_frags:
                    continue
                cid_s = str(c_raw)
                bucket = self._triples_by_cid.setdefault(cid_s, [])
                if len(bucket) < 12:
                    bucket.append((sys.intern(s), sys.intern(p), sys.intern(o)))
        self._triples_by_norm = self._build_norm_triple_index(self._triples_by_cid)

        n_emb_path = self.hipporag_dir / "node_embeddings.parquet"
        self._phrase_vecs = None
        if n_emb_path.exists():
            emb_tbl = pq.read_table(n_emb_path)
            ntypes = emb_tbl["node_type"].to_pylist()
            nids = emb_tbl["node_id"].to_pylist()
            embs = emb_tbl["embedding"].to_pylist()
            idx_list: list[int] = []
            vec_list: list[Any] = []
            for nt, nid, emb_raw in zip(ntypes, nids, embs, strict=True):
                if nt == "phrase":
                    ni = node_idx.get(str(nid))
                    if ni is not None:
                        v = np.asarray(emb_raw, dtype=np.float32)
                        if not (np.isnan(v).any() or np.isinf(v).any()):
                            idx_list.append(ni)
                            vec_list.append(v.astype(np.float16))
            if vec_list:
                self._phrase_vecs = (idx_list, np.vstack(vec_list))

        self._eid_to_phrase_indices = defaultdict(list)
        self._phrase_nodes = []
        self._registered_phrase_indices = set()
        self._passage_nodes = []
        for i, n in enumerate(nodes_py):
            ntype = n.get("node_type")
            if ntype == "phrase":
                eid = str(n.get("entity_id") or "")
                lbl_n = _norm_key(self._node_labels[i])
                if lbl_n in ocr_frags:
                    continue
                if eid:
                    self._eid_to_phrase_indices[sys.intern(eid)].append(i)
                    self._registered_phrase_indices.add(i)
                elif lbl_n in registered_norms:
                    self._registered_phrase_indices.add(i)
                if lbl_n:
                    self._phrase_nodes.append((i, sys.intern(lbl_n)))
            elif ntype == "passage" and str(n.get("status") or "active") == "active":
                cid_n = str(n.get("chunk_id") or "")
                if cid_n:
                    self._passage_nodes.append(
                        (i, sys.intern(cid_n), int(n.get("canon_tier_min") or 30))
                    )

        self._loaded = True
        self._cache_hit = False

        if cache_path is not None:
            with contextlib.suppress(Exception):
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = cache_path.with_suffix(".tmp")
                with tmp_path.open("wb") as fh:
                    pickle.dump(
                        {
                            "graph": self._graph,
                            "node_labels": self._node_labels,
                            "triples_by_cid": self._triples_by_cid,
                            "triples_by_norm": self._triples_by_norm,
                            "phrase_vecs": self._phrase_vecs,
                            "eid_to_phrase_indices": dict(self._eid_to_phrase_indices),
                            "phrase_nodes": self._phrase_nodes,
                            "registered_phrase_indices": list(self._registered_phrase_indices),
                            "node_degrees": self._node_degrees,
                            "ocr_truncated_fragments": list(self._ocr_truncated_fragments),
                            "passage_nodes": self._passage_nodes,
                        },
                        fh,
                        protocol=pickle.HIGHEST_PROTOCOL,
                    )
                tmp_path.replace(cache_path)

    @staticmethod
    def _build_norm_triple_index(
        triples_by_cid: dict[str, list[tuple[str, str, str]]],
    ) -> dict[str, list[tuple[str, str, str]]]:
        """构建按归一化首/尾实体索引的紧凑三元组字典（过滤低信息谓词，每键上限 24 条）。"""
        by_norm: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        for tr_list in triples_by_cid.values():
            for s, p, o in tr_list:
                if p.lower() in _LOW_INFO_PREDICATES:
                    continue
                s_norm = _norm_key(s)
                o_norm = _norm_key(o)
                if s_norm and len(by_norm[s_norm]) < 24:
                    by_norm[s_norm].append((s, p, o))
                if o_norm and o_norm != s_norm and len(by_norm[o_norm]) < 24:
                    by_norm[o_norm].append((s, p, o))
        return dict(by_norm)

    def _extract_bridging_paths(
        self,
        *,
        seed_norms: set[str],
        passage_triples: list[tuple[str, str, str]],
        max_paths: int = 3,
    ) -> list[str]:
        """提取连接查询种子实体与命中切片的高信息 1 跳 / 2 跳桥接三元组路径。"""
        if not passage_triples and not seed_norms:
            return []
        scored_paths: list[tuple[float, str]] = []
        seen: set[str] = set()

        def _push(score: float, line: str) -> None:
            if line not in seen:
                seen.add(line)
                scored_paths.append((score, line))

        # 1) 高信息 2 跳桥接：seed --(p1)--> bridge --(p2)--> passage_entity
        for ps, pp, po in passage_triples[:10]:
            if pp.lower() in _LOW_INFO_PREDICATES:
                continue
            ps_n, po_n = _norm_key(ps), _norm_key(po)
            if ps_n in seed_norms or po_n in seed_norms:
                continue
            for cand_norm, cand_lbl, is_obj_match in ((ps_n, ps, True), (po_n, po, False)):
                for ss, sp, so in self._triples_by_norm.get(cand_norm, ())[:12]:
                    if sp.lower() in _LOW_INFO_PREDICATES:
                        continue
                    ss_n, so_n = _norm_key(ss), _norm_key(so)
                    if ss_n in seed_norms and so_n == cand_norm and is_obj_match:
                        _push(3.0, f"[{ss} --({sp})--> {cand_lbl} --({pp})--> {po}]")
                    elif so_n in seed_norms and ss_n == cand_norm and not is_obj_match:
                        _push(3.0, f"[{so} <--({sp})-- {cand_lbl} <--({pp})-- {ps}]")

        # 2) 直接命中种子的 1 跳高信息三元组（双端皆命中种子加权更高）
        for ps, pp, po in passage_triples:
            if pp.lower() in _LOW_INFO_PREDICATES:
                continue
            ps_hit = _norm_key(ps) in seed_norms
            po_hit = _norm_key(po) in seed_norms
            if ps_hit or po_hit:
                w = 2.5 if (ps_hit and po_hit) else 2.0
                _push(w, f"[{ps} --({pp})--> {po}]")

        # 3) 若种子实体本身有 2-hop 邻接桥接链，直接补充核心关系链
        if len(scored_paths) < max_paths and seed_norms:
            for sn in sorted(seed_norms)[:4]:
                for ss, sp, so in self._triples_by_norm.get(sn, ())[:6]:
                    if sp.lower() in _LOW_INFO_PREDICATES:
                        continue
                    _push(1.5, f"[{ss} --({sp})--> {so}]")

        # 4) 兜底展示切片内高信息三元组
        if not scored_paths:
            for ps, pp, po in passage_triples[:max_paths]:
                _push(1.0, f"[{ps} --({pp})--> {po}]")

        scored_paths.sort(key=lambda x: (-x[0], x[1]))
        return [line for _, line in scored_paths[:max_paths]]

    def _extract_proper_noun_seeds(
        self,
        canon_query: str,
        *,
        seed_entity_ids: list[str] | None = None,
    ) -> tuple[list[str], set[str], dict[str, str]]:
        """最长专名优先 + 跨度消费种子提取（纯结构化，严禁普通名词与被包含子串扩散）。"""
        assert self._p1 is not None
        q_clean = normalize_cjk_ocr_spaces(canon_query).strip()
        q_low = q_clean.lower()

        with open_sqlite_readonly(self.ledger_db_path) as lconn:
            _rmap, all_entities, norm_to_eids, _al_by_eid = self._p1._get_entity_index(lconn)

        # 汇总已注册专名表：底账实体/别名 + 术语表 + 已绑定 entity_id 的图谱短语节点
        # 同时补充图谱中非噪声、非泛化枢纽的未注册短语节点（如尚未补齐 entity_id 的人名/专名）
        surface_to_eids: dict[str, list[str]] = defaultdict(list)
        registered_surfaces: set[str] = set()
        for nk, eids in norm_to_eids.items():
            if len(nk) >= 2:
                surface_to_eids[nk].extend(eids)
                registered_surfaces.add(nk)
        for nk in self._p1.glossary._norm_to_terms:
            if len(nk) >= 2:
                surface_to_eids.setdefault(nk, [])
                registered_surfaces.add(nk)
        unreg_degs = [
            self._node_degrees[idx]
            for idx, _lbl in self._phrase_nodes
            if idx not in self._registered_phrase_indices and idx < len(self._node_degrees)
        ]
        unreg_hub_cap = 200
        if unreg_degs:
            unreg_degs_sorted = sorted(unreg_degs)
            p99 = unreg_degs_sorted[int(0.99 * (len(unreg_degs_sorted) - 1))]
            unreg_hub_cap = max(200, int(p99))
        for idx, lbl_n in self._phrase_nodes:
            if len(lbl_n) < 2 or lbl_n in self._ocr_truncated_fragments:
                continue
            if idx in self._registered_phrase_indices:
                surface_to_eids.setdefault(lbl_n, [])
                registered_surfaces.add(lbl_n)
            else:
                deg = self._node_degrees[idx] if idx < len(self._node_degrees) else 0
                if 3 <= deg <= unreg_hub_cap:
                    surface_to_eids.setdefault(lbl_n, [])

        # 在紧凑归一化串上扫描所有候选专名跨度，按长度降序（同长度已注册优先）贪心消费字符区间
        compact_chars: list[str] = []
        for ch in q_low:
            if ch in {" ", "\t", "\n", "\r", "·", "・", "-", "_", '"', "'", "“", "”", "‘", "’"}:
                continue
            compact_chars.append(ch)
        q_compact = "".join(compact_chars)

        spans: list[tuple[int, int, str, list[str], bool]] = []
        for nk, eids in surface_to_eids.items():
            if nk in self._ocr_truncated_fragments:
                continue
            # 纯 ASCII 短词要求词边界，防止 "ar" 误命中 "start"
            if (
                nk.isascii()
                and len(nk) <= 3
                and not re.search(rf"(?<![a-z0-9]){re.escape(nk)}(?![a-z0-9])", q_low)
            ):
                continue
            is_reg = nk in registered_surfaces
            pos = q_compact.find(nk)
            while pos >= 0:
                spans.append((pos, pos + len(nk), nk, eids, is_reg))
                pos = q_compact.find(nk, pos + len(nk))

        spans.sort(key=lambda x: (-(x[1] - x[0]), not x[4], x[0]))
        occupied = [False] * len(q_compact)
        raw_eids: list[str] = list(seed_entity_ids or [])
        seed_norms: set[str] = set()
        eid_to_name: dict[str, str] = {}

        for start, end, nk, eids, _is_reg in spans:
            if any(occupied[start:end]):
                continue
            for p_i in range(start, end):
                occupied[p_i] = True
            seed_norms.add(nk)
            for eid in eids:
                raw_eids.append(eid)
                ent = all_entities.get(eid)
                if ent:
                    eid_to_name[eid] = str(ent.get("canonical_name_cn") or eid)
                    cn_nk = _norm_key(eid_to_name[eid])
                    if cn_nk:
                        seed_norms.add(cn_nk)
            # 若命中术语表中的复合专名（如“蝴蝶事件”），补入其规范中文名
            for term in self._p1.glossary._norm_to_terms.get(nk, ()):
                t_nk = _norm_key(term.canonical_cn)
                if t_nk:
                    seed_norms.add(t_nk)

        target_eids = self._p1.equivalences.expand_entity_ids(raw_eids)
        for eid in target_eids:
            ent = all_entities.get(eid)
            if ent:
                eid_to_name.setdefault(eid, str(ent.get("canonical_name_cn") or eid))
                cn_nk = _norm_key(eid_to_name[eid])
                if cn_nk:
                    seed_norms.add(cn_nk)
        return target_eids, seed_norms, eid_to_name

    def _search_graph_lite(
        self,
        query: str,
        *,
        works: list[str] | None = None,
        seed_entity_ids: list[str] | None,
        canon_max_tier: int,
        limit: int,
        max_tokens: int,
        dep_missing: bool,
        max_graph_paths: int = 3,
    ) -> SearchEnvelope:
        """无 igraph/pyarrow（如 Android Termux）时的纯 SQLite 2-hop 实体共现图谱降级检索。"""
        degraded_tag = (
            "pillar3_igraph_unavailable_lite_fallback"
            if dep_missing
            else "hipporag_parquet_unavailable_lite_fallback"
        )
        if not (self.index_p1_db_path.exists() and self.ledger_db_path.exists()):
            return SearchEnvelope(
                query=query,
                canon_max_tier=canon_max_tier,
                used_tokens=0,
                max_tokens=max_tokens,
                total_candidates=0,
                bonus_signals=BonusSignals(degraded_modes=["hipporag_not_ready"]),
            )
        if self._p1 is None:
            self._p1 = self._make_p1()
            self._p1.warmup_cache()

        canon_query, _ = self._p1.equivalences.canonicalize_query(normalize_cjk_ocr_spaces(query))
        target_eids, _seed_norms, eid_to_name = self._extract_proper_noun_seeds(
            canon_query, seed_entity_ids=seed_entity_ids
        )
        if not target_eids:
            return SearchEnvelope(
                query=query,
                canon_max_tier=canon_max_tier,
                used_tokens=0,
                max_tokens=max_tokens,
                total_candidates=0,
                bonus_signals=BonusSignals(degraded_modes=[degraded_tag, "hipporag_no_seed_match"]),
            )

        clean_works = [str(w).strip() for w in (works or []) if str(w).strip()]
        work_sql = ""
        if clean_works:
            w_ph = ",".join("?" for _ in clean_works)
            work_sql = f" AND json_extract(facets_json, '$.\"core.work\"') IN ({w_ph})"

        with open_sqlite_readonly(self.index_p1_db_path) as iconn:
            tag_registry = self._p1.get_tag_registry(iconn)
            # 1) 严格利用 idx_chunk_entities_eid(entity_id, role) 索引快扫
            cand_scores: dict[str, float] = defaultdict(float)
            cand_seed_sets: dict[str, set[str]] = defaultdict(set)
            for eid_t in target_eids[:12]:
                for cid_r, mcnt in iconn.execute(
                    "SELECT chunk_id, mention_count FROM chunk_entities "
                    "WHERE entity_id = ? LIMIT 180",
                    (eid_t,),
                ).fetchall():
                    scid = str(cid_r)
                    cand_scores[scid] += float(mcnt or 1)
                    cand_seed_sets[scid].add(eid_t)

            # 对命中多粒种子的共现交集切片施以高加权
            for scid, sset in cand_seed_sets.items():
                if len(sset) > 1:
                    cand_scores[scid] += 12.0 * (len(sset) - 1)

            pre_cap = 260 if clean_works else 90
            pre_cids = [
                cid for cid, _ in sorted(cand_scores.items(), key=lambda x: -x[1])[:pre_cap]
            ]
            chunk_scores: dict[str, float] = {}
            hop1_cids: list[str] = []
            if pre_cids:
                cph_pre = ",".join("?" for _ in pre_cids)
                for (cid_ok,) in iconn.execute(
                    f"""
                    SELECT chunk_id FROM chunks
                    WHERE chunk_id IN ({cph_pre})
                      AND canon_tier <= ? AND status = 'active' AND index_in_rag = 1{work_sql}
                    """,
                    (*pre_cids, canon_max_tier, *clean_works),
                ).fetchall():
                    scid = str(cid_ok)
                    chunk_scores[scid] = cand_scores[scid]
                    hop1_cids.append(scid)
            hop1_cids.sort(key=lambda c: -chunk_scores[c])

            bridge_paths: list[str] = []
            if hop1_cids:
                top_hop1 = hop1_cids[:16]
                cph = ",".join("?" for _ in top_hop1)
                co_rows = iconn.execute(
                    f"""
                    SELECT entity_id, SUM(mention_count) AS w
                    FROM chunk_entities
                    WHERE chunk_id IN ({cph})
                    GROUP BY entity_id
                    ORDER BY w DESC
                    LIMIT 12
                    """,
                    top_hop1,
                ).fetchall()
                target_set = set(target_eids)
                bridge_eids = [str(r[0]) for r in co_rows if str(r[0]) not in target_set][:5]
                if bridge_eids:
                    seed_lbl = next(iter(eid_to_name.values()), target_eids[0])
                    name_lookup: dict[str, str] = {}
                    if self._p1._entity_cache is not None:
                        all_ents = self._p1._entity_cache[2]
                        for be in bridge_eids:
                            if be in all_ents:
                                name_lookup[be] = str(all_ents[be].get("canonical_name_cn") or be)
                    for be in bridge_eids[:3]:
                        be_lbl = name_lookup.get(be, be.split("-", 1)[-1])
                        bridge_paths.append(f"[{seed_lbl} --(共现于节)--> {be_lbl}]")

                    hop2_cand: dict[str, float] = defaultdict(float)
                    for be in bridge_eids[:4]:
                        for cid_r, mcnt in iconn.execute(
                            "SELECT chunk_id, mention_count FROM chunk_entities "
                            "WHERE entity_id = ? LIMIT 80",
                            (be,),
                        ).fetchall():
                            hop2_cand[str(cid_r)] += 0.45 * float(mcnt or 1)
                    h2_cap = 160 if clean_works else 40
                    top_h2 = [c for c, _ in sorted(hop2_cand.items(), key=lambda x: -x[1])[:h2_cap]]
                    if top_h2:
                        h2ph = ",".join("?" for _ in top_h2)
                        for (cid_ok,) in iconn.execute(
                            f"""
                            SELECT chunk_id FROM chunks
                            WHERE chunk_id IN ({h2ph})
                              AND canon_tier <= ? AND status = 'active'
                              AND index_in_rag = 1{work_sql}
                            """,
                            (*top_h2, canon_max_tier, *clean_works),
                        ).fetchall():
                            scid = str(cid_ok)
                            chunk_scores[scid] = chunk_scores.get(scid, 0.0) + hop2_cand[scid]

            ranked_cids = [
                cid for cid, _ in sorted(chunk_scores.items(), key=lambda x: -x[1])[:limit]
            ]
            chunk_meta_db: dict[str, tuple[Any, ...]] = {}
            if ranked_cids:
                rph = ",".join("?" for _ in ranked_cids)
                for row in iconn.execute(
                    f"""
                    SELECT chunk_id, doc_id, section_id, start_record_id, end_record_id,
                           canon_tier, status, raw_hash, raw_text, facets_json
                    FROM chunks WHERE chunk_id IN ({rph}) AND index_in_rag = 1
                    """,
                    ranked_cids,
                ).fetchall():
                    chunk_meta_db[str(row[0])] = row

        payload_hits: list[PayloadHit] = []
        used_tokens = 0
        for cid in ranked_cids:
            db_row = chunk_meta_db.get(cid)
            if not db_row:
                continue
            facets = json.loads(db_row[9] or "{}")
            wk_val = str(facets.get("core.work") or "")
            if clean_works and wk_val not in clean_works:
                continue
            if bridge_paths:
                facets["lore.graph_paths"] = bridge_paths[:2]
            title_cn = str(facets.get("core.title_cn") or db_row[1])
            sec_title = str(facets.get("core.section_title_cn") or db_row[2])
            meta_tokens = estimate_tokens(f"{cid} {title_cn} {sec_title}") + 12
            remaining = max_tokens - used_tokens - meta_tokens
            if remaining <= 40 and payload_hits:
                break
            bounded, was_trunc = truncate_to_token_budget(str(db_row[8]), max(40, remaining))
            hit_tokens = meta_tokens + estimate_tokens(bounded)
            if payload_hits and used_tokens + hit_tokens > max_tokens:
                break
            payload_hits.append(
                PayloadHit(
                    chunk_id=cid,
                    doc_id=str(db_row[1]),
                    section_id=str(db_row[2]),
                    start_record_id=str(db_row[3]),
                    end_record_id=str(db_row[4]),
                    work=str(facets.get("core.work") or ""),
                    doc_type=str(facets.get("core.doc_type") or ""),
                    canon_tier=int(db_row[5]),
                    status=str(db_row[6]),
                    title_cn=title_cn,
                    section_title_cn=sec_title,
                    text=bounded,
                    score=round(float(chunk_scores[cid]), 4),
                    entity_ids=list(facets.get("lore.entity_ids") or []),
                    cg_refs=list(facets.get("lore.cg_refs") or []),
                    truncated=was_trunc,
                    raw_hash=str(db_row[7] or ""),
                    facets=facets,
                    reflected_tags=self._p1.reflect_tags(facets, tag_registry),
                )
            )
            used_tokens += hit_tokens

        return SearchEnvelope(
            query=query,
            canon_max_tier=canon_max_tier,
            used_tokens=used_tokens,
            max_tokens=max_tokens,
            total_candidates=len(chunk_scores),
            payload=payload_hits,
            bonus_signals=BonusSignals(
                degraded_modes=[degraded_tag],
                query_expansions=sorted(target_eids)[:16],
                graph_paths=bridge_paths[:max_graph_paths],
            ),
        )

    def search_graph(
        self,
        query: str,
        *,
        query_vec: Any = None,
        works: list[str] | None = None,
        seed_entity_ids: list[str] | None = None,
        canon_max_tier: int = 25,
        limit: int = 8,
        max_tokens: int = 4000,
        damping: float = 0.85,
        max_graph_paths: int = 3,
    ) -> SearchEnvelope:
        """执行短语/实体锚点匹配 + Personalized PageRank 多跳扩散（缺依赖时自动走 SQLite 降级）。"""
        if not (self.dependency_available() and self._parquet_ready()):
            return self._search_graph_lite(
                query,
                works=works,
                seed_entity_ids=seed_entity_ids,
                canon_max_tier=canon_max_tier,
                limit=limit,
                max_tokens=max_tokens,
                dep_missing=not self.dependency_available(),
                max_graph_paths=max_graph_paths,
            )

        self._ensure_loaded()
        np = _load_numpy()
        assert self._graph is not None and self._p1 is not None and np is not None

        # 1) T5: 最长专名优先 + 跨度消费种子提取（阻断子串误触与普通名词扩散）
        canon_query, _ = self._p1.equivalences.canonicalize_query(normalize_cjk_ocr_spaces(query))
        target_eids_list, seed_norms, _eid_to_name = self._extract_proper_noun_seeds(
            canon_query, seed_entity_ids=seed_entity_ids
        )
        target_eids: set[str] = set(target_eids_list)

        # 结构化度数阈值：对无实体注册且度极高的泛化枢纽节点施加抑制
        unreg_degs = [
            self._node_degrees[idx]
            for idx, _ in self._phrase_nodes
            if idx not in self._registered_phrase_indices and idx < len(self._node_degrees)
        ]
        hub_deg_thresh = max(200, int(np.percentile(unreg_degs, 99))) if unreg_degs else 200

        def _deg_damp(n_idx: int) -> float:
            deg = self._node_degrees[n_idx] if n_idx < len(self._node_degrees) else 1
            return 1.0 / math.log2(max(2, deg) + 1.0)

        seed_weights: dict[int, float] = {}
        for eid in target_eids:
            for idx in self._eid_to_phrase_indices.get(eid, ()):
                seed_weights[idx] = seed_weights.get(idx, 0.0) + 2.0 * _deg_damp(idx)
                lbl_s = _norm_key(self._node_labels[idx])
                if lbl_s:
                    seed_norms.add(lbl_s)

        # 精确匹配已消费的高价值专名规范键（禁止反向子串 lbl_n in qn 唤醒普通名词）
        if seed_norms:
            for idx, lbl_n in self._phrase_nodes:
                if lbl_n in seed_norms:
                    deg = self._node_degrees[idx] if idx < len(self._node_degrees) else 1
                    if idx not in self._registered_phrase_indices and deg > hub_deg_thresh:
                        continue
                    seed_weights[idx] = seed_weights.get(idx, 0.0) + 1.4 * _deg_damp(idx)
        elif not self._registered_phrase_indices:
            # 仅针对极简合成单测图谱（无实体/术语注册）的兜底匹配
            q_tokens = [
                _norm_key(t)
                for t in re.split(r"[\s/|,，、?？!！()（）]+", canon_query)
                if len(t.strip()) >= 2
            ]
            for idx, lbl_n in self._phrase_nodes:
                if lbl_n in q_tokens:
                    seed_weights[idx] = seed_weights.get(idx, 0.0) + 1.2
                    seed_norms.add(lbl_n)

        # 2) 可选节点向量补足语义种子（仅限已注册非断字专名节点 + 度数阻尼，防止普通名词枢纽污染）
        if query_vec is not None and self._phrase_vecs is not None:
            q_arr = np.asarray(query_vec, dtype=np.float32)
            if not (np.isnan(q_arr).any() or np.isinf(q_arr).any()):
                idx_list, mat = self._phrase_vecs
                sims = (
                    mat.astype(np.float32, copy=False) @ q_arr
                    if mat.dtype != np.float32
                    else mat @ q_arr
                )
                top_k = min(8, len(sims))
                if top_k > 0:
                    top_pos = np.argpartition(-sims, top_k - 1)[:top_k]
                    for pos in top_pos:
                        sim_v = float(sims[pos])
                        if sim_v > 0.45:
                            n_i = idx_list[int(pos)]
                            if (
                                self._registered_phrase_indices
                                and n_i not in self._registered_phrase_indices
                            ):
                                continue
                            lbl_n = _norm_key(self._node_labels[n_i])
                            if lbl_n in self._ocr_truncated_fragments:
                                continue
                            seed_weights[n_i] = seed_weights.get(n_i, 0.0) + sim_v * _deg_damp(n_i)

        if not seed_weights or self._graph.ecount() == 0:
            return SearchEnvelope(
                query=query,
                canon_max_tier=canon_max_tier,
                used_tokens=0,
                max_tokens=max_tokens,
                total_candidates=0,
                bonus_signals=BonusSignals(degraded_modes=["hipporag_no_seed_match"]),
            )

        reset_vec = [0.0] * len(self._node_labels)
        w_sum = sum(seed_weights.values())
        for n_i, w_val in seed_weights.items():
            reset_vec[n_i] = w_val / w_sum

        ppr_scores = self._graph.personalized_pagerank(
            directed=False,
            damping=damping,
            reset=reset_vec,
            weights="weight" if "weight" in self._graph.es.attributes() else None,
        )

        ranked_passages: list[tuple[float, str, int]] = []
        for i, cid_n, tier_min in self._passage_nodes:
            if tier_min > canon_max_tier:
                continue
            sc = ppr_scores[i]
            if sc <= 1e-6:
                continue
            ranked_passages.append((float(sc), cid_n, tier_min))

        ranked_passages.sort(key=lambda x: (-x[0], x[2]))
        clean_works = [str(w).strip() for w in (works or []) if str(w).strip()]
        allowed_works_set = set(clean_works)
        cand_cap = max(limit * 60, 500) if clean_works else limit
        cand_passages = ranked_passages[:cand_cap]
        cand_cids = [cid_n for _, cid_n, _ in cand_passages]

        chunk_meta_db: dict[str, tuple[Any, ...]] = {}
        with open_sqlite_readonly(self.index_p1_db_path) as iconn:
            tag_registry = self._p1.get_tag_registry(iconn)
            if cand_cids:
                ph = ",".join("?" for _ in cand_cids)
                params_q: list[Any] = list(cand_cids)
                work_clause = ""
                if clean_works:
                    w_ph = ",".join("?" for _ in clean_works)
                    work_clause = (
                        f" AND json_extract(facets_json, '$.\"core.work\"') IN ({w_ph})"
                    )
                    params_q.extend(clean_works)
                for row in iconn.execute(
                    f"""
                    SELECT chunk_id, doc_id, section_id, start_record_id, end_record_id,
                           canon_tier, status, raw_hash, raw_text, facets_json
                    FROM chunks WHERE chunk_id IN ({ph}) AND index_in_rag = 1{work_clause}
                    """,
                    params_q,
                ).fetchall():
                    chunk_meta_db[str(row[0])] = row

        payload_hits: list[PayloadHit] = []
        used_tokens = 0
        collected_paths: list[str] = []
        seen_paths: set[str] = set()
        for sc, cid, _tier_min in cand_passages:
            if len(payload_hits) >= limit:
                break
            db_row = chunk_meta_db.get(cid)
            if not db_row:
                continue
            facets = json.loads(db_row[9] or "{}")
            wk_val = str(facets.get("core.work") or "")
            if allowed_works_set and wk_val not in allowed_works_set:
                continue
            title_cn = str(facets.get("core.title_cn") or db_row[1])
            sec_title = str(facets.get("core.section_title_cn") or db_row[2])
            meta_tokens = estimate_tokens(f"{cid} {title_cn} {sec_title}") + 12
            remaining = max_tokens - used_tokens - meta_tokens
            if remaining <= 40 and payload_hits:
                break
            bounded, was_trunc = truncate_to_token_budget(str(db_row[8]), max(40, remaining))
            hit_tokens = meta_tokens + estimate_tokens(bounded)
            if payload_hits and used_tokens + hit_tokens > max_tokens:
                break

            triples = self._triples_by_cid.get(cid, [])
            if triples:
                facets["lore.graph_triples"] = [f"{s} -[{p}]-> {o}" for s, p, o in triples[:5]]
                hit_paths = self._extract_bridging_paths(
                    seed_norms=seed_norms,
                    passage_triples=triples,
                    max_paths=2,
                )
                if hit_paths:
                    facets["lore.graph_paths"] = hit_paths
                    for hp in hit_paths:
                        if hp not in seen_paths and len(collected_paths) < max_graph_paths:
                            seen_paths.add(hp)
                            collected_paths.append(hp)

            payload_hits.append(
                PayloadHit(
                    chunk_id=cid,
                    doc_id=str(db_row[1]),
                    section_id=str(db_row[2]),
                    start_record_id=str(db_row[3]),
                    end_record_id=str(db_row[4]),
                    work=str(facets.get("core.work") or ""),
                    doc_type=str(facets.get("core.doc_type") or ""),
                    canon_tier=int(db_row[5]),
                    status=str(db_row[6]),
                    title_cn=title_cn,
                    section_title_cn=sec_title,
                    text=bounded,
                    score=round(sc, 6),
                    entity_ids=list(facets.get("lore.entity_ids") or []),
                    cg_refs=list(facets.get("lore.cg_refs") or []),
                    truncated=was_trunc,
                    raw_hash=str(db_row[7] or ""),
                    facets=facets,
                    reflected_tags=self._p1.reflect_tags(facets, tag_registry),
                )
            )
            used_tokens += hit_tokens

        return SearchEnvelope(
            query=query,
            canon_max_tier=canon_max_tier,
            used_tokens=used_tokens,
            max_tokens=max_tokens,
            total_candidates=len(ranked_passages),
            payload=payload_hits,
            bonus_signals=BonusSignals(
                query_expansions=sorted(target_eids)[:16],
                graph_paths=collected_paths[:max_graph_paths],
            ),
        )
