"""工作态无损哈希迁移（migrate-hashes）与官方媒体表反向对齐（sync-media-to-workspace）。"""

from __future__ import annotations

import contextlib
import json
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import lancedb
import pyarrow as pa
import pyarrow.parquet as pq

from gfl_engine.ingest.hash_contract import (
    HASH_CONTRACT_VERSION,
    build_chunk_vector_texts,
    compute_graph_node_hash,
    compute_tree_node_hash,
    compute_unified_embed_hash,
)
from gfl_engine.ingest.incremental_m3 import _lancedb_table_names, _resolve_entity_names
from gfl_engine.ingest.space_schema import normalize_cjk_ocr_spaces

_MEDIA_FACET_KEYS = ("lore.asset_id", "lore.media_assets", "lore.media_type", "lore.image_type")


def _open_ro(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode=ro", uri=True)


def _load_m3_chunk_refine(enrichments_path: Path | None) -> dict[str, tuple[str, str, str]]:
    out: dict[str, tuple[str, str, str]] = {}
    if not enrichments_path or not enrichments_path.exists():
        return out
    with contextlib.closing(_open_ro(enrichments_path)) as conn:
        has_tbl = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='llm_enrichments'"
            ).fetchone()
            is not None
        )
        if not has_tbl:
            return out
        for rh, p_raw, mid in conn.execute(
            "SELECT raw_hash, payload_json, model_id FROM llm_enrichments "
            "WHERE task_type = 'chunk_refine' ORDER BY updated_at ASC"
        ).fetchall():
            try:
                p = json.loads(p_raw or "{}")
            except json.JSONDecodeError:
                continue
            if isinstance(p, dict):
                out[str(rh)] = (
                    str(p.get("context_prefix") or ""),
                    str(p.get("summary_cn") or ""),
                    str(mid or ""),
                )
    return out


