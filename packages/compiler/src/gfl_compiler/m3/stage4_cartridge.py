"""Stage 4：单进程轻量同步 index_p1.db 并组装官方只读静态卡带 cartridges/official_canon/。"""

from __future__ import annotations

import argparse
import contextlib
import json
import shutil
import sqlite3
import tarfile
from collections import defaultdict
from pathlib import Path
from typing import Any

import jieba
import lancedb
import pyarrow as pa
import pyarrow.parquet as pq

from gfl_compiler.db.sqlite_store import compute_embed_hash, sha256_file, utc_now_iso
from gfl_compiler.m3.telemetry import BudgetGuard, LiveStatusBoard
from gfl_compiler.text_hygiene import normalize_cjk_ocr_spaces
from gfl_engine.ingest.hash_contract import HASH_CONTRACT_VERSION


def write_tree_nodes_lancedb(
    lance_dir: Path,
    tree_nodes_parquet: Path,
    *,
    embed_dim: int = 1024,
) -> int:
    """读取 tree_nodes_vectors.parquet 并以对齐 Schema 写入 vectors.lance/tree_nodes。"""
    tbl = pq.read_table(tree_nodes_parquet)
    rows = tbl.to_pylist()
    if not rows:
        return 0

    vec_type = pa.list_(pa.float16(), embed_dim)
    schema = pa.schema(
        [
            pa.field("section_id", pa.string()),
            pa.field("doc_id", pa.string()),
            pa.field("work", pa.string()),
            pa.field("doc_type", pa.string()),
            pa.field("title_cn", pa.string()),
            pa.field("section_title_cn", pa.string()),
            pa.field("summary_cn", pa.string()),
            pa.field("story_year_min", pa.int32()),
            pa.field("story_year_max", pa.int32()),
            pa.field("canon_tier", pa.int32()),
            pa.field("status", pa.string()),
            pa.field("entity_ids_json", pa.string()),
            pa.field("summary_vec", vec_type),
        ]
    )
    vec_col = tbl.column("summary_vec").combine_chunks()
    if not (
        pa.types.is_fixed_size_list(vec_col.type)
        and vec_col.type.list_size == embed_dim
        and vec_col.type.value_type == pa.float16()
    ):
        flat_vals = [
            float(v) for row_vec in vec_col.to_pylist() for v in (row_vec or [])[:embed_dim]
        ]
        vec_col = pa.FixedSizeListArray.from_arrays(
            pa.array(flat_vals, type=pa.float16()), embed_dim
        )

    out_tbl = pa.table(
        {
            "section_id": pa.array(
                [str(r.get("section_id") or "") for r in rows], type=pa.string()
            ),
            "doc_id": pa.array([str(r.get("doc_id") or "") for r in rows], type=pa.string()),
            "work": pa.array([str(r.get("work") or "") for r in rows], type=pa.string()),
            "doc_type": pa.array([str(r.get("doc_type") or "") for r in rows], type=pa.string()),
            "title_cn": pa.array([str(r.get("title_cn") or "") for r in rows], type=pa.string()),
            "section_title_cn": pa.array(
                [str(r.get("section_title_cn") or "") for r in rows], type=pa.string()
            ),
            "summary_cn": pa.array(
                [normalize_cjk_ocr_spaces(str(r.get("summary_cn") or "")) for r in rows],
                type=pa.string(),
            ),
            "story_year_min": pa.array(
                [
                    int(r["story_year_min"]) if r.get("story_year_min") is not None else None
                    for r in rows
                ],
                type=pa.int32(),
            ),
            "story_year_max": pa.array(
                [
                    int(r["story_year_max"]) if r.get("story_year_max") is not None else None
                    for r in rows
                ],
                type=pa.int32(),
            ),
            "canon_tier": pa.array(
                [int(r.get("canon_tier") if r.get("canon_tier") is not None else 30) for r in rows],
                type=pa.int32(),
            ),
            "status": pa.array([str(r.get("status") or "active") for r in rows], type=pa.string()),
            "entity_ids_json": pa.array(
                [str(r.get("entity_ids_json") or "[]") for r in rows], type=pa.string()
            ),
            "summary_vec": vec_col,
        },
        schema=schema,
    )
    db = lancedb.connect(str(lance_dir))
    db.create_table("tree_nodes", data=out_tbl, mode="overwrite")
    return len(rows)


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _checkpoint_sqlite_truncate(db_path: Path) -> None:
    if not db_path.exists():
        return
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.execute("PRAGMA journal_mode = DELETE;")
        conn.commit()
    for suf in ("-wal", "-shm"):
        side = Path(f"{db_path}{suf}")
        if side.exists():
            with contextlib.suppress(OSError):
                side.unlink()


