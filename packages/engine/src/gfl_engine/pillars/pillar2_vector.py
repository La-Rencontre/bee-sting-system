"""支柱二：嵌入式 LanceDB 三视角混合向量检索（支持意图权重与可选依赖懒加载降级）。"""

from __future__ import annotations

import importlib.util
import json
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal

from gfl_engine.envelope import (
    BonusSignals,
    PayloadHit,
    SearchEnvelope,
    estimate_tokens,
    truncate_to_token_budget,
)
from gfl_engine.pillars.script_index import PillarOneEngine
from gfl_engine.sqlite_uri import open_sqlite_readonly

INTENT_VIEW_WEIGHTS: dict[str, tuple[float, float, float]] = {
    "auto": (0.60, 0.40, 0.00),
    "factual_detail": (0.75, 0.25, 0.00),
    "macro_summary": (0.35, 0.65, 0.00),
    "entity_relation": (0.50, 0.35, 0.15),
    "cross_lingual": (0.60, 0.40, 0.00),
}


def _load_lancedb() -> Any | None:
    try:
        import lancedb

        return lancedb
    except ImportError:
        return None


def _load_numpy() -> Any | None:
    try:
        import numpy as np

        return np
    except ImportError:
        return None


def resolve_view_weights(
    query_intent: str = "auto",
    view_weights: tuple[float, float, float] | None = None,
) -> tuple[float, float, float]:
    """根据查询意图或显式权重返回归一化后的 (text, summary, meta) 三视角权重。"""
    raw = view_weights or INTENT_VIEW_WEIGHTS.get(query_intent, INTENT_VIEW_WEIGHTS["auto"])
    total = float(raw[0] + raw[1] + raw[2])
    if total <= 0.0:
        return INTENT_VIEW_WEIGHTS["auto"]
    return (round(raw[0] / total, 4), round(raw[1] / total, 4), round(raw[2] / total, 4))