def migrate_cartridge_hashes(
    cartridge_dir: Path,
    *,
    index_p1_path: Path | None = None,
    enrichments_path: Path | None = None,
    dry_run: bool = True,
    embed_model_id: str = "Qwen/Qwen3-Embedding-4B",
    embed_dim: int = 1024,
    enrich_mode: str = "cache_or_template",
) -> dict[str, Any]:
    """在不重跑 4B 向量的前提下，无损回填统一版 embed_hash / tree_hash / node_hash。"""
    cdir = Path(cartridge_dir)
    idx_p = Path(index_p1_path) if index_p1_path else (cdir / "index_p1.db")
    if not idx_p.exists():
        raise FileNotFoundError(f"缺少 index_p1.db: {idx_p}")

    enr_p = enrichments_path
    if enr_p is None:
        cand = cdir.parent.parent / "data" / "enrichments" / "enrichments.db"
        enr_p = cand if cand.exists() else None
    enrich_by_hash = _load_m3_chunk_refine(enr_p) if enrich_mode == "cache_or_template" else {}
    eid_to_name = _resolve_entity_names(cdir, idx_p)

    # 1) 基于 index_p1.db 为每条 chunk 计算权威统一 embed_hash
    chunk_new_hash: dict[str, str] = {}
    p1_hash_changes = 0
    with contextlib.closing(_open_ro(idx_p)) as iconn:
        rows = iconn.execute(
            """
            SELECT chunk_id, space_id, raw_hash, embed_hash, raw_text, facets_json
            FROM chunks
            """
        ).fetchall()
    for cid, sp_id, r_hash, old_eh, raw_txt, f_raw in rows:
        try:
            facets = json.loads(f_raw or "{}")
        except json.JSONDecodeError:
            facets = {}
        if not isinstance(facets, dict):
            facets = {}
        doc_type = str(facets.get("core.doc_type") or "")
        work = str(facets.get("core.work") or "")
        title_cn = str(facets.get("core.title_cn") or "")
        sec_title = str(facets.get("core.section_title_cn") or "")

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

        t_vec, s_vec, m_vec = build_chunk_vector_texts(
            raw_text=str(raw_txt),
            facets=facets,
            eid_to_name=eid_to_name,
            context_prefix=ctx_p,
            summary_cn=sum_c,
        )
        new_eh = compute_unified_embed_hash(
            raw_hash=str(r_hash),
            space_id=str(sp_id),
            text_for_vec=t_vec,
            summary_for_vec=s_vec,
            meta_for_vec=m_vec,
            embed_model_id=embed_model_id,
            embed_dim=embed_dim,
            enrich_version="s1_v1",
            model_tag=mdl,
        )
        chunk_new_hash[str(cid)] = new_eh
        if str(old_eh or "") != new_eh:
            p1_hash_changes += 1

    report: dict[str, Any] = {
        "cartridge_dir": str(cdir),
        "hash_contract_version": HASH_CONTRACT_VERSION,
        "dry_run": bool(dry_run),
        "embed_model_id": embed_model_id,
        "embed_dim": embed_dim,
        "index_p1_chunks_total": len(rows),
        "index_p1_embed_hash_changes": p1_hash_changes,
        "lance_chunks_total": 0,
        "lance_chunks_updated": 0,
        "lance_tree_nodes_total": 0,
        "lance_tree_nodes_updated": 0,
        "graph_nodes_total": 0,
        "graph_nodes_updated": 0,
    }

    # 2) vectors.lance/chunks 与 vectors.lance/tree_nodes
    lance_dir = cdir / "vectors.lance"
    if lance_dir.exists():
        db = lancedb.connect(str(lance_dir))
        tbls = _lancedb_table_names(db)
        if "chunks" in tbls:
            c_tbl = db.open_table("chunks")
            n_c = int(c_tbl.count_rows())
            report["lance_chunks_total"] = n_c
            if n_c > 0:
                arrow_c = c_tbl.to_arrow()
                cids = arrow_c.column("chunk_id").to_pylist()
                has_eh = "embed_hash" in arrow_c.column_names
                old_ehs = arrow_c.column("embed_hash").to_pylist() if has_eh else [""] * n_c
                new_ehs: list[str] = []
                changed_c = 0
                for cid_v, old_v in zip(cids, old_ehs, strict=True):
                    mapped = chunk_new_hash.get(str(cid_v), str(old_v or ""))
                    new_ehs.append(mapped)
                    if str(old_v or "") != mapped:
                        changed_c += 1
                report["lance_chunks_updated"] = changed_c
                if not dry_run and (changed_c > 0 or not has_eh):
                    eh_arr = pa.array(new_ehs, type=pa.string())
                    if has_eh:
                        idx_col = arrow_c.schema.get_field_index("embed_hash")
                        arrow_c = arrow_c.set_column(idx_col, "embed_hash", eh_arr)
                    else:
                        arrow_c = arrow_c.append_column("embed_hash", eh_arr)
                    db.create_table("chunks", data=arrow_c, mode="overwrite")

        if "tree_nodes" in tbls:
            t_tbl = db.open_table("tree_nodes")
            n_t = int(t_tbl.count_rows())
            report["lance_tree_nodes_total"] = n_t
            if n_t > 0:
                arrow_t = t_tbl.to_arrow()
                works = arrow_t.column("work").to_pylist()
                titles = arrow_t.column("title_cn").to_pylist()
                sec_titles = arrow_t.column("section_title_cn").to_pylist()
                sums = arrow_t.column("summary_cn").to_pylist()
                has_th = "tree_hash" in arrow_t.column_names
                old_ths = arrow_t.column("tree_hash").to_pylist() if has_th else [""] * n_t
                new_ths: list[str] = []
                changed_t = 0
                for wk, dt, st, sm, old_v in zip(
                    works, titles, sec_titles, sums, old_ths, strict=True
                ):
                    th = compute_tree_node_hash(
                        work=str(wk or ""),
                        title_cn=str(dt or ""),
                        section_title_cn=str(st or ""),
                        summary_cn=str(sm or ""),
                        embed_model_id=embed_model_id,
                        embed_dim=embed_dim,
                    )
                    new_ths.append(th)
                    if str(old_v or "") != th:
                        changed_t += 1
                report["lance_tree_nodes_updated"] = changed_t
                if not dry_run and (changed_t > 0 or not has_th):
                    th_arr = pa.array(new_ths, type=pa.string())
                    if has_th:
                        idx_col = arrow_t.schema.get_field_index("tree_hash")
                        arrow_t = arrow_t.set_column(idx_col, "tree_hash", th_arr)
                    else:
                        arrow_t = arrow_t.append_column("tree_hash", th_arr)
                    db.create_table("tree_nodes", data=arrow_t, mode="overwrite")

    # 3) hipporag/node_embeddings.parquet
    hip_dir = cdir / "hipporag"
    node_emb_p = hip_dir / "node_embeddings.parquet"
    nodes_p = hip_dir / "nodes.parquet"
    if node_emb_p.exists():
        label_by_nid: dict[str, str] = {}
        if nodes_p.exists():
            n_meta = pq.read_table(nodes_p, columns=["node_id", "label"]).to_pylist()
            for r in n_meta:
                label_by_nid[str(r.get("node_id") or "")] = normalize_cjk_ocr_spaces(
                    str(r.get("label") or "")
                )
        ne_tbl = pq.read_table(node_emb_p)
        n_g = ne_tbl.num_rows
        report["graph_nodes_total"] = n_g
        if n_g > 0:
            nids = ne_tbl.column("node_id").to_pylist()
            ntypes = ne_tbl.column("node_type").to_pylist()
            has_nh = "node_hash" in ne_tbl.column_names
            old_nhs = ne_tbl.column("node_hash").to_pylist() if has_nh else [""] * n_g
            new_nhs: list[str] = []
            changed_g = 0
            for nid, ntype, old_v in zip(nids, ntypes, old_nhs, strict=True):
                nh = compute_graph_node_hash(
                    node_id=str(nid or ""),
                    node_type=str(ntype or ""),
                    label=label_by_nid.get(str(nid or ""), str(nid or "")),
                    embed_model_id=embed_model_id,
                    embed_dim=embed_dim,
                )
                new_nhs.append(nh)
                if str(old_v or "") != nh:
                    changed_g += 1
            report["graph_nodes_updated"] = changed_g
            if not dry_run and (changed_g > 0 or not has_nh):
                nh_arr = pa.array(new_nhs, type=pa.string())
                if has_nh:
                    idx_col = ne_tbl.schema.get_field_index("node_hash")
                    ne_tbl = ne_tbl.set_column(idx_col, "node_hash", nh_arr)
                else:
                    ne_tbl = ne_tbl.append_column("node_hash", nh_arr)
                pq.write_table(ne_tbl, node_emb_p)

    # 4) 回填 index_p1.db.chunks.embed_hash
    if not dry_run and p1_hash_changes > 0:
        with contextlib.closing(sqlite3.connect(str(idx_p))) as wconn:
            wconn.executemany(
                "UPDATE chunks SET embed_hash = ? WHERE chunk_id = ?",
                [(eh, cid) for cid, eh in chunk_new_hash.items()],
            )
            wconn.commit()

    return report


