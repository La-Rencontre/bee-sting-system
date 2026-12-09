"""Stage 3：纯云端 Colab Qwen/Qwen3-Embedding-4B (1024-dim FP16) 向量化与三轮静音重试链。"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from gfl_compiler.db.sqlite_store import compute_embed_hash
from gfl_compiler.m3.telemetry import BudgetGuard, LiveStatusBoard
from gfl_compiler.text_hygiene import is_rag_noise_fragment, normalize_cjk_ocr_spaces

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
            sum_c = ""
            mdl = "codex_template_v1"
            codex_synthesized += 1
        else:
            ctx_p, sum_c, mdl = "", "", "raw"

        emb_h = compute_embed_hash(
            raw_hash=str(r_hash),
            space_id=str(sp_id),
            enrich_version="s1_v1",
            model_tag=mdl,
            chunk_summary=sum_c,
        )
        clean_raw = normalize_cjk_ocr_spaces(str(raw_txt))
        clean_ctx = normalize_cjk_ocr_spaces(ctx_p)
        clean_sum = normalize_cjk_ocr_spaces(sum_c)
        if sid and clean_sum:
            sec_chunks_sum[str(sid)].append(clean_sum)
        text_for_vec = f"{clean_ctx}\n{clean_raw}".strip() if clean_ctx else clean_raw
        if doc_type in {"codex", "dossier"} and not clean_sum:
            summary_for_vec = clean_raw
        else:
            summary_for_vec = clean_sum or text_for_vec[:200]

        ymin = facets.get("core.story_year_min", "")
        ymax = facets.get("core.story_year_max", "")
        ent_names = list(
            dict.fromkeys(
                eid_to_name.get(str(eid), str(eid))
                for eid in (facets.get("lore.entity_ids") or [])
                if eid
            )
        )[:8]
        ent_suffix = f" | 核心实体: {', '.join(ent_names)}" if ent_names else ""
        meta_for_vec = (
            f"作品:{work} | 体裁:{doc_type} | "
            f"篇目:{title_cn} | 章节:{sec_title} | "
            f"年份:{ymin}-{ymax}{ent_suffix}"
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
                "text_for_vec": f"[{wk_s} | {doc_title_s} | {sec_title_s}] {sum_clean}",
            }
            tfh.write(json.dumps(item, ensure_ascii=False) + "\n")
            tree_count += 1

    node_count = 0
    if nodes_parquet.exists():
        n_tbl = pq.read_table(nodes_parquet, columns=["node_id", "node_type", "label"])
        node_rows = n_tbl.to_pylist()
        for nr in node_rows:
            nr["label"] = normalize_cjk_ocr_spaces(str(nr.get("label") or ""))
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
                    combined_tar = out_dl_dir / "wo06_embed_outputs.tar.gz"
                    with combined_tar.open("wb") as out_fh:
                        for pname in dl_mf["parts"]:
                            local_p = out_dl_dir / pname
                            for attempt in range(3):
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
                                    break
                                except RuntimeError:
                                    if attempt == 2:
                                        raise
                                    time.sleep(2)
                            out_fh.write(local_p.read_bytes())

                    with tarfile.open(combined_tar, "r:gz") as tf:
                        tf.extractall(out_dl_dir, filter="data")

                    # 移动 vectors.lance/ 与 node_embeddings.parquet 至卡带目录
                    dst_lance = cartridge_dir / "vectors.lance"
                    if dst_lance.exists():
                        shutil.rmtree(dst_lance)
                    shutil.move(str(out_dl_dir / "vectors.lance"), str(dst_lance))

                    if (out_dl_dir / "node_embeddings.parquet").exists():
                        hip_dir = cartridge_dir / "hipporag"
                        hip_dir.mkdir(parents=True, exist_ok=True)
                        shutil.move(
                            str(out_dl_dir / "node_embeddings.parquet"),
                            str(hip_dir / "node_embeddings.parquet"),
                        )

                    if (out_dl_dir / "tree_nodes_vectors.parquet").exists():
                        inter_tree = (
                            repo_root / "data" / "intermediate" / "tree_nodes_vectors.parquet"
                        )
                        inter_tree.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(
                            str(out_dl_dir / "tree_nodes_vectors.parquet"),
                            str(inter_tree),
                        )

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