def run_stage4(
    *,
    repo_root: Path,
    budget: BudgetGuard,
    board: LiveStatusBoard,
    stage3_result: dict[str, Any],
    output_dir: Path | None = None,
    ledger_path: Path | None = None,
    index_path: Path | None = None,
    enrich_path: Path | None = None,
    workspace_vectors_lance: Path | None = None,
    workspace_hipporag_dir: Path | None = None,
) -> dict[str, Any]:
    """单向发布管线：data/ 工作态 WAL 截断后组装至目标目录，不冲掉既有媒体与 manifest 字段。"""
    board.reset_timer()
    ledger_path = Path(ledger_path) if ledger_path else (repo_root / "data" / "ledger.db")
    index_path = (
        Path(index_path) if index_path else (repo_root / "data" / "derived" / "index_p1.db")
    )
    enrich_path = (
        Path(enrich_path)
        if enrich_path
        else (repo_root / "data" / "enrichments" / "enrichments.db")
    )
    ws_lance = (
        Path(workspace_vectors_lance)
        if workspace_vectors_lance
        else (repo_root / "data" / "derived" / "vectors.lance")
    )
    ws_hip = (
        Path(workspace_hipporag_dir)
        if workspace_hipporag_dir
        else (repo_root / "data" / "derived" / "hipporag")
    )
    jieba_dict = repo_root / "config" / "jieba_gfl_dict.txt"
    cartridge_dir = (
        Path(output_dir) if output_dir else (repo_root / "cartridges" / "official_canon")
    )
    cartridge_dir.mkdir(parents=True, exist_ok=True)

    if jieba_dict.exists():
        jieba.load_userdict(str(jieba_dict))

    # 1) 从 enrichments.db 批量读取 Stage 1 精炼产物（单进程轻量同步，不触发重计算）
    chunk_refines: dict[str, dict[str, Any]] = {}
    sec_summaries: dict[str, str] = {}
    if enrich_path.exists():
        econn = sqlite3.connect(f"file:{enrich_path.resolve().as_posix()}?mode=ro", uri=True)
        try:
            for r_hash, p_raw, emb_h, mid in econn.execute(
                "SELECT raw_hash, payload_json, embed_hash, model_id FROM llm_enrichments "
                "WHERE task_type = 'chunk_refine' ORDER BY updated_at ASC"
            ).fetchall():
                try:
                    p = json.loads(p_raw)
                except json.JSONDecodeError:
                    continue
                chunk_refines[str(r_hash)] = {
                    "context_prefix": str(p.get("context_prefix") or ""),
                    "summary_cn": str(p.get("summary_cn") or ""),
                    "embed_hash": str(emb_h),
                    "model_id": str(mid),
                }
            for t_id, s_cn in econn.execute(
                "SELECT target_id, summary_cn FROM section_doc_summaries "
                "WHERE target_level = 'section'"
            ).fetchall():
                sec_summaries[str(t_id)] = str(s_cn)
        finally:
            econn.close()

    # 同步写入 index_p1.db（更新 facets_json/embed_hash/树节点摘要并增量刷新 FTS）
    iconn = sqlite3.connect(str(index_path))
    updated_chunks = 0
    try:
        rows = iconn.execute(
            "SELECT chunk_id, doc_id, section_id, space_id, "
            "raw_hash, raw_text, facets_json FROM chunks"
        ).fetchall()
        fts_existing = {
            str(r[1]): int(r[0])
            for r in iconn.execute("SELECT rowid, chunk_id FROM chunks_fts").fetchall()
        }
        # 获取章节下各块的 summary 供 doc 级树汇总
        sec_chunks_sum: dict[str, list[str]] = defaultdict(list)

        for cid, _did, sid, sp_id, r_hash, raw_txt, f_raw in rows:
            ref = chunk_refines.get(str(r_hash))
            if not ref:
                continue
            facets = json.loads(f_raw or "{}")
            ctx_p = ref["context_prefix"]
            sum_c = ref["summary_cn"]
            if not (ctx_p or sum_c):
                continue
            facets["lore.context_prefix"] = ctx_p
            facets["lore.summary_cn"] = sum_c
            new_emb = ref["embed_hash"] or compute_embed_hash(
                raw_hash=str(r_hash),
                space_id=str(sp_id),
                enrich_version="s1_v1",
                model_tag=ref["model_id"],
                chunk_summary=sum_c,
            )
            iconn.execute(
                "UPDATE chunks SET embed_hash = ?, facets_json = ? WHERE chunk_id = ?",
                (new_emb, json.dumps(facets, ensure_ascii=False), str(cid)),
            )
            if sid not in sec_summaries and sum_c:
                sec_chunks_sum[str(sid)].append(sum_c)

            # 仅针对携带新增英文/中文语境定位的切片刷新 body_seg，严格单进程低耗运行
            if ctx_p and str(cid) in fts_existing:
                rid = fts_existing[str(cid)]
                fts_clean = normalize_cjk_ocr_spaces(f"{ctx_p} {sum_c} {raw_txt}")
                enriched_seg = " ".join(
                    tok.strip() for tok in jieba.cut_for_search(fts_clean) if tok.strip()
                )
                row_fts = iconn.execute(
                    "SELECT title_seg, entities_seg FROM chunks_fts WHERE rowid = ?",
                    (rid,),
                ).fetchone()
                if row_fts:
                    iconn.execute("DELETE FROM chunks_fts WHERE rowid = ?", (rid,))
                    iconn.execute(
                        "INSERT INTO chunks_fts (chunk_id, title_seg, entities_seg, body_seg) "
                        "VALUES (?, ?, ?, ?)",
                        (str(cid), row_fts[0], row_fts[1], enriched_seg),
                    )
            updated_chunks += 1

        for sid, s_cn in sec_summaries.items():
            iconn.execute(
                "UPDATE book_tree_nodes SET summary_cn = ? "
                "WHERE node_level = 'section' AND section_id = ?",
                (s_cn, sid),
            )
        for sid, s_list in sec_chunks_sum.items():
            if s_list:
                iconn.execute(
                    "UPDATE book_tree_nodes SET summary_cn = ? "
                    "WHERE node_level = 'section' AND section_id = ? AND summary_cn = ''",
                    ("；".join(s_list[:3])[:200], sid),
                )
        iconn.execute(
            "INSERT OR REPLACE INTO db_meta (key, value, updated_at) VALUES (?, ?, ?)",
            ("m3_enriched_at", utc_now_iso(), utc_now_iso()),
        )
        iconn.commit()
    finally:
        iconn.close()

    # 2) WAL 截断清理后单向组装至目标输出目录（绝不删除既有 media/ 与 media_manifest.json）
    _checkpoint_sqlite_truncate(ledger_path)
    _checkpoint_sqlite_truncate(index_path)
    for dst_db_name in ("ledger.db", "index_p1.db"):
        for suf in ("-wal", "-shm"):
            stale = cartridge_dir / f"{dst_db_name}{suf}"
            if stale.exists():
                with contextlib.suppress(OSError):
                    stale.unlink()
    shutil.copy2(ledger_path, cartridge_dir / "ledger.db")
    shutil.copy2(index_path, cartridge_dir / "index_p1.db")

    # 同步工作态媒体文件与 media_manifest.json（若存在且与目标不同，增量复制不删旧图）
    ws_media_dir = ledger_path.parent / "media"
    dst_media_dir = cartridge_dir / "media"
    if ws_media_dir.is_dir() and ws_media_dir.resolve() != dst_media_dir.resolve():
        for src_img in ws_media_dir.rglob("*"):
            if not src_img.is_file():
                continue
            rel = src_img.relative_to(ws_media_dir)
            dst_img = dst_media_dir / rel
            if dst_img.is_file() and dst_img.stat().st_size == src_img.stat().st_size:
                continue
            dst_img.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_img, dst_img)
    ws_mm = ledger_path.parent / "media_manifest.json"
    if ws_mm.is_file() and ws_mm.resolve() != (cartridge_dir / "media_manifest.json").resolve():
        shutil.copy2(ws_mm, cartridge_dir / "media_manifest.json")

    if ws_lance.is_dir() and ws_lance.resolve() != (cartridge_dir / "vectors.lance").resolve():
        dst_lance = cartridge_dir / "vectors.lance"
        staging_lance = cartridge_dir / "vectors.lance.__stage4__"
        if staging_lance.exists():
            shutil.rmtree(staging_lance)
        shutil.copytree(ws_lance, staging_lance)
        if dst_lance.exists():
            shutil.rmtree(dst_lance)
        staging_lance.rename(dst_lance)

    # 若组装目录含 vectors.lance/chunks，回写统一版 embed_hash 到工作态与组装后的 index_p1.db
    if (cartridge_dir / "vectors.lance").is_dir():
        ldb_sync = lancedb.connect(str(cartridge_dir / "vectors.lance"))
        tbls_sync = (
            set(ldb_sync.list_tables().tables)
            if hasattr(ldb_sync, "list_tables")
            else set(ldb_sync.table_names())
        )
        if "chunks" in tbls_sync:
            c_arr = ldb_sync.open_table("chunks").to_arrow()
            if c_arr.num_rows > 0 and "embed_hash" in c_arr.column_names:
                pairs = list(
                    zip(
                        c_arr.column("embed_hash").to_pylist(),
                        c_arr.column("chunk_id").to_pylist(),
                        strict=True,
                    )
                )
                for p1_target in dict.fromkeys([index_path, cartridge_dir / "index_p1.db"]):
                    with contextlib.closing(sqlite3.connect(str(p1_target))) as ic:
                        ic.executemany("UPDATE chunks SET embed_hash = ? WHERE chunk_id = ?", pairs)
                        ic.commit()
                    _checkpoint_sqlite_truncate(p1_target)

    if ws_hip.is_dir() and ws_hip.resolve() != (cartridge_dir / "hipporag").resolve():
        dst_hip = cartridge_dir / "hipporag"
        dst_hip.mkdir(parents=True, exist_ok=True)
        for hp in sorted(ws_hip.glob("*")):
            if hp.is_file():
                shutil.copy2(hp, dst_hip / hp.name)

    tree_pq = stage3_result.get("tree_nodes_parquet")
    tree_nodes_count = 0
    if (cartridge_dir / "vectors.lance").exists():
        ldb = lancedb.connect(str(cartridge_dir / "vectors.lance"))
        tbls = (
            set(ldb.list_tables().tables)
            if hasattr(ldb, "list_tables")
            else set(ldb.table_names())
        )
        if tree_pq and Path(tree_pq).exists():
            tree_nodes_count = write_tree_nodes_lancedb(
                cartridge_dir / "vectors.lance", Path(tree_pq)
            )
        elif "tree_nodes" in tbls:
            tree_nodes_count = int(ldb.open_table("tree_nodes").count_rows())
        else:
            fallback_pq = repo_root / "data" / "intermediate" / "tree_nodes_vectors.parquet"
            if fallback_pq.exists():
                tree_nodes_count = write_tree_nodes_lancedb(
                    cartridge_dir / "vectors.lance", fallback_pq
                )

    prev_mf: dict[str, Any] = {}
    mf_path = cartridge_dir / "manifest.json"
    if mf_path.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            parsed = json.loads(mf_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                prev_mf = parsed

    stage3_ready = (
        stage3_result.get("status") == "COMPLETED" and (cartridge_dir / "vectors.lance").exists()
    )
    files_meta: dict[str, Any] = {}
    for fname in ("ledger.db", "index_p1.db", "media_manifest.json"):
        p = cartridge_dir / fname
        if p.is_file():
            files_meta[fname] = {"bytes": p.stat().st_size, "sha256": sha256_file(p)}

    hip_dir = cartridge_dir / "hipporag"
    if hip_dir.exists():
        for hp in sorted(hip_dir.glob("*")):
            if hp.is_file():
                files_meta[f"hipporag/{hp.name}"] = {
                    "bytes": hp.stat().st_size,
                    "sha256": sha256_file(hp),
                }

    lance_bytes = _dir_size_bytes(cartridge_dir / "vectors.lance")
    media_bytes = _dir_size_bytes(cartridge_dir / "media")
    total_uncompressed = _dir_size_bytes(cartridge_dir)
    core_bytes = max(0, total_uncompressed - media_bytes)
    est_zstd_bytes = int(core_bytes * 0.42)

    iconn_ro = sqlite3.connect(
        f"file:{(cartridge_dir / 'index_p1.db').resolve().as_posix()}?mode=ro", uri=True
    )
    meta_kv = dict(iconn_ro.execute("SELECT key, value FROM db_meta").fetchall())
    iconn_ro.close()

    manifest: dict[str, Any] = {
        "schema_version": meta_kv.get("schema_version", "2.0"),
        "min_engine_version": str(prev_mf.get("min_engine_version") or "0.1.0"),
        "tag_registry_version": meta_kv.get("tag_registry_version", "2.0"),
        "hash_contract_version": HASH_CONTRACT_VERSION,
        "space_id": str(prev_mf.get("space_id") or "official_canon"),
        "ledger_db": "ledger.db",
        "index_p1_db": "index_p1.db",
        "built_at": utc_now_iso(),
        "embed_model_id": "Qwen/Qwen3-Embedding-4B",
        "embed_dim": 1024,
        "vector_dtype": "float16",
        "stage3_vectors_ready": stage3_ready,
        "tree_nodes_vectors_ready": tree_nodes_count > 0,
        "tree_nodes_count": tree_nodes_count,
        "updated_chunks_synced": updated_chunks,
        "core_bytes": core_bytes,
        "media_bytes": media_bytes,
        "uncompressed_bytes": total_uncompressed,
        "uncompressed_mb": round(total_uncompressed / (1024 * 1024), 2),
        "estimated_zstd_bytes": est_zstd_bytes,
        "estimated_zstd_mb": round(est_zstd_bytes / (1024 * 1024), 2),
        "vectors_lance_bytes": lance_bytes,
        "files": files_meta,
    }
    for mkey in (
        "media_manifest",
        "media_manifest_sha256",
        "elmo_media_count",
        "media_pack_optional",
    ):
        if mkey in prev_mf:
            manifest[mkey] = prev_mf[mkey]
    mm_p = cartridge_dir / "media_manifest.json"
    if mm_p.is_file():
        manifest["media_manifest"] = mm_p.name
        manifest["media_manifest_sha256"] = sha256_file(mm_p)
        manifest.setdefault("media_pack_optional", True)
        with contextlib.suppress(OSError, json.JSONDecodeError, TypeError, ValueError):
            mm_obj = json.loads(mm_p.read_text(encoding="utf-8"))
            if isinstance(mm_obj, dict) and mm_obj.get("total_assets") is not None:
                manifest["elmo_media_count"] = int(mm_obj["total_assets"])
    mf_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    board.update(
        stage="Stage 4 (Cartridge Assembled)",
        status=stage3_result.get("status", "COMPLETED") if not stage3_ready else "CARTRIDGE_READY",
        active_compute="Single-Process Local Assembly",
        completed_batches=updated_chunks,
        total_batches=updated_chunks,
        budget=budget,
        extra={"cartridge_mb": manifest["uncompressed_mb"], "stage3_ready": stage3_ready},
    )
    return manifest


def main() -> None:
    """CLI 入口：从 Colab 回迁输出目录/压缩包组装 vectors.lance（含 tree_nodes）并生成卡带。"""
    default_root = Path(__file__).resolve().parents[5]
    parser = argparse.ArgumentParser(description="M3 Stage 4 卡带组装与 tree_nodes 写入器")
    parser.add_argument("--repo-root", type=Path, default=default_root)
    parser.add_argument(
        "--apply-outputs",
        type=Path,
        default=None,
        help="Colab 回迁的 wo06_embed_outputs.tar.gz 或已解压目录路径",
    )
    parser.add_argument(
        "--tree-nodes-parquet",
        type=Path,
        default=None,
        help="单独指定 tree_nodes_vectors.parquet 并写入指定 vectors.lance",
    )
    args = parser.parse_args()
    repo_root = args.repo_root.resolve()
    cartridge_dir = repo_root / "cartridges" / "official_canon"
    cartridge_dir.mkdir(parents=True, exist_ok=True)

    stage3_res: dict[str, Any] = {"status": "COMPLETED"}
    tmp_ext = repo_root / "data" / "intermediate" / "_m3_apply_tmp"
    try:
        if args.apply_outputs is not None:
            src = args.apply_outputs.resolve()
            if src.is_file():
                if tmp_ext.exists():
                    shutil.rmtree(tmp_ext)
                tmp_ext.mkdir(parents=True, exist_ok=True)
                with tarfile.open(src, "r:gz") as tf:
                    tf.extractall(tmp_ext, filter="data")
                out_dir = tmp_ext
            else:
                out_dir = src
            if (out_dir / "vectors.lance").exists():
                dst_l = cartridge_dir / "vectors.lance"
                if dst_l.exists():
                    shutil.rmtree(dst_l)
                shutil.copytree(out_dir / "vectors.lance", dst_l)
            if (out_dir / "node_embeddings.parquet").exists():
                hip_d = cartridge_dir / "hipporag"
                hip_d.mkdir(parents=True, exist_ok=True)
                shutil.copy2(out_dir / "node_embeddings.parquet", hip_d / "node_embeddings.parquet")
            if (out_dir / "tree_nodes_vectors.parquet").exists():
                inter_t = repo_root / "data" / "intermediate" / "tree_nodes_vectors.parquet"
                inter_t.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(out_dir / "tree_nodes_vectors.parquet", inter_t)
                stage3_res["tree_nodes_parquet"] = str(inter_t)
    finally:
        if tmp_ext.exists():
            shutil.rmtree(tmp_ext, ignore_errors=True)

    if args.tree_nodes_parquet is not None:
        stage3_res["tree_nodes_parquet"] = str(args.tree_nodes_parquet.resolve())

    budget = BudgetGuard(
        ledger_path=repo_root / "data" / "derived" / "vertex_cost_ledger.jsonl",
        repo_root=repo_root,
    )
    board = LiveStatusBoard(
        md_path=repo_root / "data" / "intermediate" / "m3_status_board.md",
        json_path=repo_root / "data" / "intermediate" / "m3_status_board.json",
    )
    manifest = run_stage4(repo_root=repo_root, budget=budget, board=board, stage3_result=stage3_res)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