def sync_media_to_workspace(
    *,
    source_cartridge_dir: Path,
    workspace_ledger_path: Path,
    workspace_index_p1_path: Path,
    apply: bool = False,
    backups_root: Path | None = None,
) -> dict[str, Any]:
    """只读对比或可控同步官方卡带已有媒体表与 P1 双轨锚点至工作态 data/ 数据库。"""
    src_dir = Path(source_cartridge_dir)
    src_ledger = src_dir / "ledger.db"
    src_index = src_dir / "index_p1.db"
    ws_ledger = Path(workspace_ledger_path)
    ws_index = Path(workspace_index_p1_path)

    if not src_ledger.exists():
        raise FileNotFoundError(f"源卡带底账不存在: {src_ledger}")
    if not ws_ledger.exists():
        raise FileNotFoundError(f"工作态底账不存在: {ws_ledger}")

    with contextlib.closing(_open_ro(src_ledger)) as sl:
        src_assets = sl.execute(
            """
            SELECT asset_id, work, source_archive, relative_path, file_ext,
                   size_bytes, sha256, canon_tier, paired_caption,
                   vlm_caption_json, vlm_summary_cn, meta_json
            FROM media_assets
            """
        ).fetchall()
        has_links_src = (
            sl.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entity_media_links'"
            ).fetchone()
            is not None
        )
        src_links = (
            sl.execute(
                """
                SELECT entity_id, asset_id, asset_role, priority, work, source
                FROM entity_media_links
                """
            ).fetchall()
            if has_links_src
            else []
        )

    with contextlib.closing(_open_ro(ws_ledger)) as wl:
        ws_asset_ids = {
            str(r[0]) for r in wl.execute("SELECT asset_id FROM media_assets").fetchall()
        }
        has_links_ws = (
            wl.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entity_media_links'"
            ).fetchone()
            is not None
        )
        ws_link_keys = (
            {
                (str(r[0]), str(r[1]))
                for r in wl.execute("SELECT entity_id, asset_id FROM entity_media_links").fetchall()
            }
            if has_links_ws
            else set()
        )

    missing_assets = [r for r in src_assets if str(r[0]) not in ws_asset_ids]
    missing_links = [r for r in src_links if (str(r[0]), str(r[1])) not in ws_link_keys]

    src_media_facets: dict[str, dict[str, Any]] = {}
    if src_index.exists():
        with contextlib.closing(_open_ro(src_index)) as si:
            for cid, f_raw in si.execute(
                "SELECT chunk_id, facets_json FROM chunks "
                "WHERE facets_json LIKE '%lore.asset_id%' OR facets_json LIKE '%lore.media_%'"
            ).fetchall():
                try:
                    fobj = json.loads(f_raw or "{}")
                except json.JSONDecodeError:
                    continue
                if isinstance(fobj, dict):
                    picked = {k: fobj[k] for k in _MEDIA_FACET_KEYS if k in fobj}
                    if picked:
                        src_media_facets[str(cid)] = picked

    p1_updates: list[tuple[str, str]] = []
    if ws_index.exists() and src_media_facets:
        with contextlib.closing(_open_ro(ws_index)) as wi:
            for cid, f_raw in wi.execute("SELECT chunk_id, facets_json FROM chunks").fetchall():
                cid_s = str(cid)
                patch = src_media_facets.get(cid_s)
                if not patch:
                    continue
                try:
                    cur = json.loads(f_raw or "{}")
                except json.JSONDecodeError:
                    cur = {}
                if not isinstance(cur, dict):
                    cur = {}
                changed = any(cur.get(k) != v for k, v in patch.items())
                if changed:
                    cur.update(patch)
                    p1_updates.append((json.dumps(cur, ensure_ascii=False), cid_s))

    backup_paths: list[str] = []
    if apply:
        ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        b_dir = (
            Path(backups_root)
            if backups_root
            else (ws_ledger.parent / "backups" / "workspace_media_sync")
        )
        b_dir.mkdir(parents=True, exist_ok=True)
        for target_p in (ws_ledger, ws_index):
            if target_p.exists():
                dst_b = b_dir / f"{target_p.name}.{ts}.bak"
                shutil.copy2(target_p, dst_b)
                backup_paths.append(str(dst_b))

        with contextlib.closing(sqlite3.connect(str(ws_ledger))) as wlc:
            wlc.execute(
                """
                CREATE TABLE IF NOT EXISTS entity_media_links (
                    entity_id TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    asset_role TEXT NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 50,
                    work TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'elmo_deterministic',
                    PRIMARY KEY (entity_id, asset_id)
                )
                """
            )
            wlc.executemany(
                """
                INSERT OR REPLACE INTO media_assets (
                    asset_id, work, source_archive, relative_path, file_ext,
                    size_bytes, sha256, canon_tier, paired_caption,
                    vlm_caption_json, vlm_summary_cn, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                src_assets,
            )
            wlc.executemany(
                """
                INSERT OR REPLACE INTO entity_media_links (
                    entity_id, asset_id, asset_role, priority, work, source
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                src_links,
            )
            wlc.commit()

        if ws_index.exists() and p1_updates:
            with contextlib.closing(sqlite3.connect(str(ws_index))) as wic:
                wic.executemany(
                    "UPDATE chunks SET facets_json = ? WHERE chunk_id = ?",
                    p1_updates,
                )
                wic.commit()

    return {
        "apply": bool(apply),
        "source_cartridge_dir": str(src_dir),
        "workspace_ledger": str(ws_ledger),
        "workspace_index_p1": str(ws_index),
        "source_media_assets": len(src_assets),
        "source_entity_media_links": len(src_links),
        "missing_media_assets_in_workspace": len(missing_assets),
        "missing_entity_media_links_in_workspace": len(missing_links),
        "p1_media_facet_chunks_to_update": len(p1_updates),
        "backup_paths": backup_paths,
    }
