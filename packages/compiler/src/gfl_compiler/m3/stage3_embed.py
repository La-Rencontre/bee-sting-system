"""Stage 3：纯云端 Colab Qwen/Qwen3-Embedding-4B (1024-dim FP16) 向量化与三轮静音重试链。"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import lancedb
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from gfl_compiler.db.sqlite_store import sha256_file, utc_now_iso
from gfl_compiler.m3.telemetry import BudgetGuard, LiveStatusBoard
from gfl_compiler.text_hygiene import is_rag_noise_fragment, normalize_cjk_ocr_spaces
from gfl_engine.ingest.hash_contract import (
    HASH_CONTRACT_VERSION,
    build_chunk_vector_texts,
    compute_graph_node_hash,
    compute_tree_node_hash,
    compute_unified_embed_hash,
)

DEFAULT_COLAB_BIN = (
    Path(os.environ.get("USERPROFILE", str(Path.home())))
    / ".local"
    / "share"
    / "google-colab-cli"
    / "Scripts"
    / "colab.exe"
)


def _run_colab(colab_bin: Path, colab_args: list[str], *, check: bool = True) -> int:
    cmd_display = " ".join([str(colab_bin), *colab_args])
    print(f"[colab-cli] {cmd_display}", flush=True)
    proc = subprocess.run([str(colab_bin), *colab_args], stdin=subprocess.DEVNULL, check=False)
    if check and proc.returncode != 0:
        raise RuntimeError(f"colab 命令退出码异常 ({proc.returncode}): {cmd_display}")
    return proc.returncode


def _load_entity_canon_names(repo_root: Path, index_path: Path) -> dict[str, str]:
    """从 ledger.db（或合成测试 index_p1.db）加载规范中文实体名并解析 merged_into_entity_id。"""
    candidates = [
        repo_root / "data" / "ledger.db",
        repo_root / "cartridges" / "official_canon" / "ledger.db",
        index_path,
    ]
    raw_names: dict[str, str] = {}
    redirects: dict[str, str] = {}
    for db_p in candidates:
        if not db_p.exists():
            continue
        conn = sqlite3.connect(f"file:{db_p.resolve().as_posix()}?mode=ro", uri=True)
        try:
            has_ent = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entities'"
                ).fetchone()
                is not None
            )
            if not has_ent:
                continue
            cols = {r[1] for r in conn.execute("PRAGMA table_info(entities)").fetchall()}
            if "merged_into_entity_id" in cols:
                rows = conn.execute(
                    "SELECT entity_id, canonical_name_cn, merged_into_entity_id FROM entities"
                ).fetchall()
            else:
                rows = [
                    (r[0], r[1], None)
                    for r in conn.execute(
                        "SELECT entity_id, canonical_name_cn FROM entities"
                    ).fetchall()
                ]
            for eid, cname, merged_to in rows:
                eid_s = str(eid)
                if cname:
                    raw_names[eid_s] = str(cname)
                if merged_to:
                    redirects[eid_s] = str(merged_to)
            if raw_names:
                break
        finally:
            conn.close()

    resolved: dict[str, str] = {}
    for eid in raw_names:
        cur = eid
        seen = {cur}
        while cur in redirects and redirects[cur] not in seen:
            cur = redirects[cur]
            seen.add(cur)
        resolved[eid] = raw_names.get(cur) or raw_names[eid]
    return resolved


def _load_doc_statuses(repo_root: Path) -> dict[str, str]:
    """从 ledger.db 读取文档 status（若不存在则返回空映射，调用方默认 'active'）。"""
    for db_p in (
        repo_root / "data" / "ledger.db",
        repo_root / "cartridges" / "official_canon" / "ledger.db",
    ):
        if not db_p.exists():
            continue
        conn = sqlite3.connect(f"file:{db_p.resolve().as_posix()}?mode=ro", uri=True)
        try:
            has_doc = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents'"
                ).fetchone()
                is not None
            )
            if not has_doc:
                continue
            return {
                str(did): str(st or "active")
                for did, st in conn.execute("SELECT doc_id, status FROM documents").fetchall()
            }
        finally:
            conn.close()
    return {}


def prepare_embed_bundle_with_stats(repo_root: Path) -> tuple[Path, int, int, dict[str, Any]]:
    """打包 index_p1 切片文本（保底 raw_hash 复用）、实体 meta、tree_nodes 与 HippoRAG 节点。"""
    index_path = repo_root / "data" / "derived" / "index_p1.db"
    enrich_path = repo_root / "data" / "enrichments" / "enrichments.db"
    nodes_parquet = repo_root / "cartridges" / "official_canon" / "hipporag" / "nodes.parquet"
    if not nodes_parquet.exists():
        alt_nodes = repo_root / "data" / "intermediate" / "hipporag" / "nodes.parquet"
        if alt_nodes.exists():
            nodes_parquet = alt_nodes
    work_tmp = repo_root / "data" / "intermediate" / "_m3_embed_prep"
    if work_tmp.exists():
        shutil.rmtree(work_tmp)
    work_tmp.mkdir(parents=True, exist_ok=True)

    # 1) 严格按原始 raw_hash 加载 Stage 1 产出的 context_prefix / summary_cn（严禁修改 raw_hash）
    enrich_by_hash: dict[str, tuple[str, str, str]] = {}
    sec_summaries_db: dict[str, str] = {}
    if enrich_path.exists():
        econn = sqlite3.connect(f"file:{enrich_path.resolve().as_posix()}?mode=ro", uri=True)
        try:
            for r_hash, p_raw, mid in econn.execute(
                "SELECT raw_hash, payload_json, model_id FROM llm_enrichments "
                "WHERE task_type = 'chunk_refine' ORDER BY updated_at ASC"
            ).fetchall():
                try:
                    p = json.loads(p_raw)
                    enrich_by_hash[str(r_hash)] = (
                        str(p.get("context_prefix") or ""),
                        str(p.get("summary_cn") or ""),
                        str(mid),
                    )
                except json.JSONDecodeError:
                    continue
            has_sds = (
                econn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='section_doc_summaries'"
                ).fetchone()
                is not None
            )
            if has_sds:
                for t_id, s_cn in econn.execute(
                    "SELECT target_id, summary_cn FROM section_doc_summaries "
                    "WHERE target_level = 'section'"
                ).fetchall():
                    if s_cn:
                        sec_summaries_db[str(t_id)] = str(s_cn)
        finally:
            econn.close()

    eid_to_name = _load_entity_canon_names(repo_root, index_path)
    doc_statuses = _load_doc_statuses(repo_root)

    iconn = sqlite3.connect(f"file:{index_path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        rows = iconn.execute(
            """
            SELECT chunk_id, doc_id, section_id, chunk_order, start_unit_order, end_unit_order,
                   start_record_id, end_record_id, space_id, raw_hash, canon_tier,
                   status, index_in_rag, raw_text, char_count, facets_json
            FROM chunks
            WHERE index_in_rag = 1
            ORDER BY doc_id, section_id, chunk_order
            """
        ).fetchall()

        # 2) 为 tree_nodes 章节级编码收集元数据、年份与聚合实体
        has_tree = (
            iconn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='book_tree_nodes'"
            ).fetchone()
            is not None
        )
        has_ce = (
            iconn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunk_entities'"
            ).fetchone()
            is not None
        )
        has_tl = (
            iconn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='doc_timeline_links'"
            ).fetchone()
            is not None
        )

        sec_rows: list[Any] = []
        doc_titles: dict[str, str] = {}
        doc_years: dict[str, tuple[int | None, int | None]] = {}
        sec_eids: dict[str, set[str]] = defaultdict(set)
        sec_facet_years: dict[str, tuple[int | None, int | None]] = {}
        if has_tree:
            sec_rows = iconn.execute(
                """
                SELECT section_id, doc_id, work, doc_type, title_cn, canon_tier, summary_cn
                FROM book_tree_nodes
                WHERE node_level = 'section'
                ORDER BY doc_id, node_order, section_id
                """
            ).fetchall()
            doc_titles = {
                str(did): str(tcn or "")
                for did, tcn in iconn.execute(
                    "SELECT doc_id, title_cn FROM book_tree_nodes WHERE node_level = 'doc'"
                ).fetchall()
            }
        if has_tl:
            for did_y, ymn, ymx in iconn.execute(
                "SELECT doc_id, MIN(start_year), MAX(end_year) "
                "FROM doc_timeline_links GROUP BY doc_id"
            ).fetchall():
                doc_years[str(did_y)] = (
                    int(ymn) if ymn is not None else None,
                    int(ymx) if ymx is not None else None,
                )
        if has_ce:
            for sid_e, eid_e in iconn.execute(
                "SELECT DISTINCT c.section_id, ce.entity_id "
                "FROM chunk_entities ce JOIN chunks c ON ce.chunk_id = c.chunk_id "
                "WHERE c.section_id != ''"
            ).fetchall():
                if eid_e:
                    sec_eids[str(sid_e)].add(str(eid_e))
    finally:
        iconn.close()

    non_codex_total = 0
    non_codex_hits = 0
    codex_synthesized = 0
    filtered_noise = 0
    sec_chunks_sum: dict[str, list[str]] = defaultdict(list)

    records: list[dict[str, Any]] = []
    for (
        cid,
        did,
        sid,
        c_ord,
        su,
        eu,
        s_rid,
        e_rid,
        sp_id,
        r_hash,
        tier,
        status,
        rag,
        raw_txt,
        c_len,
        f_raw,
    ) in rows:
        facets = json.loads(f_raw or "{}")
        doc_type = str(facets.get("core.doc_type") or "")
        work = str(facets.get("core.work") or "")
        title_cn = str(facets.get("core.title_cn") or "")
        sec_title = str(facets.get("core.section_title_cn") or "")
        ymn_f = facets.get("core.story_year_min")
        ymx_f = facets.get("core.story_year_max")
        if sid and str(sid) not in sec_facet_years and isinstance(ymn_f, int):
            sec_facet_years[str(sid)] = (ymn_f, ymx_f if isinstance(ymx_f, int) else None)
        for eid_l in facets.get("lore.entity_ids") or ():
            if eid_l and sid:
                sec_eids[str(sid)].add(str(eid_l))

        if is_rag_noise_fragment(str(raw_txt), doc_type=doc_type):
            filtered_noise += 1
            continue

        cached = enrich_by_hash.get(str(r_hash))
        if doc_type not in {"codex", "dossier"}:
            non_codex_total += 1
            if cached is not None:
                non_codex_hits += 1

        if cached is not None:
            ctx_p, sum_c, mdl = cached
        elif doc_type in {"codex", "dossier"}:
            kind_cn = "词典" if doc_type == "codex" else "档案"
            ctx_p = f"[{work} | {kind_cn}] {title_cn} - {sec_title}"
            sum_c = str(facets.get("core.summary_cn") or "")
            mdl = "codex_template_v1"
            codex_synthesized += 1
        else:
            ctx_p = str(facets.get("core.context_prefix") or "") or (
                f"[{work} | {doc_type}] {title_cn} - {sec_title}"
            )
            sum_c = str(facets.get("core.summary_cn") or "")
            mdl = "template_v1"

        clean_sum = normalize_cjk_ocr_spaces(sum_c)
        if sid and clean_sum:
            sec_chunks_sum[str(sid)].append(clean_sum)
        text_for_vec, summary_for_vec, meta_for_vec = build_chunk_vector_texts(
            raw_text=str(raw_txt),
            facets=facets,
            eid_to_name=eid_to_name,
            context_prefix=ctx_p,
            summary_cn=sum_c,
        )
        emb_h = compute_unified_embed_hash(
            raw_hash=str(r_hash),
            space_id=str(sp_id),
            text_for_vec=text_for_vec,
            summary_for_vec=summary_for_vec,
            meta_for_vec=meta_for_vec,
            embed_model_id="Qwen/Qwen3-Embedding-4B",
            embed_dim=1024,
            enrich_version="s1_v1",
            model_tag=mdl,
        )
        records.append(
            {
                "chunk_id": str(cid),
                "doc_id": str(did),
                "section_id": str(sid),
                "chunk_order": int(c_ord),
                "start_unit_order": int(su),
                "end_unit_order": int(eu),
                "start_record_id": str(s_rid),
                "end_record_id": str(e_rid),
                "space_id": str(sp_id),
                "raw_hash": str(r_hash),
                "embed_hash": emb_h,
                "canon_tier": int(tier),
                "status": str(status),
                "index_in_rag": int(rag),
                "char_count": int(c_len),
                "facets_json": str(f_raw or "{}"),
                "text_for_vec": text_for_vec,
                "summary_for_vec": summary_for_vec,
                "meta_for_vec": meta_for_vec,
            }
        )

    pq.write_table(pa.Table.from_pylist(records), work_tmp / "chunks_embed.parquet")

    # 3) 导出章节级 tree_nodes_input.jsonl 供 Colab Qwen3-Embedding-4B 同空间编码
    tree_jsonl = work_tmp / "tree_nodes_input.jsonl"
    tree_count = 0
    with tree_jsonl.open("w", encoding="utf-8") as tfh:
        for sid_t, did_t, wk_t, dt_t, sec_title_t, tier_t, sum_t in sec_rows:
            sid_s = str(sid_t or "")
            did_s = str(did_t or "")
            raw_sum = str(sum_t or "").strip() or sec_summaries_db.get(sid_s, "").strip()
            if not raw_sum and sid_s in sec_chunks_sum:
                raw_sum = "；".join(sec_chunks_sum[sid_s][:3])[:200]
            sum_clean = normalize_cjk_ocr_spaces(raw_sum)
            if not (sid_s and sum_clean):
                continue
            wk_s = str(wk_t or "")
            dt_s = str(dt_t or "")
            doc_title_s = doc_titles.get(did_s) or did_s
            sec_title_s = str(sec_title_t or sid_s)
            ymn_t, ymx_t = doc_years.get(did_s) or sec_facet_years.get(sid_s, (None, None))
            item = {
                "section_id": sid_s,
                "doc_id": did_s,
                "work": wk_s,
                "doc_type": dt_s,
                "title_cn": doc_title_s,
                "section_title_cn": sec_title_s,
                "summary_cn": sum_clean,
                "story_year_min": ymn_t,
                "story_year_max": ymx_t,
                "canon_tier": int(tier_t) if tier_t is not None else 30,
                "status": doc_statuses.get(did_s, "active"),
                "entity_ids_json": json.dumps(sorted(sec_eids.get(sid_s, ())), ensure_ascii=False),
                "tree_hash": compute_tree_node_hash(
                    work=wk_s,
                    title_cn=doc_title_s,
                    section_title_cn=sec_title_s,
                    summary_cn=sum_clean,
                    embed_model_id="Qwen/Qwen3-Embedding-4B",
                    embed_dim=1024,
                ),
                "text_for_vec": f"[{wk_s} | {doc_title_s} | {sec_title_s}] {sum_clean}",
            }
            tfh.write(json.dumps(item, ensure_ascii=False) + "\n")
            tree_count += 1

    node_count = 0
    if nodes_parquet.exists():
        n_tbl = pq.read_table(nodes_parquet, columns=["node_id", "node_type", "label"])
        node_rows = n_tbl.to_pylist()
        for nr in node_rows:
            clean_lbl = normalize_cjk_ocr_spaces(str(nr.get("label") or ""))
            nr["label"] = clean_lbl
            nr["node_hash"] = compute_graph_node_hash(
                node_id=str(nr.get("node_id") or ""),
                node_type=str(nr.get("node_type") or ""),
                label=clean_lbl,
                embed_model_id="Qwen/Qwen3-Embedding-4B",
                embed_dim=1024,
            )
        node_count = len(node_rows)
        if node_rows:
            pq.write_table(pa.Table.from_pylist(node_rows), work_tmp / "nodes_embed.parquet")
        else:
            pq.write_table(n_tbl, work_tmp / "nodes_embed.parquet")

    remote_script = repo_root / "scripts" / "colab" / "run_embed_remote.py"
    tar_path = repo_root / "data" / "intermediate" / "m3_embed_inputs.tar.gz"
    tar_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.add(work_tmp / "chunks_embed.parquet", arcname="chunks_embed.parquet")
        tf.add(tree_jsonl, arcname="tree_nodes_input.jsonl")
        if (work_tmp / "nodes_embed.parquet").exists():
            tf.add(work_tmp / "nodes_embed.parquet", arcname="nodes_embed.parquet")
        tf.add(remote_script, arcname="run_embed_remote.py")

    shutil.rmtree(work_tmp, ignore_errors=True)
    reuse_pct = round(100.0 * non_codex_hits / non_codex_total, 2) if non_codex_total else 100.0
    stats = {
        "chunks_bundled": len(records),
        "non_codex_total": non_codex_total,
        "non_codex_refine_hits": non_codex_hits,
        "non_codex_reuse_pct": reuse_pct,
        "codex_dossier_synthesized": codex_synthesized,
        "filtered_noise_fragments": filtered_noise,
        "tree_nodes_bundled": tree_count,
        "graph_nodes_bundled": node_count,
    }
    print(
        f"[bundle] chunks={len(records)} | non_codex_reuse={non_codex_hits}/{non_codex_total} "
        f"({reuse_pct:.2f}%) | codex_synth={codex_synthesized} | noise_filtered={filtered_noise} "
        f"| tree_nodes={tree_count} | graph_nodes={node_count}",
        flush=True,
    )
    return tar_path, len(records), node_count, stats


def _prepare_embed_bundle(repo_root: Path) -> tuple[Path, int, int]:
    tar_path, chunk_cnt, node_cnt, _stats = prepare_embed_bundle_with_stats(repo_root)
    return tar_path, chunk_cnt, node_cnt


def _is_official_canon_path(path: Path) -> bool:
    parts = [p.lower() for p in Path(path).resolve().parts]
    for i in range(len(parts) - 1):
        if parts[i] == "cartridges" and parts[i + 1] == "official_canon":
            return True
    return False


def _lancedb_table_names(db: Any) -> set[str]:
    if hasattr(db, "list_tables"):
        res = db.list_tables()
        if hasattr(res, "tables"):
            return set(res.tables)
        return set(res)
    return set(db.table_names())


def _empty_chunks_embed_table() -> pa.Table:
    schema = pa.schema(
        [
            pa.field("chunk_id", pa.string()),
            pa.field("doc_id", pa.string()),
            pa.field("section_id", pa.string()),
            pa.field("chunk_order", pa.int64()),
            pa.field("start_unit_order", pa.int64()),
            pa.field("end_unit_order", pa.int64()),
            pa.field("start_record_id", pa.string()),
            pa.field("end_record_id", pa.string()),
            pa.field("space_id", pa.string()),
            pa.field("raw_hash", pa.string()),
            pa.field("embed_hash", pa.string()),
            pa.field("canon_tier", pa.int64()),
            pa.field("status", pa.string()),
            pa.field("index_in_rag", pa.int64()),
            pa.field("char_count", pa.int64()),
            pa.field("facets_json", pa.string()),
            pa.field("text_for_vec", pa.string()),
            pa.field("summary_for_vec", pa.string()),
            pa.field("meta_for_vec", pa.string()),
        ]
    )
    return schema.empty_table()


def _empty_nodes_embed_table() -> pa.Table:
    schema = pa.schema(
        [
            pa.field("node_id", pa.string()),
            pa.field("node_type", pa.string()),
            pa.field("label", pa.string()),
            pa.field("node_hash", pa.string()),
        ]
    )
    return schema.empty_table()


def _read_baseline_hashes(
    baseline_cartridge_dir: Path | None,
    *,
    embed_model_id: str,
    embed_dim: int,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """只读提取基准卡带中已有的 chunk embed_hash、tree_hash 与 graph node_hash。"""
    base_chunks: dict[str, str] = {}
    base_trees: dict[str, str] = {}
    base_nodes: dict[str, str] = {}
    if baseline_cartridge_dir is None or not Path(baseline_cartridge_dir).exists():
        return base_chunks, base_trees, base_nodes

    bdir = Path(baseline_cartridge_dir)
    lance_dir = bdir / "vectors.lance"
    if lance_dir.exists():
        db = lancedb.connect(str(lance_dir))
        tbls = _lancedb_table_names(db)
        if "chunks" in tbls:
            c_tbl = db.open_table("chunks")
            if int(c_tbl.count_rows()) > 0:
                arr = c_tbl.to_arrow()
                cids = arr.column("chunk_id").to_pylist()
                ehs = (
                    arr.column("embed_hash").to_pylist()
                    if "embed_hash" in arr.column_names
                    else [""] * len(cids)
                )
                for cid, eh in zip(cids, ehs, strict=True):
                    base_chunks[str(cid)] = str(eh or "")
        if "tree_nodes" in tbls:
            t_tbl = db.open_table("tree_nodes")
            if int(t_tbl.count_rows()) > 0:
                arr = t_tbl.to_arrow()
                sids = arr.column("section_id").to_pylist()
                if "tree_hash" in arr.column_names:
                    ths = arr.column("tree_hash").to_pylist()
                    for sid, th in zip(sids, ths, strict=True):
                        base_trees[str(sid)] = str(th or "")
                else:
                    wks = arr.column("work").to_pylist()
                    dts = arr.column("title_cn").to_pylist()
                    sts = arr.column("section_title_cn").to_pylist()
                    sms = arr.column("summary_cn").to_pylist()
                    for sid, wk, dt, st, sm in zip(sids, wks, dts, sts, sms, strict=True):
                        base_trees[str(sid)] = compute_tree_node_hash(
                            work=str(wk or ""),
                            title_cn=str(dt or ""),
                            section_title_cn=str(st or ""),
                            summary_cn=str(sm or ""),
                            embed_model_id=embed_model_id,
                            embed_dim=embed_dim,
                        )

    ne_path = bdir / "hipporag" / "node_embeddings.parquet"
    if ne_path.exists():
        ne_tbl = pq.read_table(ne_path)
        nids = ne_tbl.column("node_id").to_pylist()
        if "node_hash" in ne_tbl.column_names:
            nhs = ne_tbl.column("node_hash").to_pylist()
            for nid, nh in zip(nids, nhs, strict=True):
                base_nodes[str(nid)] = str(nh or "")
        else:
            for nid in nids:
                base_nodes[str(nid)] = ""

    return base_chunks, base_trees, base_nodes


def export_colab_embed_job(
    *,
    workspace_index_path: Path,
    out_job_dir: Path,
    baseline_cartridge_dir: Path | None = None,
    workspace_hipporag_dir: Path | None = None,
    workspace_ledger_path: Path | None = None,
    enrichments_path: Path | None = None,
    delta_manifest_path: Path | None = None,
    remote_script_path: Path | None = None,
    full_rebuild: bool = False,
    embed_model_id: str = "Qwen/Qwen3-Embedding-4B",
    embed_dim: int = 1024,
) -> dict[str, Any]:
    """导出 Colab 增量（或全量）向量计算作业包：仅打包变更的切片/树节点/图节点与墓碑清单。"""
    idx_p = Path(workspace_index_path).resolve()
    if not idx_p.exists():
        raise FileNotFoundError(f"工作态 index_p1.db 不存在: {idx_p}")
    job_dir = Path(out_job_dir).resolve()
    job_dir.mkdir(parents=True, exist_ok=True)

    # 加载 Stage 1 缓存与实体规范名
    enrich_by_hash: dict[str, tuple[str, str, str]] = {}
    sec_summaries_db: dict[str, str] = {}
    if enrichments_path and Path(enrichments_path).exists():
        with contextlib.closing(
            sqlite3.connect(f"file:{Path(enrichments_path).resolve().as_posix()}?mode=ro", uri=True)
        ) as econn:
            has_le = (
                econn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='llm_enrichments'"
                ).fetchone()
                is not None
            )
            if has_le:
                for r_hash, p_raw, mid in econn.execute(
                    "SELECT raw_hash, payload_json, model_id FROM llm_enrichments "
                    "WHERE task_type = 'chunk_refine' ORDER BY updated_at ASC"
                ).fetchall():
                    with contextlib.suppress(json.JSONDecodeError):
                        p = json.loads(p_raw or "{}")
                        if isinstance(p, dict):
                            enrich_by_hash[str(r_hash)] = (
                                str(p.get("context_prefix") or ""),
                                str(p.get("summary_cn") or ""),
                                str(mid or ""),
                            )
            has_sds = (
                econn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='section_doc_summaries'"
                ).fetchone()
                is not None
            )
            if has_sds:
                for t_id, s_cn in econn.execute(
                    "SELECT target_id, summary_cn FROM section_doc_summaries "
                    "WHERE target_level = 'section'"
                ).fetchall():
                    if s_cn:
                        sec_summaries_db[str(t_id)] = str(s_cn)

    # 加载规范实体名与文档状态
    eid_to_name: dict[str, str] = {}
    doc_statuses: dict[str, str] = {}
    ledger_cands = [
        p
        for p in (
            workspace_ledger_path,
            idx_p.parent / "ledger.db",
            idx_p.parent.parent / "ledger.db",
            (Path(baseline_cartridge_dir) / "ledger.db") if baseline_cartridge_dir else None,
        )
        if p is not None and Path(p).exists()
    ]
    for lp in ledger_cands:
        with contextlib.closing(
            sqlite3.connect(f"file:{Path(lp).resolve().as_posix()}?mode=ro", uri=True)
        ) as lconn:
            if not eid_to_name:
                has_ent = (
                    lconn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entities'"
                    ).fetchone()
                    is not None
                )
                if has_ent:
                    raw_names: dict[str, str] = {}
                    redirects: dict[str, str] = {}
                    for eid, cname, mto in lconn.execute(
                        "SELECT entity_id, canonical_name_cn, merged_into_entity_id FROM entities"
                    ).fetchall():
                        if cname:
                            raw_names[str(eid)] = str(cname)
                        if mto:
                            redirects[str(eid)] = str(mto)
                    for eid in raw_names:
                        cur = eid
                        seen = {cur}
                        while cur in redirects and redirects[cur] not in seen:
                            cur = redirects[cur]
                            seen.add(cur)
                        eid_to_name[eid] = raw_names.get(cur) or raw_names[eid]
            if not doc_statuses:
                has_doc = (
                    lconn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents'"
                    ).fetchone()
                    is not None
                )
                if has_doc:
                    doc_statuses = {
                        str(did): str(st or "active")
                        for did, st in lconn.execute(
                            "SELECT doc_id, status FROM documents"
                        ).fetchall()
                    }

    # 读取工作态 index_p1.db 切片与章节树
    with contextlib.closing(
        sqlite3.connect(f"file:{idx_p.as_posix()}?mode=ro", uri=True)
    ) as iconn:
        chunk_rows = iconn.execute(
            """
            SELECT chunk_id, doc_id, section_id, chunk_order, start_unit_order, end_unit_order,
                   start_record_id, end_record_id, space_id, raw_hash, canon_tier,
                   status, index_in_rag, raw_text, char_count, facets_json
            FROM chunks
            WHERE index_in_rag = 1
            ORDER BY doc_id, section_id, chunk_order
            """
        ).fetchall()
        has_tree = (
            iconn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='book_tree_nodes'"
            ).fetchone()
            is not None
        )
        has_ce = (
            iconn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunk_entities'"
            ).fetchone()
            is not None
        )
        has_tl = (
            iconn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='doc_timeline_links'"
            ).fetchone()
            is not None
        )
        sec_rows: list[Any] = []
        doc_titles: dict[str, str] = {}
        doc_years: dict[str, tuple[int | None, int | None]] = {}
        sec_eids: dict[str, set[str]] = defaultdict(set)
        sec_facet_years: dict[str, tuple[int | None, int | None]] = {}
        if has_tree:
            sec_rows = iconn.execute(
                """
                SELECT section_id, doc_id, work, doc_type, title_cn, canon_tier, summary_cn
                FROM book_tree_nodes
                WHERE node_level = 'section'
                ORDER BY doc_id, node_order, section_id
                """
            ).fetchall()
            doc_titles = {
                str(did): str(tcn or "")
                for did, tcn in iconn.execute(
                    "SELECT doc_id, title_cn FROM book_tree_nodes WHERE node_level = 'doc'"
                ).fetchall()
            }
        if has_tl:
            for did_y, ymn, ymx in iconn.execute(
                "SELECT doc_id, MIN(start_year), MAX(end_year) "
                "FROM doc_timeline_links GROUP BY doc_id"
            ).fetchall():
                doc_years[str(did_y)] = (
                    int(ymn) if ymn is not None else None,
                    int(ymx) if ymx is not None else None,
                )
        if has_ce:
            for sid_e, eid_e in iconn.execute(
                "SELECT DISTINCT c.section_id, ce.entity_id "
                "FROM chunk_entities ce JOIN chunks c ON ce.chunk_id = c.chunk_id "
                "WHERE c.section_id != ''"
            ).fetchall():
                if eid_e:
                    sec_eids[str(sid_e)].add(str(eid_e))

    all_chunk_recs: list[dict[str, Any]] = []
    sec_chunks_sum: dict[str, list[str]] = defaultdict(list)
    for (
        cid,
        did,
        sid,
        c_ord,
        su,
        eu,
        s_rid,
        e_rid,
        sp_id,
        r_hash,
        tier,
        status,
        rag,
        raw_txt,
        c_len,
        f_raw,
    ) in chunk_rows:
        facets = json.loads(f_raw or "{}")
        doc_type = str(facets.get("core.doc_type") or "")
        work = str(facets.get("core.work") or "")
        title_cn = str(facets.get("core.title_cn") or "")
        sec_title = str(facets.get("core.section_title_cn") or "")
        ymn_f = facets.get("core.story_year_min")
        ymx_f = facets.get("core.story_year_max")
        if sid and str(sid) not in sec_facet_years and isinstance(ymn_f, int):
            sec_facet_years[str(sid)] = (ymn_f, ymx_f if isinstance(ymx_f, int) else None)
        for eid_l in facets.get("lore.entity_ids") or ():
            if eid_l and sid:
                sec_eids[str(sid)].add(str(eid_l))
        if is_rag_noise_fragment(str(raw_txt), doc_type=doc_type):
            continue

        cached = enrich_by_hash.get(str(r_hash))
        if cached is not None:
            ctx_p, sum_c, mdl = cached
        elif doc_type in {"codex", "dossier"}:
            kind_cn = "词典" if doc_type == "codex" else "档案"
            ctx_p = f"[{work} | {kind_cn}] {title_cn} - {sec_title}"
            sum_c = str(facets.get("core.summary_cn") or "")
            mdl = "codex_template_v1"
        else:
            ctx_p = str(facets.get("core.context_prefix") or "") or (
                f"[{work} | {doc_type}] {title_cn} - {sec_title}"
            )
            sum_c = str(facets.get("core.summary_cn") or "")
            mdl = "template_v1"

        clean_sum = normalize_cjk_ocr_spaces(sum_c)
        if sid and clean_sum:
            sec_chunks_sum[str(sid)].append(clean_sum)
        text_for_vec, summary_for_vec, meta_for_vec = build_chunk_vector_texts(
            raw_text=str(raw_txt),
            facets=facets,
            eid_to_name=eid_to_name,
            context_prefix=ctx_p,
            summary_cn=sum_c,
        )
        emb_h = compute_unified_embed_hash(
            raw_hash=str(r_hash),
            space_id=str(sp_id),
            text_for_vec=text_for_vec,
            summary_for_vec=summary_for_vec,
            meta_for_vec=meta_for_vec,
            embed_model_id=embed_model_id,
            embed_dim=embed_dim,
            enrich_version="s1_v1",
            model_tag=mdl,
        )
        all_chunk_recs.append(
            {
                "chunk_id": str(cid),
                "doc_id": str(did),
                "section_id": str(sid),
                "chunk_order": int(c_ord),
                "start_unit_order": int(su),
                "end_unit_order": int(eu),
                "start_record_id": str(s_rid),
                "end_record_id": str(e_rid),
                "space_id": str(sp_id),
                "raw_hash": str(r_hash),
                "embed_hash": emb_h,
                "canon_tier": int(tier),
                "status": str(status),
                "index_in_rag": int(rag),
                "char_count": int(c_len),
                "facets_json": str(f_raw or "{}"),
                "text_for_vec": text_for_vec,
                "summary_for_vec": summary_for_vec,
                "meta_for_vec": meta_for_vec,
            }
        )

    all_tree_recs: list[dict[str, Any]] = []
    for sid_t, did_t, wk_t, dt_t, sec_title_t, tier_t, sum_t in sec_rows:
        sid_s = str(sid_t or "")
        did_s = str(did_t or "")
        raw_sum = str(sum_t or "").strip() or sec_summaries_db.get(sid_s, "").strip()
        if not raw_sum and sid_s in sec_chunks_sum:
            raw_sum = "；".join(sec_chunks_sum[sid_s][:3])[:200]
        sum_clean = normalize_cjk_ocr_spaces(raw_sum)
        if not (sid_s and sum_clean):
            continue
        wk_s = str(wk_t or "")
        dt_s = str(dt_t or "")
        doc_title_s = doc_titles.get(did_s) or did_s
        sec_title_s = str(sec_title_t or sid_s)
        ymn_t, ymx_t = doc_years.get(did_s) or sec_facet_years.get(sid_s, (None, None))
        all_tree_recs.append(
            {
                "section_id": sid_s,
                "doc_id": did_s,
                "work": wk_s,
                "doc_type": dt_s,
                "title_cn": doc_title_s,
                "section_title_cn": sec_title_s,
                "summary_cn": sum_clean,
                "story_year_min": ymn_t,
                "story_year_max": ymx_t,
                "canon_tier": int(tier_t) if tier_t is not None else 30,
                "status": doc_statuses.get(did_s, "active"),
                "entity_ids_json": json.dumps(sorted(sec_eids.get(sid_s, ())), ensure_ascii=False),
                "tree_hash": compute_tree_node_hash(
                    work=wk_s,
                    title_cn=doc_title_s,
                    section_title_cn=sec_title_s,
                    summary_cn=sum_clean,
                    embed_model_id=embed_model_id,
                    embed_dim=embed_dim,
                ),
                "text_for_vec": f"[{wk_s} | {doc_title_s} | {sec_title_s}] {sum_clean}",
            }
        )

    all_node_recs: list[dict[str, Any]] = []
    hip_nodes_pq = (
        Path(workspace_hipporag_dir) / "nodes.parquet" if workspace_hipporag_dir else None
    )
    if hip_nodes_pq and hip_nodes_pq.exists():
        n_tbl = pq.read_table(hip_nodes_pq)
        cols = set(n_tbl.column_names)
        for nr in n_tbl.to_pylist():
            nid = str(nr.get("node_id") or "")
            ntype = str(nr.get("node_type") or "")
            lbl = normalize_cjk_ocr_spaces(str(nr.get("label") or ""))
            nh = (
                str(nr.get("node_hash") or "")
                if "node_hash" in cols and nr.get("node_hash")
                else compute_graph_node_hash(
                    node_id=nid,
                    node_type=ntype,
                    label=lbl,
                    embed_model_id=embed_model_id,
                    embed_dim=embed_dim,
                )
            )
            all_node_recs.append(
                {"node_id": nid, "node_type": ntype, "label": lbl, "node_hash": nh}
            )

    # 比对基准卡带哈希，筛选出真正的 delta 与墓碑
    base_chunks, base_trees, base_nodes = (
        ({}, {}, {})
        if full_rebuild
        else _read_baseline_hashes(
            baseline_cartridge_dir, embed_model_id=embed_model_id, embed_dim=embed_dim
        )
    )

    live_cids = {r["chunk_id"] for r in all_chunk_recs}
    live_sids = {r["section_id"] for r in all_tree_recs}
    live_nids = {r["node_id"] for r in all_node_recs}

    if full_rebuild:
        delta_chunks = all_chunk_recs
        delta_trees = all_tree_recs
        delta_nodes = all_node_recs
        tomb_chunks: list[str] = []
        tomb_secs: list[str] = []
        tomb_nodes: list[str] = []
    else:
        delta_chunks = [
            r for r in all_chunk_recs if base_chunks.get(r["chunk_id"]) != r["embed_hash"]
        ]
        delta_trees = [
            r for r in all_tree_recs if base_trees.get(r["section_id"]) != r["tree_hash"]
        ]
        delta_nodes = [
            r for r in all_node_recs if base_nodes.get(r["node_id"]) != r["node_hash"]
        ]
        tomb_chunks = sorted(set(base_chunks.keys()) - live_cids)
        tomb_secs = sorted(set(base_trees.keys()) - live_sids)
        tomb_nodes = sorted(set(base_nodes.keys()) - live_nids) if all_node_recs else []

    if delta_manifest_path and Path(delta_manifest_path).exists():
        dm = json.loads(Path(delta_manifest_path).read_text(encoding="utf-8"))
        d_obj = dm.get("delta") if isinstance(dm.get("delta"), dict) else dm
        tomb_chunks = sorted(set(tomb_chunks) | set(d_obj.get("deleted_chunk_ids") or ()))
        tomb_secs = sorted(set(tomb_secs) | set(d_obj.get("deleted_section_ids") or ()))

    chunks_pq = job_dir / "chunks_embed.parquet"
    pq.write_table(
        pa.Table.from_pylist(delta_chunks) if delta_chunks else _empty_chunks_embed_table(),
        chunks_pq,
    )

    tree_jsonl = job_dir / "tree_nodes_input.jsonl"
    with tree_jsonl.open("w", encoding="utf-8") as tfh:
        for item in delta_trees:
            tfh.write(json.dumps(item, ensure_ascii=False) + "\n")

    nodes_pq = job_dir / "nodes_embed.parquet"
    pq.write_table(
        pa.Table.from_pylist(delta_nodes) if delta_nodes else _empty_nodes_embed_table(),
        nodes_pq,
    )

    tombstones_path = job_dir / "tombstones.json"
    tombstones = {
        "schema_version": "1.0",
        "deleted_chunk_ids": tomb_chunks,
        "deleted_section_ids": tomb_secs,
        "deleted_node_ids": tomb_nodes,
    }
    tombstones_path.write_text(
        json.dumps(tombstones, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    r_script = remote_script_path or (
        Path(__file__).resolve().parents[5] / "scripts" / "colab" / "run_embed_remote.py"
    )
    if r_script.exists():
        shutil.copy2(r_script, job_dir / "run_embed_remote.py")

    files_meta: dict[str, Any] = {}
    for fname in (
        "chunks_embed.parquet",
        "tree_nodes_input.jsonl",
        "nodes_embed.parquet",
        "tombstones.json",
    ):
        fp = job_dir / fname
        if fp.exists():
            files_meta[fname] = {"bytes": fp.stat().st_size, "sha256": sha256_file(fp)}

    job_manifest = {
        "schema_version": "2.0",
        "hash_contract_version": HASH_CONTRACT_VERSION,
        "mode": "full" if full_rebuild else "delta",
        "model_id": embed_model_id,
        "embed_dim": int(embed_dim),
        "vector_dtype": "float16",
        "created_at": utc_now_iso(),
        "counts": {
            "chunks_total_workspace": len(all_chunk_recs),
            "delta_chunks": len(delta_chunks),
            "tombstone_chunks": len(tomb_chunks),
            "tree_nodes_total_workspace": len(all_tree_recs),
            "delta_tree_nodes": len(delta_trees),
            "tombstone_sections": len(tomb_secs),
            "graph_nodes_total_workspace": len(all_node_recs),
            "delta_graph_nodes": len(delta_nodes),
            "tombstone_nodes": len(tomb_nodes),
        },
        "files": files_meta,
    }
    mf_path = job_dir / "job_manifest.json"
    mf_path.write_text(json.dumps(job_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "job_dir": str(job_dir),
        "job_manifest_path": str(mf_path),
        **job_manifest,
    }


def _validate_vector_column(
    rows: list[dict[str, Any]],
    *,
    col_name: str,
    embed_dim: int,
    label: str,
) -> None:
    """强制校验向量维度、有限值（零 NaN/Inf）与 L2 归一化范数范围。"""
    for idx, row in enumerate(rows):
        vec_raw = row.get(col_name)
        if vec_raw is None:
            raise ValueError(f"{label}[{idx}].{col_name} 为空")
        arr = np.asarray(vec_raw, dtype=np.float32)
        if arr.ndim != 1 or arr.shape[0] != embed_dim:
            raise ValueError(
                f"{label}[{idx}].{col_name} 维度不匹配: 期望 {embed_dim}, 实际 {arr.shape}"
            )
        if np.isnan(arr).any() or np.isinf(arr).any():
            raise ValueError(f"{label}[{idx}].{col_name} 检测到非法 NaN/Inf")
        norm = float(np.linalg.norm(arr))
        if not (0.90 <= norm <= 1.10):
            raise ValueError(
                f"{label}[{idx}].{col_name} L2 范数越界: {norm:.4f} (允许 [0.90, 1.10])"
            )


def _delete_ids_in_batches(tbl: Any, id_col: str, ids: list[str], batch_size: int = 400) -> None:
    if not ids or int(tbl.count_rows()) == 0:
        return
    for start in range(0, len(ids), batch_size):
        sub = ids[start : start + batch_size]
        quoted = ", ".join("'" + x.replace("'", "''") + "'" for x in sub)
        tbl.delete(f"{id_col} IN ({quoted})")


def _cast_fixed_vec_col(
    tbl: pa.Table, col_name: str, embed_dim: int
) -> pa.FixedSizeListArray:
    rows = tbl.column(col_name).to_pylist()
    arr = np.asarray(rows, dtype=np.float16).reshape(-1)
    return pa.FixedSizeListArray.from_arrays(pa.array(arr, type=pa.float16()), embed_dim)


def import_colab_embed_job(
    *,
    job_output_path: Path,
    workspace_vectors_lance: Path,
    workspace_hipporag_dir: Path,
    baseline_cartridge_dir: Path | None = None,
    tombstones_path: Path | None = None,
    full_rebuild: bool = False,
    allow_official_canon: bool = False,
    embed_dim: int = 1024,
) -> dict[str, Any]:
    """安全回灌 Colab 向量回传包：先全量校验 SHA-256/行数/维度/L2/NaN，全部通过后再合并。

    严禁在校验通过前对目标目录执行 rmtree 或覆盖操作。
    """
    src_p = Path(job_output_path).resolve()
    dst_lance = Path(workspace_vectors_lance).resolve()
    dst_hip = Path(workspace_hipporag_dir).resolve()

    if (
        (_is_official_canon_path(dst_lance) or _is_official_canon_path(dst_hip))
        and not allow_official_canon
    ):
        raise PermissionError(
            "禁止直接向只读 cartridges/official_canon/ 回灌向量；"
            "请指向 data/derived/ 工作态目录或显式传 --allow-official-canon"
        )

    tmp_extract: Path | None = None
    try:
        if src_p.is_file() and src_p.name.endswith((".tar.gz", ".tgz")):
            tmp_extract = Path(tempfile.mkdtemp(prefix="gfl_colab_import_"))
            with tarfile.open(src_p, "r:gz") as tf:
                tf.extractall(tmp_extract, filter="data")
            work_in = tmp_extract
        elif src_p.is_dir():
            work_in = src_p
        else:
            raise FileNotFoundError(f"Colab 回传路径不存在: {src_p}")

        # 1) 优先校验 download_parts_manifest.json / output_manifest.json 中的 SHA-256 与预期行数
        manifest_file = None
        for cand_name in ("output_manifest.json", "download_parts_manifest.json"):
            cp = work_in / cand_name
            if cp.is_file():
                manifest_file = cp
                break

        expected_counts: dict[str, int] = {}
        if manifest_file is not None:
            omf = json.loads(manifest_file.read_text(encoding="utf-8"))
            for rel_name, meta in (omf.get("file_hashes") or omf.get("files") or {}).items():
                fp = work_in / rel_name
                if not fp.is_file():
                    raise ValueError(f"回传包缺失清单声明文件: {rel_name}")
                exp_sha = meta.get("sha256") if isinstance(meta, dict) else str(meta)
                if exp_sha:
                    got_sha = sha256_file(fp)
                    if got_sha != exp_sha:
                        raise ValueError(
                            f"回传文件 SHA-256 校验失败 ({rel_name}): "
                            f"期望 {exp_sha[:12]}..., 实际 {got_sha[:12]}..."
                        )
            for part_entry in omf.get("part_hashes") or []:
                if isinstance(part_entry, dict) and part_entry.get("name"):
                    pp = work_in / str(part_entry["name"])
                    if pp.is_file() and part_entry.get("sha256"):
                        got_sha = sha256_file(pp)
                        if got_sha != part_entry["sha256"]:
                            raise ValueError(f"分片 SHA-256 校验失败: {part_entry['name']}")
            for ck in ("chunks_encoded", "tree_nodes_encoded", "nodes_encoded"):
                if isinstance(omf.get(ck), int):
                    expected_counts[ck] = int(omf[ck])

        summary_p = work_in / "embed_run_summary.json"
        if summary_p.is_file():
            s_obj = json.loads(summary_p.read_text(encoding="utf-8"))
            for ck in ("chunks_encoded", "tree_nodes_encoded", "nodes_encoded"):
                if ck not in expected_counts and isinstance(s_obj.get(ck), int):
                    expected_counts[ck] = int(s_obj[ck])

        # 2) 加载回传的 chunks / tree_nodes / node_embeddings 到内存做全量数值与维度预检
        chunks_tbl: pa.Table | None = None
        if (work_in / "chunks_vectors.parquet").is_file():
            chunks_tbl = pq.read_table(work_in / "chunks_vectors.parquet")
        elif (work_in / "vectors.lance").is_dir():
            in_db = lancedb.connect(str(work_in / "vectors.lance"))
            if "chunks" in _lancedb_table_names(in_db):
                chunks_tbl = in_db.open_table("chunks").to_arrow()

        tree_tbl: pa.Table | None = None
        if (work_in / "tree_nodes_vectors.parquet").is_file():
            tree_tbl = pq.read_table(work_in / "tree_nodes_vectors.parquet")
        elif (work_in / "vectors.lance").is_dir():
            in_db = lancedb.connect(str(work_in / "vectors.lance"))
            if "tree_nodes" in _lancedb_table_names(in_db):
                tree_tbl = in_db.open_table("tree_nodes").to_arrow()

        nodes_tbl: pa.Table | None = None
        if (work_in / "node_embeddings.parquet").is_file():
            nodes_tbl = pq.read_table(work_in / "node_embeddings.parquet")

        if chunks_tbl is not None:
            if (
                "chunks_encoded" in expected_counts
                and chunks_tbl.num_rows != expected_counts["chunks_encoded"]
            ):
                raise ValueError(
                    f"chunks 行数不匹配: 清单={expected_counts['chunks_encoded']}, "
                    f"实际={chunks_tbl.num_rows}"
                )
            c_rows = chunks_tbl.to_pylist()
            for vcol in ("text_vec", "summary_vec", "meta_vec"):
                _validate_vector_column(c_rows, col_name=vcol, embed_dim=embed_dim, label="chunks")

        if tree_tbl is not None:
            if (
                "tree_nodes_encoded" in expected_counts
                and tree_tbl.num_rows != expected_counts["tree_nodes_encoded"]
            ):
                raise ValueError(
                    f"tree_nodes 行数不匹配: 清单={expected_counts['tree_nodes_encoded']}, "
                    f"实际={tree_tbl.num_rows}"
                )
            t_rows = tree_tbl.to_pylist()
            _validate_vector_column(
                t_rows, col_name="summary_vec", embed_dim=embed_dim, label="tree_nodes"
            )

        if nodes_tbl is not None:
            if (
                "nodes_encoded" in expected_counts
                and nodes_tbl.num_rows != expected_counts["nodes_encoded"]
            ):
                raise ValueError(
                    f"node_embeddings 行数不匹配: 清单={expected_counts['nodes_encoded']}, "
                    f"实际={nodes_tbl.num_rows}"
                )
            n_rows = nodes_tbl.to_pylist()
            vec_col_n = "embedding" if "embedding" in nodes_tbl.column_names else "vec"
            _validate_vector_column(
                n_rows, col_name=vec_col_n, embed_dim=embed_dim, label="node_embeddings"
            )

        # 读取墓碑清单
        tomb_p = tombstones_path or (
            work_in / "tombstones.json" if (work_in / "tombstones.json").is_file() else None
        )
        tomb_chunks: list[str] = []
        tomb_secs: list[str] = []
        tomb_nodes: list[str] = []
        if tomb_p and Path(tomb_p).is_file():
            tb = json.loads(Path(tomb_p).read_text(encoding="utf-8"))
            tomb_chunks = [str(x) for x in (tb.get("deleted_chunk_ids") or ())]
            tomb_secs = [str(x) for x in (tb.get("deleted_section_ids") or ())]
            tomb_nodes = [str(x) for x in (tb.get("deleted_node_ids") or ())]

        # 3) 校验全绿！开始安全合并到工作态目录
        dst_lance.parent.mkdir(parents=True, exist_ok=True)
        dst_hip.mkdir(parents=True, exist_ok=True)

        if full_rebuild:
            staging_lance = dst_lance.parent / f"{dst_lance.name}.__staging__"
            if staging_lance.exists():
                shutil.rmtree(staging_lance)
            sdb = lancedb.connect(str(staging_lance))
            if chunks_tbl is not None and chunks_tbl.num_rows > 0:
                sdb.create_table("chunks", data=chunks_tbl, mode="overwrite")
            if tree_tbl is not None and tree_tbl.num_rows > 0:
                sdb.create_table("tree_nodes", data=tree_tbl, mode="overwrite")
            old_bak = dst_lance.parent / f"{dst_lance.name}.__old__"
            if old_bak.exists():
                shutil.rmtree(old_bak)
            if dst_lance.exists():
                os.replace(dst_lance, old_bak)
            os.replace(staging_lance, dst_lance)
            if old_bak.exists():
                shutil.rmtree(old_bak, ignore_errors=True)
        else:
            if not dst_lance.exists() and baseline_cartridge_dir is not None:
                base_lance = Path(baseline_cartridge_dir) / "vectors.lance"
                if base_lance.is_dir():
                    shutil.copytree(base_lance, dst_lance)

            db = lancedb.connect(str(dst_lance))
            tbls = _lancedb_table_names(db)

            if chunks_tbl is not None:
                upsert_cids = [str(x) for x in chunks_tbl.column("chunk_id").to_pylist()]
                del_cids = sorted(set(tomb_chunks) | set(upsert_cids))
                if "chunks" in tbls:
                    c_tbl = db.open_table("chunks")
                    _delete_ids_in_batches(c_tbl, "chunk_id", del_cids)
                    if chunks_tbl.num_rows > 0:
                        c_tbl.add(chunks_tbl)
                elif chunks_tbl.num_rows > 0:
                    db.create_table("chunks", data=chunks_tbl, mode="overwrite")
            elif tomb_chunks and "chunks" in tbls:
                _delete_ids_in_batches(db.open_table("chunks"), "chunk_id", tomb_chunks)

            if tree_tbl is not None:
                upsert_sids = [str(x) for x in tree_tbl.column("section_id").to_pylist()]
                del_sids = sorted(set(tomb_secs) | set(upsert_sids))
                if "tree_nodes" in tbls:
                    t_tbl = db.open_table("tree_nodes")
                    _delete_ids_in_batches(t_tbl, "section_id", del_sids)
                    if tree_tbl.num_rows > 0:
                        # 若旧表缺 tree_hash 而新表有，按目标 schema 对齐防止 add 报错
                        target_cols = set(t_tbl.schema.names)
                        in_cols = set(tree_tbl.column_names)
                        if "tree_hash" in in_cols and "tree_hash" not in target_cols:
                            tree_tbl_aligned = tree_tbl.drop(["tree_hash"])
                            t_tbl.add(tree_tbl_aligned)
                        else:
                            t_tbl.add(tree_tbl)
                elif tree_tbl.num_rows > 0:
                    db.create_table("tree_nodes", data=tree_tbl, mode="overwrite")
            elif tomb_secs and "tree_nodes" in tbls:
                _delete_ids_in_batches(db.open_table("tree_nodes"), "section_id", tomb_secs)

        # 4) 按主键原子合并 node_embeddings.parquet
        final_nodes_count = 0
        dst_ne = dst_hip / "node_embeddings.parquet"
        if full_rebuild:
            if nodes_tbl is not None:
                tmp_ne = dst_ne.with_suffix(".parquet.tmp")
                pq.write_table(nodes_tbl, tmp_ne)
                os.replace(tmp_ne, dst_ne)
                final_nodes_count = nodes_tbl.num_rows
        elif nodes_tbl is not None or tomb_nodes:
            existing_rows: list[dict[str, Any]] = []
            base_ne_src = (
                dst_ne
                if dst_ne.is_file()
                else (
                    (Path(baseline_cartridge_dir) / "hipporag" / "node_embeddings.parquet")
                    if baseline_cartridge_dir
                    else None
                )
            )
            if base_ne_src and base_ne_src.is_file():
                existing_rows = pq.read_table(base_ne_src).to_pylist()
            delta_n_rows = nodes_tbl.to_pylist() if nodes_tbl is not None else []
            drop_nids = set(tomb_nodes) | {str(r["node_id"]) for r in delta_n_rows}
            merged_n = [r for r in existing_rows if str(r.get("node_id") or "") not in drop_nids]
            merged_n.extend(delta_n_rows)
            final_nodes_count = len(merged_n)
            if merged_n:
                vec_col_n = "embedding" if "embedding" in merged_n[0] else "vec"
                vec_type = pa.list_(pa.float16(), embed_dim)
                flat = np.asarray(
                    [r[vec_col_n] for r in merged_n], dtype=np.float16
                ).reshape(-1)
                cols_out: dict[str, Any] = {
                    "node_id": pa.array([str(r["node_id"]) for r in merged_n], type=pa.string()),
                    "node_type": pa.array(
                        [str(r.get("node_type") or "") for r in merged_n], type=pa.string()
                    ),
                    vec_col_n: pa.FixedSizeListArray.from_arrays(
                        pa.array(flat, type=pa.float16()), embed_dim
                    ),
                }
                if any("node_hash" in r for r in merged_n):
                    cols_out["node_hash"] = pa.array(
                        [str(r.get("node_hash") or "") for r in merged_n], type=pa.string()
                    )
                fields = [
                    pa.field("node_id", pa.string()),
                    pa.field("node_type", pa.string()),
                    pa.field(vec_col_n, vec_type),
                ]
                if "node_hash" in cols_out:
                    fields.append(pa.field("node_hash", pa.string()))
                out_ntbl = pa.table(cols_out, schema=pa.schema(fields))
                tmp_ne = dst_ne.with_suffix(".parquet.tmp")
                pq.write_table(out_ntbl, tmp_ne)
                os.replace(tmp_ne, dst_ne)

        # 汇总最终行数
        db_after = lancedb.connect(str(dst_lance))
        tbls_after = _lancedb_table_names(db_after)
        chunks_after = (
            int(db_after.open_table("chunks").count_rows()) if "chunks" in tbls_after else 0
        )
        trees_after = (
            int(db_after.open_table("tree_nodes").count_rows())
            if "tree_nodes" in tbls_after
            else 0
        )

        return {
            "ok": True,
            "mode": "full" if full_rebuild else "delta",
            "workspace_vectors_lance": str(dst_lance),
            "workspace_hipporag_dir": str(dst_hip),
            "imported_chunks": chunks_tbl.num_rows if chunks_tbl is not None else 0,
            "imported_tree_nodes": tree_tbl.num_rows if tree_tbl is not None else 0,
            "imported_graph_nodes": nodes_tbl.num_rows if nodes_tbl is not None else 0,
            "deleted_chunks": len(tomb_chunks),
            "deleted_sections": len(tomb_secs),
            "deleted_graph_nodes": len(tomb_nodes),
            "total_chunks_after": chunks_after,
            "total_tree_nodes_after": trees_after,
            "total_graph_nodes_after": final_nodes_count,
        }
    finally:
        if tmp_extract is not None and tmp_extract.exists():
            shutil.rmtree(tmp_extract, ignore_errors=True)


def run_stage3(
    *,
    repo_root: Path,
    budget: BudgetGuard,
    board: LiveStatusBoard,
    colab_bin: Path = DEFAULT_COLAB_BIN,
    gpu_tiers: tuple[str, ...] = ("A100", "L4", "T4"),
    max_rounds: int = 3,
    wait_between_rounds_sec: int = 600,
) -> dict[str, Any]:
    """执行 Stage 3：纯云端 Colab A100->L4->T4 编码 Qwen3-Embedding-4B，绝不回退本机硬件。"""
    board.reset_timer()
    tar_path, chunk_cnt, node_cnt = _prepare_embed_bundle(repo_root)
    if not colab_bin.exists():
        res = {
            "status": "STAGE3_DEFERRED_NO_CLOUD_GPU",
            "reason": f"未找到 colab.exe: {colab_bin}",
            "chunks_total": chunk_cnt,
            "nodes_total": node_cnt,
        }
        board.update(
            stage="Stage 3 (Deferred)",
            status="STAGE3_DEFERRED_NO_CLOUD_GPU",
            active_compute="Colab Unavailable",
            completed_batches=0,
            total_batches=chunk_cnt,
            budget=budget,
            extra=res,
        )
        return res

    session = "wo06-embed"
    remote_work = "/content/wo06_embed"
    bootstrap_code = f"""import glob