class PillarTwoVectorEngine:
    """只读 LanceDB 三视角向量检索引擎（缺少 lancedb/numpy 时优雅降级零崩溃）。"""

    def __init__(
        self,
        *,
        lancedb_dir: Path,
        index_p1_db_path: Path,
        ledger_db_path: Path,
        p1_helper: PillarOneEngine | None = None,
        space_id: str = "official_canon",
    ) -> None:
        self.lancedb_dir = lancedb_dir
        self.index_p1_db_path = index_p1_db_path
        self.ledger_db_path = ledger_db_path
        self.space_id = space_id
        self._db: Any = None
        self._tbl: Any = None
        self._tree_tbl: Any = None
        self._has_tree_nodes_cache: bool | None = None
        self._lance_sig: tuple[tuple[bool, int, int], tuple[bool, int, int]] | None = None
        self._p1_helper: PillarOneEngine | None = p1_helper
        self._search_pool = ThreadPoolExecutor(max_workers=4)
        self._lance_lock = threading.Lock()

    @staticmethod
    def dependency_available() -> bool:
        if _load_lancedb.__module__ != __name__ or _load_numpy.__module__ != __name__:
            return _load_lancedb() is not None and _load_numpy() is not None
        return (
            importlib.util.find_spec("lancedb") is not None
            and importlib.util.find_spec("numpy") is not None
        )

    @staticmethod
    def _dir_versions_sig(tbl_dir: Path) -> tuple[bool, int, int]:
        if not tbl_dir.exists():
            return (False, 0, 0)
        ver_dir = tbl_dir / "_versions"
        if not ver_dir.exists():
            return (True, 0, 0)
        count = 0
        max_mtime = 0
        for p in ver_dir.iterdir():
            count += 1
            st_m = p.stat().st_mtime_ns
            if st_m > max_mtime:
                max_mtime = st_m
        return (True, count, max_mtime)

    def _lance_signature(self) -> tuple[tuple[bool, int, int], tuple[bool, int, int]]:
        return (
            self._dir_versions_sig(self.lancedb_dir / "chunks.lance"),
            self._dir_versions_sig(self.lancedb_dir / "tree_nodes.lance"),
        )

    def _refresh_if_stale(self) -> None:
        sig = self._lance_signature()
        if self._lance_sig is not None and self._lance_sig != sig:
            self._db = None
            self._tbl = None
            self._tree_tbl = None
            self._has_tree_nodes_cache = None
        self._lance_sig = sig

    def _get_db(self) -> Any:
        with self._lance_lock:
            self._refresh_if_stale()
            if self._db is None:
                lancedb = _load_lancedb()
                if lancedb is None:
                    raise ImportError("缺少可选依赖 lancedb")
                self._db = lancedb.connect(str(self.lancedb_dir))
            return self._db

    def _get_table(self) -> Any:
        with self._lance_lock:
            self._refresh_if_stale()
            if self._tbl is None:
                self._tbl = self._get_db_unlocked().open_table("chunks")
            return self._tbl

    def _get_db_unlocked(self) -> Any:
        self._refresh_if_stale()
        if self._db is None:
            lancedb = _load_lancedb()
            if lancedb is None:
                raise ImportError("缺少可选依赖 lancedb")
            self._db = lancedb.connect(str(self.lancedb_dir))
        return self._db

    def has_tree_nodes(self) -> bool:
        """懒加载检测 vectors.lance 是否包含 tree_nodes 表（缺失时平滑回退 False）。"""
        with self._lance_lock:
            self._refresh_if_stale()
            if self._has_tree_nodes_cache is not None:
                return self._has_tree_nodes_cache
            if not (
                self.dependency_available()
                and self.lancedb_dir.exists()
                and (self.lancedb_dir / "chunks.lance").exists()
            ):
                self._has_tree_nodes_cache = False
                return False
            try:
                self._tree_tbl = self._get_db_unlocked().open_table("tree_nodes")
                self._has_tree_nodes_cache = True
            except Exception:
                self._tree_tbl = None
                self._has_tree_nodes_cache = False
            return self._has_tree_nodes_cache

    def _get_p1_helper(self) -> PillarOneEngine:
        if self._p1_helper is None:
            self._p1_helper = PillarOneEngine(
                ledger_db_path=self.ledger_db_path,
                index_p1_db_path=self.index_p1_db_path,
            )
        return self._p1_helper

    def warmup(self) -> None:
        """预热 LanceDB 句柄（含可选 tree_nodes 检测）与标签注册表。"""
        if self.is_ready():
            self._get_table()
            self.has_tree_nodes()
        self._get_p1_helper()

    def is_ready(self) -> bool:
        self._refresh_if_stale()
        return (
            self.dependency_available()
            and self.lancedb_dir.exists()
            and (self.lancedb_dir / "chunks.lance").exists()
        )

    def search_tree_nodes(
        self,
        query_vec: Any,
        *,
        works: list[str] | None = None,
        canon_max_tier: int = 30,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """在 tree_nodes 表按章节级摘要向量检索并去重返回 section 元数据（无表时返回空列表）。"""
        np = _load_numpy()
        if np is None or not self.has_tree_nodes() or self._tree_tbl is None:
            return []

        q = np.asarray(query_vec, dtype=np.float32)
        if np.isnan(q).any() or np.isinf(q).any():
            raise ValueError("查询向量包含 NaN/Inf")
        q_norm = float(np.linalg.norm(q))
        if q_norm > 0.0:
            q = q / q_norm

        schema_names = set(getattr(self._tree_tbl.schema, "names", []))
        vec_col = next((c for c in ("summary_vec", "vector", "text_vec") if c in schema_names), "")
        if not vec_col:
            return []

        clean_works = [str(w).strip() for w in (works or []) if str(w).strip()]
        where_parts: list[str] = []
        if "canon_tier" in schema_names:
            where_parts.append(f"canon_tier <= {int(canon_max_tier)}")
        if "status" in schema_names:
            where_parts.append("status = 'active'")
        if clean_works and "work" in schema_names:
            quoted_w = ", ".join("'" + w.replace("'", "''") + "'" for w in clean_works)
            where_parts.append(f"work IN ({quoted_w})")

        meta_cols = [
            c
            for c in (
                "section_id",
                "doc_id",
                "work",
                "doc_type",
                "title_cn",
                "section_title_cn",
                "summary_cn",
                "story_year_min",
                "story_year_max",
                "canon_tier",
            )
            if c in schema_names
        ]
        sel_cols = [*meta_cols, vec_col, "_distance"]
        row_limit = max(limit * 4, 24) if works else max(limit * 2, limit)
        qb = self._tree_tbl.search(q, vector_column_name=vec_col)
        if where_parts:
            qb = qb.where(" AND ".join(where_parts), prefilter=True)
        arrow_tbl = qb.select(sel_cols).limit(row_limit).to_arrow()
        if arrow_tbl.num_rows == 0:
            return []

        cols_d = {cname: arrow_tbl.column(cname).to_pylist() for cname in meta_cols}
        vec_arr = arrow_tbl.column(vec_col).combine_chunks()
        list_size = vec_arr.type.list_size
        v_mat = vec_arr.values.to_numpy(zero_copy_only=False).astype(np.float32, copy=False)
        v_mat = v_mat.reshape(arrow_tbl.num_rows, list_size)
        if np.isnan(v_mat).any():
            raise ValueError("tree_nodes 向量含 NaN")
        scores = (v_mat @ q).tolist()

        def _opt_int(v: Any) -> int | None:
            if v is None or v == "":
                return None
            try:
                return int(v)
            except (TypeError, ValueError):
                return None

        best_by_sec: dict[str, dict[str, Any]] = {}
        for idx_r, sc in enumerate(scores):
            sid = str(cols_d.get("section_id", [""] * arrow_tbl.num_rows)[idx_r] or "")
            if not sid:
                continue
            wk = str(cols_d.get("work", [""] * arrow_tbl.num_rows)[idx_r] or "")
            if clean_works and wk not in clean_works:
                continue
            ct_raw = cols_d.get("canon_tier", [30] * arrow_tbl.num_rows)[idx_r]
            ct = int(ct_raw) if ct_raw is not None else 30
            item = {
                "section_id": sid,
                "doc_id": str(cols_d.get("doc_id", [""] * arrow_tbl.num_rows)[idx_r] or ""),
                "work": wk,
                "doc_type": str(cols_d.get("doc_type", [""] * arrow_tbl.num_rows)[idx_r] or ""),
                "title_cn": str(cols_d.get("title_cn", [""] * arrow_tbl.num_rows)[idx_r] or ""),
                "section_title_cn": str(
                    cols_d.get("section_title_cn", [""] * arrow_tbl.num_rows)[idx_r] or ""
                ),
                "summary_cn": str(cols_d.get("summary_cn", [""] * arrow_tbl.num_rows)[idx_r] or ""),
                "story_year_min": _opt_int(
                    cols_d.get("story_year_min", [None] * arrow_tbl.num_rows)[idx_r]
                ),
                "story_year_max": _opt_int(
                    cols_d.get("story_year_max", [None] * arrow_tbl.num_rows)[idx_r]
                ),
                "canon_tier": ct,
                "score": float(sc),
            }
            prev = best_by_sec.get(sid)
            if prev is None or item["score"] > prev["score"]:
                best_by_sec[sid] = item

        ordered = sorted(best_by_sec.values(), key=lambda x: (-x["score"], x["canon_tier"]))
        return ordered[:limit]

    def search_chunks_in_section(
        self,
        query_vec: Any,
        *,
        section_id: str,
        canon_max_tier: int = 30,
        limit: int = 6,
    ) -> list[PayloadHit]:
        """在指定 section_id 内按 text_vec 召回精细切片（用于 brief_lore 章内定点台词精选）。"""
        np = _load_numpy()
        if np is None or not self.is_ready() or not section_id:
            return []
        q = np.asarray(query_vec, dtype=np.float32)
        if np.isnan(q).any() or np.isinf(q).any():
            return []
        q_norm = float(np.linalg.norm(q))
        if q_norm > 0.0:
            q = q / q_norm

        tbl = self._get_table()
        safe_sid = section_id.replace("'", "''")
        where_expr = (
            f"index_in_rag = 1 AND canon_tier <= {int(canon_max_tier)} "
            f"AND status = 'active' AND section_id = '{safe_sid}'"
        )
        select_cols = [
            "chunk_id",
            "doc_id",
            "section_id",
            "start_record_id",
            "end_record_id",
            "canon_tier",
            "status",
            "raw_hash",
            "facets_json",
            "text_vec",
            "_distance",
        ]
        arrow_tbl = (
            tbl.search(q, vector_column_name="text_vec")
            .where(where_expr, prefilter=True)
            .select(select_cols)
            .limit(max(limit, 4))
            .to_arrow()
        )
        if arrow_tbl.num_rows == 0:
            return []
        cols_d = {name: arrow_tbl.column(name).to_pylist() for name in select_cols[:-2]}
        vec_arr = arrow_tbl.column("text_vec").combine_chunks()
        list_size = vec_arr.type.list_size
        v_mat = vec_arr.values.to_numpy(zero_copy_only=False).astype(np.float32, copy=False)
        v_mat = v_mat.reshape(arrow_tbl.num_rows, list_size)
        scores = (v_mat @ q).tolist()

        cids = [str(c) for c in cols_d["chunk_id"]]
        raw_texts: dict[str, str] = {}
        with open_sqlite_readonly(self.index_p1_db_path) as iconn:
            ph = ",".join("?" for _ in cids)
            for cid, r_txt in iconn.execute(
                f"SELECT chunk_id, raw_text FROM chunks WHERE chunk_id IN ({ph})",
                cids,
            ).fetchall():
                raw_texts[str(cid)] = str(r_txt or "")

        out: list[PayloadHit] = []
        order = sorted(range(arrow_tbl.num_rows), key=lambda i: -scores[i])[:limit]
        for idx_r in order:
            cid = str(cols_d["chunk_id"][idx_r])
            try:
                facets = json.loads(cols_d["facets_json"][idx_r] or "{}")
            except json.JSONDecodeError:
                facets = {}
            out.append(
                PayloadHit(
                    chunk_id=cid,
                    doc_id=str(cols_d["doc_id"][idx_r]),
                    section_id=str(cols_d["section_id"][idx_r]),
                    start_record_id=str(cols_d["start_record_id"][idx_r]),
                    end_record_id=str(cols_d["end_record_id"][idx_r]),
                    space_id=self.space_id,
                    work=str(facets.get("core.work") or "unknown"),
                    doc_type=str(facets.get("core.doc_type") or "story"),
                    canon_tier=int(cols_d["canon_tier"][idx_r]),
                    status=str(cols_d["status"][idx_r]),
                    title_cn=str(facets.get("core.title_cn") or cols_d["doc_id"][idx_r]),
                    section_title_cn=str(
                        facets.get("core.section_title_cn") or cols_d["section_id"][idx_r]
                    ),
                    text=raw_texts.get(cid, ""),
                    score=round(float(scores[idx_r]), 4),
                    entity_ids=list(facets.get("lore.entity_ids") or []),
                    cg_refs=list(facets.get("lore.cg_refs") or []),
                    raw_hash=str(cols_d["raw_hash"][idx_r] or ""),
                    facets=facets,
                )
            )
        return out

    def search_chunks_in_sections(
        self,
        query_vec: Any,
        *,
        section_ids: list[str],
        canon_max_tier: int = 30,
        per_section_limit: int = 6,
    ) -> dict[str, list[PayloadHit]]:
        """批量在多个 section_id 内单次扫表检索 text_vec 并按章分组返回 Top 切片。"""
        np = _load_numpy()
        uniq_sids = list(dict.fromkeys(str(s).strip() for s in section_ids if str(s).strip()))
        if np is None or not self.is_ready() or not uniq_sids:
            return {}
        q = np.asarray(query_vec, dtype=np.float32)
        if np.isnan(q).any() or np.isinf(q).any():
            return {}
        q_norm = float(np.linalg.norm(q))
        if q_norm > 0.0:
            q = q / q_norm

        tbl = self._get_table()
        quoted = ", ".join("'" + sid.replace("'", "''") + "'" for sid in uniq_sids)
        where_expr = (
            f"index_in_rag = 1 AND canon_tier <= {int(canon_max_tier)} "
            f"AND status = 'active' AND section_id IN ({quoted})"
        )
        select_cols = [
            "chunk_id",
            "doc_id",
            "section_id",
            "start_record_id",
            "end_record_id",
            "canon_tier",
            "status",
            "raw_hash",
            "facets_json",
            "text_vec",
            "_distance",
        ]
        batch_limit = max(len(uniq_sids) * max(1, int(per_section_limit)) * 4, 48)
        arrow_tbl = (
            tbl.search(q, vector_column_name="text_vec")
            .where(where_expr, prefilter=True)
            .select(select_cols)
            .limit(batch_limit)
            .to_arrow()
        )
        if arrow_tbl.num_rows == 0:
            return {}

        cols_d = {name: arrow_tbl.column(name).to_pylist() for name in select_cols[:-2]}
        vec_arr = arrow_tbl.column("text_vec").combine_chunks()
        list_size = vec_arr.type.list_size
        v_mat = vec_arr.values.to_numpy(zero_copy_only=False).astype(np.float32, copy=False)
        v_mat = v_mat.reshape(arrow_tbl.num_rows, list_size)
        scores = (v_mat @ q).tolist()

        by_sec_idx: dict[str, list[tuple[float, int]]] = defaultdict(list)
        for idx_r in range(arrow_tbl.num_rows):
            sid = str(cols_d["section_id"][idx_r] or "")
            if sid:
                by_sec_idx[sid].append((float(scores[idx_r]), idx_r))

        picked_indices: dict[str, list[int]] = {}
        wanted_cids: list[str] = []
        for sid in uniq_sids:
            items = by_sec_idx.get(sid)
            if not items:
                continue
            items.sort(key=lambda x: -x[0])
            top_idxs = [idx_r for _sc, idx_r in items[:per_section_limit]]
            picked_indices[sid] = top_idxs
            for idx_r in top_idxs:
                wanted_cids.append(str(cols_d["chunk_id"][idx_r]))

        if not wanted_cids:
            return {}

        raw_texts: dict[str, str] = {}
        with open_sqlite_readonly(self.index_p1_db_path) as iconn:
            ph = ",".join("?" for _ in wanted_cids)
            for cid, r_txt in iconn.execute(
                f"SELECT chunk_id, raw_text FROM chunks WHERE chunk_id IN ({ph})",
                wanted_cids,
            ).fetchall():
                raw_texts[str(cid)] = str(r_txt or "")

        out: dict[str, list[PayloadHit]] = {}
        for sid, idxs in picked_indices.items():
            sec_hits: list[PayloadHit] = []
            for idx_r in idxs:
                cid = str(cols_d["chunk_id"][idx_r])
                try:
                    facets = json.loads(cols_d["facets_json"][idx_r] or "{}")
                except json.JSONDecodeError:
                    facets = {}
                sec_hits.append(
                    PayloadHit(
                        chunk_id=cid,
                        doc_id=str(cols_d["doc_id"][idx_r]),
                        section_id=sid,
                        start_record_id=str(cols_d["start_record_id"][idx_r]),
                        end_record_id=str(cols_d["end_record_id"][idx_r]),
                        space_id=self.space_id,
                        work=str(facets.get("core.work") or "unknown"),
                        doc_type=str(facets.get("core.doc_type") or "story"),
                        canon_tier=int(cols_d["canon_tier"][idx_r]),
                        status=str(cols_d["status"][idx_r]),
                        title_cn=str(facets.get("core.title_cn") or cols_d["doc_id"][idx_r]),
                        section_title_cn=str(facets.get("core.section_title_cn") or sid),
                        text=raw_texts.get(cid, ""),
                        score=round(float(scores[idx_r]), 4),
                        entity_ids=list(facets.get("lore.entity_ids") or []),
                        cg_refs=list(facets.get("lore.cg_refs") or []),
                        raw_hash=str(cols_d["raw_hash"][idx_r] or ""),
                        facets=facets,
                    )
                )
            out[sid] = sec_hits
        return out

    def search_vector(
        self,
        query: str,
        query_vec: Any,
        *,
        works: list[str] | None = None,
        canon_max_tier: int = 30,
        query_intent: str = "auto",
        view_weights: tuple[float, float, float] | None = None,
        limit: int = 8,
        max_tokens: int = 4000,
    ) -> SearchEnvelope:
        """在遵守 canon_tier 与 status='active' 硬过滤前提下执行意图自适应三视角余弦融合检索。"""
        np = _load_numpy()
        if not self.dependency_available() or np is None:
            return SearchEnvelope(
                query=query,
                canon_max_tier=canon_max_tier,
                used_tokens=0,
                max_tokens=max_tokens,
                total_candidates=0,
                payload=[],
                bonus_signals=BonusSignals(degraded_modes=["pillar2_dependency_unavailable"]),
            )

        q = np.asarray(query_vec, dtype=np.float32)
        if np.isnan(q).any() or np.isinf(q).any():
            raise ValueError("查询向量包含 NaN/Inf")
        q_norm = float(np.linalg.norm(q))
        if q_norm > 0.0:
            q = q / q_norm

        if not self.is_ready():
            return SearchEnvelope(
                query=query,
                canon_max_tier=canon_max_tier,
                used_tokens=0,
                max_tokens=max_tokens,
                total_candidates=0,
                payload=[],
                bonus_signals=BonusSignals(degraded_modes=["lancedb_not_ready"]),
            )

        clean_works = [str(w).strip() for w in (works or []) if str(w).strip()]
        w_text, w_sum, w_meta = resolve_view_weights(query_intent, view_weights)
        tbl = self._get_table()
        where_expr = (
            f"index_in_rag = 1 AND canon_tier <= {int(canon_max_tier)} AND status = 'active'"
        )

        cand_limit = max(limit * 16, 128) if clean_works else max(limit * 4, 32)
        select_cols = [
            "chunk_id",
            "doc_id",
            "section_id",
            "start_record_id",
            "end_record_id",
            "canon_tier",
            "status",
            "raw_hash",
            "facets_json",
            "text_vec",
            "summary_vec",
            "meta_vec",
            "_distance",
        ]

        def _arrow_rows(
            col_name: str, row_limit: int = cand_limit, custom_where: str | None = None
        ) -> list[dict[str, Any]]:
            arrow_tbl = (
                tbl.search(q, vector_column_name=col_name)
                .where(custom_where or where_expr, prefilter=True)
                .select(select_cols)
                .limit(row_limit)
                .to_arrow()
            )
            if arrow_tbl.num_rows == 0:
                return []
            cols_d = {name: arrow_tbl.column(name).to_pylist() for name in select_cols[:-4]}
            # 直接通过 Arrow 底层 Buffer 零 Python 循环切片三视角矩阵
            vecs: dict[str, Any] = {}
            for vcol in ("text_vec", "summary_vec", "meta_vec"):
                arr = arrow_tbl.column(vcol).combine_chunks()
                list_size = arr.type.list_size
                flat_np = arr.values.to_numpy(zero_copy_only=False).astype(np.float32, copy=False)
                vecs[vcol] = flat_np.reshape(arrow_tbl.num_rows, list_size)
            out_list: list[dict[str, Any]] = []
            for idx_r in range(arrow_tbl.num_rows):
                rec = {cname: cols_d[cname][idx_r] for cname in cols_d}
                rec["text_vec"] = vecs["text_vec"][idx_r]
                rec["summary_vec"] = vecs["summary_vec"][idx_r]
                rec["meta_vec"] = vecs["meta_vec"][idx_r]
                out_list.append(rec)
            return out_list

        def _track_a_topdown() -> list[dict[str, Any]]:
            tree_hits = self.search_tree_nodes(
                q, works=works, canon_max_tier=canon_max_tier, limit=6
            )
            sec_ids = [str(r["section_id"]) for r in tree_hits if r.get("section_id")]
            if not sec_ids:
                return []
            quoted = ", ".join("'" + s.replace("'", "''") + "'" for s in sec_ids)
            sec_where = f"{where_expr} AND section_id IN ({quoted})"
            leaf_rows = _arrow_rows(
                "text_vec", row_limit=max(len(sec_ids) * 4, 16), custom_where=sec_where
            )
            by_sec_a: dict[str, list[tuple[float, dict[str, Any]]]] = defaultdict(list)
            for lr in leaf_rows:
                tv = np.asarray(lr["text_vec"], dtype=np.float32)
                t_sim = float(tv @ q) if not np.isnan(tv).any() else -1.0
                by_sec_a[str(lr["section_id"])].append((t_sim, lr))
            picked: list[dict[str, Any]] = []
            for sid in sec_ids:
                items = by_sec_a.get(sid)
                if items:
                    items.sort(key=lambda x: -x[0])
                    picked.extend(item[1] for item in items[:2])
            return picked

        # T1: 解除单视角短路 —— 只要 w_sum > 0 必并发检索 summary_vec；w_meta > 0 一并加入 meta_vec
        # WO-12-Phase2B T1: 若存在 tree_nodes，则 Track A（父子定位）与 Track B（全局扁平）并行
        active_cols: list[str] = ["text_vec"]
        if w_sum > 0.0:
            active_cols.append("summary_vec")
        if w_meta > 0.0:
            active_cols.append("meta_vec")

        use_dual_track = self.has_tree_nodes()
        if use_dual_track or len(active_cols) > 1:
            futs = {col: self._search_pool.submit(_arrow_rows, col) for col in active_cols}
            track_a_fut = self._search_pool.submit(_track_a_topdown) if use_dual_track else None
            rows_by_col = {col: fut.result() for col, fut in futs.items()}
            track_a_rows = track_a_fut.result() if track_a_fut is not None else []
        else:
            rows_by_col = {"text_vec": _arrow_rows("text_vec")}
            track_a_rows = []

        # T1: 对 summary_vec 召回按 section_id 分组，单章最多保留 2 条且优先保留 text_vec @ q 最高者
        sum_rows = rows_by_col.get("summary_vec") or []
        if sum_rows:
            by_sec: dict[str, list[tuple[float, dict[str, Any]]]] = defaultdict(list)
            for r in sum_rows:
                tv = np.asarray(r["text_vec"], dtype=np.float32)
                t_sim = float(tv @ q) if not np.isnan(tv).any() else -1.0
                by_sec[str(r["section_id"])].append((t_sim, r))
            capped_sum_rows: list[dict[str, Any]] = []
            for sec_items in by_sec.values():
                sec_items.sort(key=lambda x: -x[0])
                capped_sum_rows.extend(item[1] for item in sec_items[:2])
            rows_by_col["summary_vec"] = capped_sum_rows

        by_cid: dict[str, dict[str, Any]] = {}
        for r in track_a_rows:
            by_cid.setdefault(str(r["chunk_id"]), r)
        for col in active_cols:
            for r in rows_by_col.get(col) or []:
                by_cid.setdefault(str(r["chunk_id"]), r)

        merged_rows = list(by_cid.values())
        if not merged_rows:
            return SearchEnvelope(
                query=query,
                canon_max_tier=canon_max_tier,
                used_tokens=0,
                max_tokens=max_tokens,
                total_candidates=0,
            )

        filtered_rows: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for row in merged_rows:
            try:
                facets = json.loads(row.get("facets_json") or "{}")
            except json.JSONDecodeError:
                facets = {}
            if clean_works and str(facets.get("core.work") or "") not in clean_works:
                continue
            filtered_rows.append((row, facets))

        if not filtered_rows:
            return SearchEnvelope(
                query=query,
                canon_max_tier=canon_max_tier,
                used_tokens=0,
                max_tokens=max_tokens,
                total_candidates=0,
            )

        # 向量化批量点积（直接堆叠 Arrow 切片矩阵，消除多余浮点拆箱）
        tv_mat = np.stack([r["text_vec"] for r, _ in filtered_rows]).astype(np.float32, copy=False)
        sv_mat = np.stack([r["summary_vec"] for r, _ in filtered_rows]).astype(
            np.float32, copy=False
        )
        mv_mat = np.stack([r["meta_vec"] for r, _ in filtered_rows]).astype(np.float32, copy=False)
        if np.isnan(tv_mat).any() or np.isnan(sv_mat).any() or np.isnan(mv_mat).any():
            raise ValueError("LanceDB 切片向量含 NaN")

        batch_scores = w_text * (tv_mat @ q) + w_sum * (sv_mat @ q) + w_meta * (mv_mat @ q)
        scored: list[tuple[float, dict[str, Any], dict[str, Any]]] = [
            (float(sc), row, facets)
            for sc, (row, facets) in zip(batch_scores.tolist(), filtered_rows, strict=True)
        ]
        scored.sort(key=lambda x: (-x[0], int(x[1]["canon_tier"])))

        # T1: 最终输出软多样性保护 —— 除 limit <= 2 外，单章最多占 max(2, limit // 2) 槽位
        if limit > 2:
            sec_cap = max(2, limit // 2)
            sec_counts: dict[str, int] = {}
            diverse_scored: list[tuple[float, dict[str, Any], dict[str, Any]]] = []
            overflow_scored: list[tuple[float, dict[str, Any], dict[str, Any]]] = []
            for item in scored:
                sid = str(item[1]["section_id"])
                if sec_counts.get(sid, 0) < sec_cap:
                    diverse_scored.append(item)
                    sec_counts[sid] = sec_counts.get(sid, 0) + 1
                else:
                    overflow_scored.append(item)
                if len(diverse_scored) >= limit:
                    break
            if len(diverse_scored) < limit:
                diverse_scored.extend(overflow_scored[: limit - len(diverse_scored)])
            selected_scored = diverse_scored[:limit]
        else:
            selected_scored = scored[:limit]

        p1_helper = self._get_p1_helper()
        raw_texts: dict[str, str] = {}
        cids = [str(x[1]["chunk_id"]) for x in selected_scored]
        with open_sqlite_readonly(self.index_p1_db_path) as iconn:
            tag_registry = p1_helper.get_tag_registry(iconn)
            if cids:
                ph = ",".join("?" for _ in cids)
                for cid, r_txt in iconn.execute(
                    f"SELECT chunk_id, raw_text FROM chunks WHERE chunk_id IN ({ph})",
                    cids,
                ).fetchall():
                    raw_texts[str(cid)] = str(r_txt)

        payload_hits: list[PayloadHit] = []
        used_tokens = 0
        for score, row, facets in selected_scored:
            cid = str(row["chunk_id"])
            raw_txt = raw_texts.get(cid, "")
            title_cn = str(facets.get("core.title_cn") or row["doc_id"])
            sec_title = str(facets.get("core.section_title_cn") or row["section_id"])
            meta_tokens = estimate_tokens(f"{cid} {title_cn} {sec_title}") + 12
            remaining = max_tokens - used_tokens - meta_tokens
            if remaining <= 40 and payload_hits:
                break
            bounded, was_trunc = truncate_to_token_budget(raw_txt, max(40, remaining))
            hit_tokens = meta_tokens + estimate_tokens(bounded)
            if payload_hits and used_tokens + hit_tokens > max_tokens:
                break

            payload_hits.append(
                PayloadHit(
                    chunk_id=cid,
                    doc_id=str(row["doc_id"]),
                    section_id=str(row["section_id"]),
                    start_record_id=str(row["start_record_id"]),
                    end_record_id=str(row["end_record_id"]),
                    space_id=self.space_id,
                    work=str(facets.get("core.work") or ""),
                    doc_type=str(facets.get("core.doc_type") or ""),
                    canon_tier=int(row["canon_tier"]),
                    status=str(row["status"]),
                    title_cn=title_cn,
                    section_title_cn=sec_title,
                    text=bounded,
                    score=round(score, 4),
                    entity_ids=list(facets.get("lore.entity_ids") or []),
                    cg_refs=list(facets.get("lore.cg_refs") or []),
                    truncated=was_trunc,
                    raw_hash=str(row.get("raw_hash") or ""),
                    facets=facets,
                    reflected_tags=p1_helper.reflect_tags(facets, tag_registry),
                )
            )
            used_tokens += hit_tokens

        return SearchEnvelope(
            query=query,
            canon_max_tier=canon_max_tier,
            used_tokens=used_tokens,
            max_tokens=max_tokens,
            total_candidates=len(scored),
            payload=payload_hits,
            bonus_signals=BonusSignals(),
        )

    def _resolve_seed_chunk(self, seed_record_id: str) -> tuple[str, str] | None:
        """将任意 chunk_id / start_record_id / 行级 record_id 鲁棒解析为 (chunk_id, doc_id)。"""
        rid = seed_record_id.strip()
        if not rid:
            return None
        with open_sqlite_readonly(self.index_p1_db_path) as iconn:
            row = iconn.execute(
                "SELECT chunk_id, doc_id FROM chunks WHERE chunk_id = ? LIMIT 1",
                (rid,),
            ).fetchone()
            if row:
                return (str(row[0]), str(row[1]))
            row = iconn.execute(
                "SELECT chunk_id, doc_id FROM chunks WHERE start_record_id = ? LIMIT 1",
                (rid,),
            ).fetchone()
            if row:
                return (str(row[0]), str(row[1]))

        # 回溯 ledger.db raw_units 定位 (doc_id, section_id, unit_order)，再反查所属切片
        with open_sqlite_readonly(self.ledger_db_path) as lconn:
            urow = lconn.execute(
                "SELECT doc_id, section_id, unit_order FROM raw_units WHERE record_id = ? LIMIT 1",
                (rid,),
            ).fetchone()
        if not urow:
            return None
        u_doc, u_sec, u_ord = str(urow[0]), str(urow[1]), int(urow[2])
        with open_sqlite_readonly(self.index_p1_db_path) as iconn:
            crow = iconn.execute(
                """
                SELECT chunk_id, doc_id FROM chunks
                WHERE doc_id = ? AND section_id = ?
                  AND start_unit_order <= ? AND end_unit_order >= ?
                ORDER BY chunk_order ASC
                LIMIT 1
                """,
                (u_doc, u_sec, u_ord, u_ord),
            ).fetchone()
            if crow:
                return (str(crow[0]), str(crow[1]))
        return None

    def _extract_seed_vector_with_reason(
        self,
        seed_record_id: str,
        *,
        vector_view: Literal["text", "summary", "blend"] = "text",
    ) -> tuple[tuple[str, str, Any] | None, str | None]:
        """定位 seed_record_id 并提取 L2 归一化视角向量，返回 ((chunk_id, doc_id, vec), err)。"""
        np = _load_numpy()
        if not self.dependency_available() or np is None:
            return None, "pillar2_dependency_unavailable"
        if not self.is_ready():
            return None, "lancedb_not_ready"

        resolved = self._resolve_seed_chunk(seed_record_id)
        if resolved is None:
            return None, "similar_seed_not_found"
        seed_chunk_id, seed_doc_id = resolved
        esc_cid = seed_chunk_id.replace("'", "''")

        tbl = self._get_table()
        seed_arrow = (
            tbl.search()
            .where(f"chunk_id = '{esc_cid}'")
            .select(["chunk_id", "doc_id", "text_vec", "summary_vec"])
            .limit(1)
            .to_arrow()
        )
        if seed_arrow.num_rows == 0:
            return None, "similar_seed_vector_missing"

        def _extract_1d(arrow_t: Any, col: str) -> Any:
            arr = arrow_t.column(col).combine_chunks()
            return arr.values.to_numpy(zero_copy_only=False).astype(np.float32, copy=False)

        seed_tvec = _extract_1d(seed_arrow, "text_vec")
        seed_svec = _extract_1d(seed_arrow, "summary_vec")
        if vector_view == "summary":
            q = seed_svec.copy()
        elif vector_view == "blend":
            q = 0.7 * seed_tvec + 0.3 * seed_svec
        else:
            q = seed_tvec.copy()

        q_norm = float(np.linalg.norm(q))
        if q_norm > 0.0:
            q = q / q_norm
        return (seed_chunk_id, seed_doc_id, q), None

    def extract_seed_vector(
        self,
        seed_record_id: str,
        *,
        vector_view: Literal["text", "summary", "blend"] = "text",
    ) -> tuple[str, str, Any] | None:
        """从本空间解析 seed_record_id 并提取视角向量；未命中或未就绪时返回 None。"""
        info, _err = self._extract_seed_vector_with_reason(seed_record_id, vector_view=vector_view)
        return info

    def search_by_seed_vector(
        self,
        seed_vec: Any,
        *,
        query_label: str = "",
        seed_chunk_id: str | None = None,
        seed_doc_id: str | None = None,
        vector_view: Literal["text", "summary", "blend"] = "text",
        exclude_same_doc: bool = True,
        works: list[str] | None = None,
        canon_max_tier: int = 30,
        limit: int = 8,
        max_tokens: int = 4000,
    ) -> SearchEnvelope:
        """用已有种子向量在本空间 chunks 表执行对称近邻搜索（支持跨空间向量跳跃）。"""
        np = _load_numpy()
        if not self.dependency_available() or np is None:
            return SearchEnvelope(
                query=query_label,
                canon_max_tier=canon_max_tier,
                used_tokens=0,
                max_tokens=max_tokens,
                total_candidates=0,
                payload=[],
                bonus_signals=BonusSignals(degraded_modes=["pillar2_dependency_unavailable"]),
            )
        if not self.is_ready():
            return SearchEnvelope(
                query=query_label,
                canon_max_tier=canon_max_tier,
                used_tokens=0,
                max_tokens=max_tokens,
                total_candidates=0,
                payload=[],
                bonus_signals=BonusSignals(degraded_modes=["lancedb_not_ready"]),
            )

        q = np.asarray(seed_vec, dtype=np.float32)
        if np.isnan(q).any() or np.isinf(q).any():
            raise ValueError("种子向量包含 NaN/Inf")
        q_norm = float(np.linalg.norm(q))
        if q_norm > 0.0:
            q = q / q_norm

        search_col = "summary_vec" if vector_view == "summary" else "text_vec"
        where_parts = [
            "index_in_rag = 1",
            f"canon_tier <= {int(canon_max_tier)}",
            "status = 'active'",
        ]
        if seed_chunk_id:
            esc_cid = seed_chunk_id.replace("'", "''")
            where_parts.append(f"chunk_id != '{esc_cid}'")
        if exclude_same_doc and seed_doc_id:
            esc_did = seed_doc_id.replace("'", "''")
            where_parts.append(f"doc_id != '{esc_did}'")
        where_expr = " AND ".join(where_parts)

        tbl = self._get_table()
        clean_works = [str(w).strip() for w in (works or []) if str(w).strip()]
        fetch_lim = max(limit * 16, 128) if clean_works else max(limit * 6, 48)
        select_cols = [
            "chunk_id",
            "doc_id",
            "section_id",
            "start_record_id",
            "end_record_id",
            "canon_tier",
            "status",
            "raw_hash",
            "facets_json",
            "text_vec",
            "summary_vec",
            "_distance",
        ]
        cand_arrow = (
            tbl.search(q, vector_column_name=search_col)
            .where(where_expr, prefilter=True)
            .select(select_cols)
            .limit(fetch_lim)
            .to_arrow()
        )
        if cand_arrow.num_rows == 0:
            return SearchEnvelope(
                query=query_label,
                canon_max_tier=canon_max_tier,
                used_tokens=0,
                max_tokens=max_tokens,
                total_candidates=0,
                payload=[],
                bonus_signals=BonusSignals(),
            )

        cols_d = {name: cand_arrow.column(name).to_pylist() for name in select_cols[:-3]}
        tv_arr = cand_arrow.column("text_vec").combine_chunks()
        tv_mat = (
            tv_arr.values.to_numpy(zero_copy_only=False)
            .astype(np.float32, copy=False)
            .reshape(cand_arrow.num_rows, tv_arr.type.list_size)
        )
        sv_arr = cand_arrow.column("summary_vec").combine_chunks()
        sv_mat = (
            sv_arr.values.to_numpy(zero_copy_only=False)
            .astype(np.float32, copy=False)
            .reshape(cand_arrow.num_rows, sv_arr.type.list_size)
        )

        filtered: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
        for idx_r in range(cand_arrow.num_rows):
            row = {cname: cols_d[cname][idx_r] for cname in cols_d}
            try:
                facets = json.loads(row.get("facets_json") or "{}")
            except json.JSONDecodeError:
                facets = {}
            if clean_works and str(facets.get("core.work") or "") not in clean_works:
                continue
            filtered.append((idx_r, row, facets))

        if not filtered:
            return SearchEnvelope(
                query=query_label,
                canon_max_tier=canon_max_tier,
                used_tokens=0,
                max_tokens=max_tokens,
                total_candidates=0,
                payload=[],
                bonus_signals=BonusSignals(),
            )

        f_idx = [x[0] for x in filtered]
        if vector_view == "summary":
            target_mat = sv_mat[f_idx]
        elif vector_view == "blend":
            raw_blend = 0.7 * tv_mat[f_idx] + 0.3 * sv_mat[f_idx]
            norms = np.linalg.norm(raw_blend, axis=1, keepdims=True)
            norms = np.where(norms > 0.0, norms, 1.0)
            target_mat = raw_blend / norms
        else:
            target_mat = tv_mat[f_idx]

        scores = (target_mat @ q).tolist()
        scored = [
            (float(sc), row, facets) for sc, (_, row, facets) in zip(scores, filtered, strict=True)
        ]
        scored.sort(key=lambda x: (-x[0], int(x[1]["canon_tier"])))

        # 跨文档多样性软上限：单个目标 doc_id 最多返回 2 条
        doc_counts: dict[str, int] = {}
        selected: list[tuple[float, dict[str, Any], dict[str, Any]]] = []
        for item in scored:
            did = str(item[1]["doc_id"])
            if doc_counts.get(did, 0) >= 2:
                continue
            selected.append(item)
            doc_counts[did] = doc_counts.get(did, 0) + 1
            if len(selected) >= limit:
                break

        p1_helper = self._get_p1_helper()
        raw_texts: dict[str, str] = {}
        cids = [str(x[1]["chunk_id"]) for x in selected]
        with open_sqlite_readonly(self.index_p1_db_path) as iconn:
            tag_registry = p1_helper.get_tag_registry(iconn)
            if cids:
                ph = ",".join("?" for _ in cids)
                for cid, r_txt in iconn.execute(
                    f"SELECT chunk_id, raw_text FROM chunks WHERE chunk_id IN ({ph})",
                    cids,
                ).fetchall():
                    raw_texts[str(cid)] = str(r_txt)

        payload_hits: list[PayloadHit] = []
        used_tokens = 0
        for score, row, facets in selected:
            cid = str(row["chunk_id"])
            raw_txt = raw_texts.get(cid, "")
            title_cn = str(facets.get("core.title_cn") or row["doc_id"])
            sec_title = str(facets.get("core.section_title_cn") or row["section_id"])
            meta_tokens = estimate_tokens(f"{cid} {title_cn} {sec_title}") + 12
            remaining = max_tokens - used_tokens - meta_tokens
            if remaining <= 40 and payload_hits:
                break
            bounded, was_trunc = truncate_to_token_budget(raw_txt, max(40, remaining))
            hit_tokens = meta_tokens + estimate_tokens(bounded)
            if payload_hits and used_tokens + hit_tokens > max_tokens:
                break
            payload_hits.append(
                PayloadHit(
                    chunk_id=cid,
                    doc_id=str(row["doc_id"]),
                    section_id=str(row["section_id"]),
                    start_record_id=str(row["start_record_id"]),
                    end_record_id=str(row["end_record_id"]),
                    space_id=self.space_id,
                    work=str(facets.get("core.work") or ""),
                    doc_type=str(facets.get("core.doc_type") or ""),
                    canon_tier=int(row["canon_tier"]),
                    status=str(row["status"]),
                    title_cn=title_cn,
                    section_title_cn=sec_title,
                    text=bounded,
                    score=round(score, 4),
                    entity_ids=list(facets.get("lore.entity_ids") or []),
                    cg_refs=list(facets.get("lore.cg_refs") or []),
                    truncated=was_trunc,
                    raw_hash=str(row.get("raw_hash") or ""),
                    facets=facets,
                    reflected_tags=p1_helper.reflect_tags(facets, tag_registry),
                )
            )
            used_tokens += hit_tokens

        return SearchEnvelope(
            query=query_label,
            canon_max_tier=canon_max_tier,
            used_tokens=used_tokens,
            max_tokens=max_tokens,
            total_candidates=len(scored),
            payload=payload_hits,
            bonus_signals=BonusSignals(),
        )

    def search_similar(
        self,
        seed_record_id: str,
        *,
        vector_view: Literal["text", "summary", "blend"] = "text",
        exclude_same_doc: bool = True,
        works: list[str] | None = None,
        canon_max_tier: int = 30,
        limit: int = 8,
        max_tokens: int = 4000,
    ) -> SearchEnvelope:
        """切片向量 -> 切片向量对称横向跳跃（零 Embedder HTTP 调用，跨文档流形共鸣检索）。"""
        seed_info, err = self._extract_seed_vector_with_reason(
            seed_record_id, vector_view=vector_view
        )
        if seed_info is None:
            return SearchEnvelope(
                query=seed_record_id,
                canon_max_tier=canon_max_tier,
                used_tokens=0,
                max_tokens=max_tokens,
                total_candidates=0,
                payload=[],
                bonus_signals=BonusSignals(degraded_modes=[err or "similar_seed_not_found"]),
            )
        seed_chunk_id, seed_doc_id, q = seed_info
        return self.search_by_seed_vector(
            q,
            query_label=seed_record_id,
            seed_chunk_id=seed_chunk_id,
            seed_doc_id=seed_doc_id,
            vector_view=vector_view,
            exclude_same_doc=exclude_same_doc,
            works=works,
            canon_max_tier=canon_max_tier,
            limit=limit,
            max_tokens=max_tokens,
        )