import subprocess
import sys
import tarfile
from pathlib import Path

parts = sorted(glob.glob("/content/wo06_in_part_*"))
assert parts, "No uploaded wo06_in_part_* found"
bundle = Path("/content/m3_embed_inputs.tar.gz")
with bundle.open("wb") as out:
    for p in parts:
        pp = Path(p)
        out.write(pp.read_bytes())
        pp.unlink()

work = Path({remote_work!r})
work.mkdir(parents=True, exist_ok=True)
with tarfile.open(bundle, "r:gz") as tf:
    tf.extractall(work)

proc = subprocess.Popen(
    [sys.executable, "-u", str(work / "run_embed_remote.py"), "--work-dir", str(work)],
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    bufsize=1,
)
assert proc.stdout is not None
for line in proc.stdout:
    print(line, end="", flush=True)
rc = proc.wait()
if rc != 0:
    raise RuntimeError(f"run_embed_remote.py exited with status {{rc}}")
"""

    part_dir = repo_root / "data" / "intermediate" / "_m3_embed_parts"
    if part_dir.exists():
        shutil.rmtree(part_dir)
    part_dir.mkdir(parents=True, exist_ok=True)
    chunk_size = 20 * 1024 * 1024
    in_parts: list[Path] = []
    with tar_path.open("rb") as fh:
        idx = 0
        while buf := fh.read(chunk_size):
            pp = part_dir / f"wo06_in_part_{idx:03d}"
            pp.write_bytes(buf)
            in_parts.append(pp)
            idx += 1
    boot_file = part_dir / "run_embed_bootstrap.py"
    boot_file.write_text(bootstrap_code, encoding="utf-8")

    selected_gpu: str | None = None
    last_err = ""
    cartridge_dir = repo_root / "cartridges" / "official_canon"
    cartridge_dir.mkdir(parents=True, exist_ok=True)
    out_dl_dir = repo_root / "data" / "intermediate" / "_m3_embed_out_parts"
    if out_dl_dir.exists():
        shutil.rmtree(out_dl_dir)
    out_dl_dir.mkdir(parents=True, exist_ok=True)

    try:
        for rnd in range(1, max_rounds + 1):
            for tier in gpu_tiers:
                board.update(
                    stage=f"Stage 3 (Cloud Alloc Round {rnd}/{max_rounds})",
                    status="RUNNING",
                    active_compute=f"Probing Colab {tier} (Qwen/Qwen3-Embedding-4B)",
                    completed_batches=0,
                    total_batches=chunk_cnt,
                    budget=budget,
                    extra={"round": rnd, "gpu_candidate": tier},
                )
                allocated = False
                try:
                    _run_colab(colab_bin, ["new", "-s", session, "--gpu", tier])
                    allocated = True
                    selected_gpu = tier
                    board.update(
                        stage="Stage 3 (Cloud Embedding Running)",
                        status="RUNNING",
                        active_compute=f"Colab {tier} | Qwen/Qwen3-Embedding-4B",
                        completed_batches=0,
                        total_batches=chunk_cnt,
                        budget=budget,
                    )
                    for p_path in in_parts:
                        for attempt in range(3):
                            try:
                                _run_colab(
                                    colab_bin,
                                    [
                                        "upload",
                                        "-s",
                                        session,
                                        str(p_path),
                                        f"/content/{p_path.name}",
                                    ],
                                )
                                break
                            except RuntimeError:
                                if attempt == 2:
                                    raise
                                time.sleep(2)
                    _run_colab(
                        colab_bin,
                        ["exec", "-s", session, "--timeout", "1800", "--file", str(boot_file)],
                    )
                    mf_local = out_dl_dir / "download_parts_manifest.json"
                    _run_colab(
                        colab_bin,
                        [
                            "download",
                            "-s",
                            session,
                            f"{remote_work}/outputs/download_parts_manifest.json",
                            str(mf_local),
                        ],
                    )
                    dl_mf = json.loads(mf_local.read_text(encoding="utf-8"))
                    part_hashes = {
                        str(item["name"]): str(item.get("sha256") or "")
                        for item in (dl_mf.get("part_hashes") or [])
                        if isinstance(item, dict) and item.get("name")
                    }
                    combined_tar = out_dl_dir / "wo06_embed_outputs.tar.gz"
                    with combined_tar.open("wb") as out_fh:
                        for pname in dl_mf["parts"]:
                            local_p = out_dl_dir / pname
                            for attempt in range(5):
                                try:
                                    _run_colab(
                                        colab_bin,
                                        [
                                            "download",
                                            "-s",
                                            session,
                                            f"{remote_work}/outputs/{pname}",
                                            str(local_p),
                                        ],
                                    )
                                    exp_p_sha = part_hashes.get(pname, "")
                                    if exp_p_sha and sha256_file(local_p) != exp_p_sha:
                                        raise RuntimeError(f"分片 {pname} SHA-256 校验失败")
                                    break
                                except RuntimeError:
                                    if attempt == 4:
                                        raise
                                    time.sleep(3 * (attempt + 1))
                            out_fh.write(local_p.read_bytes())

                    exp_tar_sha = str(dl_mf.get("tar_sha256") or "")
                    if exp_tar_sha and sha256_file(combined_tar) != exp_tar_sha:
                        raise RuntimeError("合并后的 wo06_embed_outputs.tar.gz SHA-256 校验失败")

                    with tarfile.open(combined_tar, "r:gz") as tf:
                        tf.extractall(out_dl_dir, filter="data")

                    # 先校验回传包数值与维度，通过后再移动至工作态/目标目录（严禁校验前 rmtree）
                    dst_lance = repo_root / "data" / "derived" / "vectors.lance"
                    dst_hip = repo_root / "data" / "derived" / "hipporag"
                    import_colab_embed_job(
                        job_output_path=out_dl_dir,
                        workspace_vectors_lance=dst_lance,
                        workspace_hipporag_dir=dst_hip,
                        full_rebuild=True,
                        embed_dim=1024,
                    )

                    if (out_dl_dir / "tree_nodes_vectors.parquet").exists():
                        inter_tree = (
                            repo_root / "data" / "intermediate" / "tree_nodes_vectors.parquet"
                        )
                        inter_tree.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(out_dl_dir / "tree_nodes_vectors.parquet", inter_tree)

                    run_sum = {}
                    if (out_dl_dir / "embed_run_summary.json").exists():
                        run_sum = json.loads(
                            (out_dl_dir / "embed_run_summary.json").read_text(encoding="utf-8")
                        )

                    res = {
                        "status": "COMPLETED",
                        "cloud_gpu": tier,
                        "model_id": "Qwen/Qwen3-Embedding-4B",
                        "chunks_encoded": chunk_cnt,
                        "nodes_encoded": node_cnt,
                        **run_sum,
                    }
                    board.update(
                        stage="Stage 3 (Done)",
                        status="RUNNING",
                        active_compute=f"Colab {tier} Finished -> Released",
                        completed_batches=chunk_cnt,
                        total_batches=chunk_cnt,
                        budget=budget,
                        extra=res,
                    )
                    return res
                except Exception as exc:
                    last_err = str(exc)
                    print(f"[stage3] {tier} 尝试失败: {last_err}", flush=True)
                finally:
                    if allocated:
                        stop_rc = _run_colab(colab_bin, ["stop", "-s", session], check=False)
                        if stop_rc != 0:
                            print(f"[warn] colab stop 返回 {stop_rc}", file=sys.stderr)
                        _run_colab(colab_bin, ["usage"], check=False)

            if rnd < max_rounds:
                board.update(
                    stage=f"Stage 3 (Quiet Wait Before Round {rnd + 1})",
                    status="STAGE3_WAITING_CLOUD_GPU_RETRY",
                    active_compute=f"Sleeping {wait_between_rounds_sec}s quietly",
                    completed_batches=0,
                    total_batches=chunk_cnt,
                    budget=budget,
                    extra={"last_error": last_err[:300]},
                )
                time.sleep(wait_between_rounds_sec)
    finally:
        if part_dir.exists():
            shutil.rmtree(part_dir, ignore_errors=True)
        if out_dl_dir.exists():
            shutil.rmtree(out_dl_dir, ignore_errors=True)

    deferred = {
        "status": "STAGE3_DEFERRED_NO_CLOUD_GPU",
        "cloud_gpu": selected_gpu,
        "last_error": last_err[:400],
        "chunks_total": chunk_cnt,
        "nodes_total": node_cnt,
    }
    board.update(
        stage="Stage 3 (Deferred - No Cloud GPU)",
        status="STAGE3_DEFERRED_NO_CLOUD_GPU",
        active_compute="Colab GPU Unavailable Across 3 Rounds",
        completed_batches=0,
        total_batches=chunk_cnt,
        budget=budget,
        extra=deferred,
    )
    return deferred


def main() -> None:
    """CLI 入口：打包本地 Colab 向量编码包（--bundle-only）。"""
    default_root = Path(__file__).resolve().parents[5]
    parser = argparse.ArgumentParser(description="M3 Stage 3 Colab 向量打包器")
    parser.add_argument("--repo-root", type=Path, default=default_root)
    parser.add_argument(
        "--bundle-only",
        action="store_true",
        help="仅打包 m3_embed_inputs.tar.gz 并打印 chunk_refine 复用率，不拉起 Colab",
    )
    args = parser.parse_args()
    tar_path, _c_cnt, _n_cnt, stats = prepare_embed_bundle_with_stats(args.repo_root.resolve())
    print(json.dumps({"tar_path": str(tar_path), **stats}, ensure_ascii=False, indent=2))
    if not args.bundle_only:
        raise SystemExit("非 --bundle-only 请通过 run_stage3() 调度 Colab。")


if __name__ == "__main__":
    main()
