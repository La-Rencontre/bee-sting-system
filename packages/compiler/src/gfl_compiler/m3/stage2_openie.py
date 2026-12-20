"""Stage 2：跨作多跳标准化 OpenIE 三元组抽取（Vertex AI）与单线程 HippoRAG 2 图谱落盘。"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import igraph as ig
import pyarrow as pa
import pyarrow.parquet as pq

from gfl_compiler.db.sqlite_store import (
    compute_embed_hash,
    init_enrichments_db,
    open_ledger_readonly,
    utc_now_iso,
)
from gfl_compiler.m3.llm_runner import (
    JsonLlmRunner,
    OfflineBatchDeferredError,
    OutputTruncatedError,
)
from gfl_compiler.m3.telemetry import BudgetGuard, BudgetHardStopError, LiveStatusBoard
from gfl_compiler.text_hygiene import normalize_cjk_ocr_spaces
from gfl_engine.ingest.hash_contract import compute_graph_node_hash

OPENIE_PROMPT_VER = "s2_v1"
MAX_CHUNKS_PER_BATCH = 12
MAX_CHARS_PER_BATCH = 10500

OPENIE_SYSTEM_PROMPT = (
    "你是《少女前线》全系列跨作知识图谱（HippoRAG 2）实体关系抽取专家。\n"
    "给定同一章节的相邻切片及已知规范实体名录，"
    "请为每个切片抽取高信噪比的三元组事实，严格返回 JSON：\n"
    "{\n"
    '  "chunks": [\n'
    "    {\n"
    '      "chunk_id": "原样复制输入chunk_id",\n'
    '      "triples": [\n'
    '        {"s": "主体标准中文名", "p": "简明中文关系谓词", '
    '"o": "客体标准中文名或关键概念", "year": null, "conf": 0.9}\n'
    "      ]\n"
    "    }\n"
    "  ]\n"
    "}\n"
    "规则：\n"
    "1. 主体 s 与客体 o 必须优先对齐输入给定的【已知规范实体名录】中文标准名，"
    "打通跨作别名（如统一用可露凯/HK416、莱娅/UMP45 等）；\n"
    "2. 过滤无信息含量的纯寒暄、感叹词（如“你好”“收到”“是吗”），"
    "每块保留核心事件/隶属/研发/战役/因果关系 0–8 条；\n"
    "3. 仅有显式年代线索才填写整数 year，否则填 null。"
)


def _norm_key(text: str) -> str:
    return re.sub(r"[\s·・\-_\"'“”‘’]+", "", text).lower()


def _validate_openie_payload(expected_cids: list[str], payload: dict[str, Any]) -> None:
    items = payload.get("chunks")
    if not isinstance(items, list):
        raise ValueError("OpenIE 返回缺少 chunks 数组")
    got = {str(x.get("chunk_id") or "") for x in items if isinstance(x, dict)}
    covered = sum(1 for cid in expected_cids if cid in got)
    min_req = max(1, int(0.8 * len(expected_cids)))
    if covered < min_req:
        missing = [cid for cid in expected_cids if cid not in got]
        raise ValueError(f"OpenIE 覆盖率不足 ({covered}/{len(expected_cids)}), 缺: {missing[:3]}")


def _build_hipporag_graph(
    *,
    repo_root: Path,
    chunks_meta: dict[str, dict[str, Any]],
    triples_by_hash: dict[str, list[dict[str, Any]]],
    alias_lookup: dict[str, str],
    canon_names: dict[str, str],
    out_dir: Path | None = None,
    embed_model_id: str = "Qwen/Qwen3-Embedding-4B",
    embed_dim: int = 1024,
) -> dict[str, Any]:
    """严格单线程低负载构建 HippoRAG 2 二部图 + 概念关系图，并写入工作态与统一 node_hash。"""
    target_dir = Path(out_dir) if out_dir else (repo_root / "data" / "derived" / "hipporag")
    target_dir.mkdir(parents=True, exist_ok=True)

    phrase_info: dict[str, dict[str, Any]] = {}
    triple_records: list[dict[str, Any]] = []
    edge_records: list[dict[str, Any]] = []

    def ensure_phrase(raw_label: str, tier: int) -> str:
        cleaned = normalize_cjk_ocr_spaces(str(raw_label).strip())
        nk = _norm_key(cleaned)
        eid = alias_lookup.get(nk)
        canon_label = normalize_cjk_ocr_spaces(canon_names.get(eid, cleaned)) if eid else cleaned
        pid = f"phrase:{eid}" if eid else f"phrase:txt:{nk or cleaned}"
        if pid not in phrase_info:
            phrase_info[pid] = {
                "node_id": pid,
                "node_type": "phrase",
                "label": canon_label,
                "entity_id": eid or "",
                "canon_tier_min": tier,
                "mention_count": 0,
            }
        else:
            phrase_info[pid]["canon_tier_min"] = min(phrase_info[pid]["canon_tier_min"], tier)
        phrase_info[pid]["mention_count"] += 1
        return pid

    passage_nodes: list[dict[str, Any]] = []
    for cid, cmeta in sorted(chunks_meta.items()):
        tier = int(cmeta["canon_tier"])
        if tier > 25:
            continue
        p_node_id = f"passage:{cid}"
        passage_nodes.append(
            {
                "node_id": p_node_id,
                "node_type": "passage",
                "label": f"{cmeta['title_cn']} | {cmeta['section_title_cn']}",
                "entity_id": "",
                "canon_tier_min": tier,
                "mention_count": 1,
                "chunk_id": cid,
                "doc_id": cmeta["doc_id"],
                "status": cmeta["status"],
                "facets_json": cmeta["facets_json"],
            }
        )
        # 1) 已有实体链接边
        for eid in cmeta.get("entity_ids") or []:
            cname = canon_names.get(eid, eid)
            ph_id = ensure_phrase(cname, tier)
            edge_records.append(
                {
                    "src": ph_id,
                    "dst": p_node_id,
                    "edge_type": "mention",
                    "predicate": "mentions",
                    "weight": 1.0,
                    "canon_tier": tier,
                    "chunk_id": cid,
                }
            )

        # 2) OpenIE 三元组边
        for tr in triples_by_hash.get(cmeta["raw_hash"], []):
            s_raw = normalize_cjk_ocr_spaces(str(tr.get("s") or "").strip())
            p_raw = normalize_cjk_ocr_spaces(str(tr.get("p") or "").strip())
            o_raw = normalize_cjk_ocr_spaces(str(tr.get("o") or "").strip())
            if not (s_raw and p_raw and o_raw):
                continue
            conf = float(tr.get("conf") or 0.85)
            yr = tr.get("year") if isinstance(tr.get("year"), int) else None
            s_pid = ensure_phrase(s_raw, tier)
            o_pid = ensure_phrase(o_raw, tier)
            edge_records.append(
                {
                    "src": s_pid,
                    "dst": o_pid,
                    "edge_type": "triple",
                    "predicate": p_raw,
                    "weight": conf,
                    "canon_tier": tier,
                    "chunk_id": cid,
                }
            )
            edge_records.append(
                {
                    "src": s_pid,
                    "dst": p_node_id,
                    "edge_type": "mention",
                    "predicate": "appears_in",
                    "weight": conf,
                    "canon_tier": tier,
                    "chunk_id": cid,
                }
            )
            edge_records.append(
                {
                    "src": o_pid,
                    "dst": p_node_id,
                    "edge_type": "mention",
                    "predicate": "appears_in",
                    "weight": conf,
                    "canon_tier": tier,
                    "chunk_id": cid,
                }
            )
            triple_records.append(
                {
                    "chunk_id": cid,
                    "doc_id": cmeta["doc_id"],
                    "canon_tier": tier,
                    "subject_id": s_pid,
                    "subject_label": phrase_info[s_pid]["label"],
                    "predicate": p_raw,
                    "object_id": o_pid,
                    "object_label": phrase_info[o_pid]["label"],
                    "story_year": yr,
                    "confidence": conf,
                }
            )

    # T1.4: 离线归并长度 <= 3 的 OCR 截首严格后缀残片（如 `蝶事件` -> `蝴蝶事件`）
    known_norm_map: dict[str, str] = {}
    for pid, pinfo in phrase_info.items():
        nk_p = _norm_key(pinfo["label"])
        if nk_p and (nk_p not in known_norm_map or pinfo["entity_id"]):
            known_norm_map[nk_p] = pid
    frag_redirect: dict[str, str] = {}
    for pid, pinfo in list(phrase_info.items()):
        if pinfo["entity_id"]:
            continue
        nk_p = _norm_key(pinfo["label"])
        if 2 <= len(nk_p) <= 3:
            cands = [
                (len(full_k), target_pid)
                for full_k, target_pid in known_norm_map.items()
                if len(full_k) >= len(nk_p) + 1 and full_k.endswith(nk_p) and target_pid != pid
            ]
            if cands:
                cands.sort(key=lambda x: (-x[0], not bool(phrase_info[x[1]]["entity_id"])))
                frag_redirect[pid] = cands[0][1]

    if frag_redirect:
        for old_pid, new_pid in frag_redirect.items():
            old_info = phrase_info.pop(old_pid, None)
            if old_info and new_pid in phrase_info:
                phrase_info[new_pid]["mention_count"] += int(old_info["mention_count"])
                phrase_info[new_pid]["canon_tier_min"] = min(
                    int(phrase_info[new_pid]["canon_tier_min"]),
                    int(old_info["canon_tier_min"]),
                )
        for er in edge_records:
            if er["src"] in frag_redirect:
                er["src"] = frag_redirect[er["src"]]
            if er["dst"] in frag_redirect:
                er["dst"] = frag_redirect[er["dst"]]
        for tr in triple_records:
            if tr["subject_id"] in frag_redirect:
                npid = frag_redirect[tr["subject_id"]]
                tr["subject_id"] = npid
                tr["subject_label"] = phrase_info[npid]["label"]
            if tr["object_id"] in frag_redirect:
                npid = frag_redirect[tr["object_id"]]
                tr["object_id"] = npid
                tr["object_label"] = phrase_info[npid]["label"]

    all_nodes: list[dict[str, Any]] = []
    for pinfo in phrase_info.values():
        all_nodes.append(
            {
                **pinfo,
                "chunk_id": "",
                "doc_id": "",
                "status": "active",
                "facets_json": "{}",
            }
        )
    all_nodes.extend(passage_nodes)

    for nd in all_nodes:
        nd["node_hash"] = compute_graph_node_hash(
            node_id=str(nd.get("node_id") or ""),
            node_type=str(nd.get("node_type") or ""),
            label=normalize_cjk_ocr_spaces(str(nd.get("label") or "")),
            embed_model_id=embed_model_id,
            embed_dim=embed_dim,
        )

    node_idx_map = {n["node_id"]: i for i, n in enumerate(all_nodes)}
    # 使用 igraph 校验图结构连通性（无向多跳支撑 PPR）
    g = ig.Graph(n=len(all_nodes), directed=False)
    ig_edges = [
        (node_idx_map[e["src"]], node_idx_map[e["dst"]])
        for e in edge_records
        if e["src"] in node_idx_map and e["dst"] in node_idx_map
    ]
    if ig_edges:
        g.add_edges(ig_edges)

    nodes_tbl = pa.Table.from_pylist(all_nodes)
    edges_tbl = (
        pa.Table.from_pylist(edge_records)
        if edge_records
        else pa.Table.from_pylist(
            [
                {
                    "src": "",
                    "dst": "",
                    "edge_type": "",
                    "predicate": "",
                    "weight": 0.0,
                    "canon_tier": 10,
                    "chunk_id": "",
                }
            ]
        )[:0]
    )
    triples_tbl = (
        pa.Table.from_pylist(triple_records)
        if triple_records
        else pa.Table.from_pylist(
            [
                {
                    "chunk_id": "",
                    "doc_id": "",
                    "canon_tier": 10,
                    "subject_id": "",
                    "subject_label": "",
                    "predicate": "",
                    "object_id": "",
                    "object_label": "",
                    "story_year": 0,
                    "confidence": 0.0,
                }
            ]
        )[:0]
    )

    pq.write_table(nodes_tbl, target_dir / "nodes.parquet")
    pq.write_table(edges_tbl, target_dir / "edges.parquet")
    pq.write_table(triples_tbl, target_dir / "triples.parquet")

    manifest = {
        "schema_version": "2.0",
        "built_at": utc_now_iso(),
        "out_dir": str(target_dir.resolve()),
        "phrase_nodes": len(phrase_info),
        "passage_nodes": len(passage_nodes),
        "total_nodes": g.vcount(),
        "total_edges": g.ecount(),
        "triples_count": len(triple_records),
    }
    (target_dir / "index_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest


def _build_stage2_user_prompt(batch: dict[str, Any]) -> str:
    ent_line = "、".join(batch["entity_names"]) or "（无预设实体，请直接使用规范中文名）"
    lines = [
        f"篇目：{batch['title_cn']}",
        f"【已知规范实体名录】：{ent_line}",
        "【待抽取切片】：",
    ]
    for c in batch["chunks"]:
        lines.append(
            f"--- chunk_id={c['chunk_id']} | section_title={c['section_title_cn']} ---\n"
            f"{c['raw_text']}"
        )
    return "\n".join(lines)


def run_stage2(
    *,
    repo_root: Path,
    runner: JsonLlmRunner,
    budget: BudgetGuard,
    board: LiveStatusBoard,
    max_workers: int = 6,
    dry_run: bool = False,
    retry_missed: bool = True,
    hipporag_out_dir: Path | None = None,
    index_path: Path | None = None,
    ledger_path: Path | None = None,
    enrich_path: Path | None = None,
) -> dict[str, Any]:
    """执行 Stage 2：canon_tier <= 25 高信噪比 OpenIE 抽取并单线程落盘工作态 HippoRAG 2 图谱。"""
    board.reset_timer()
    eff_dry = bool(dry_run or getattr(runner, "dry_run", False))
    index_path = (
        Path(index_path) if index_path else (repo_root / "data" / "derived" / "index_p1.db")
    )
    ledger_path = Path(ledger_path) if ledger_path else (repo_root / "data" / "ledger.db")
    enrich_path = (
        Path(enrich_path)
        if enrich_path
        else (repo_root / "data" / "enrichments" / "enrichments.db")
    )

    existing_triples: dict[str, list[dict[str, Any]]] = {}
    if enrich_path.exists():
        ro_econn = sqlite3.connect(
            f"file:{enrich_path.resolve().as_posix()}?mode=ro", uri=True
        )
        try:
            has_le = (
                ro_econn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='llm_enrichments'"
                ).fetchone()
                is not None
            )
            if has_le:
                for r_hash, p_raw in ro_econn.execute(
                    "SELECT raw_hash, payload_json FROM llm_enrichments "
                    "WHERE task_type = 'openie_triples' AND prompt_ver = ?",
                    (OPENIE_PROMPT_VER,),
                ).fetchall():
                    try:
                        existing_triples[str(r_hash)] = json.loads(p_raw).get("triples") or []
                    except json.JSONDecodeError:
                        existing_triples[str(r_hash)] = []
        finally:
            ro_econn.close()

    with open_ledger_readonly(ledger_path) as lconn:
        canon_names: dict[str, str] = {}
        alias_lookup: dict[str, str] = {}
        for eid, cname, redirect in lconn.execute(
            "SELECT entity_id, canonical_name_cn, merged_into_entity_id FROM entities"
        ).fetchall():
            target_eid = str(redirect or eid)
            canon_names.setdefault(target_eid, str(cname))
            nk = _norm_key(str(cname))
            if nk:
                alias_lookup[nk] = target_eid
        for al_txt, raw_eid in lconn.execute(
            "SELECT alias_text, entity_id FROM entity_aliases"
        ).fetchall():
            nk = _norm_key(str(al_txt))
            if nk and nk not in alias_lookup:
                alias_lookup[nk] = str(raw_eid)

    iconn = sqlite3.connect(f"file:{index_path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        rows = iconn.execute(
            """
            SELECT chunk_id, doc_id, section_id, chunk_order, space_id,
                   raw_hash, canon_tier, status, raw_text, facets_json
            FROM chunks
            WHERE index_in_rag = 1 AND canon_tier <= 25
            ORDER BY doc_id, section_id, chunk_order
            """
        ).fetchall()
    finally:
        iconn.close()

    chunks_meta: dict[str, dict[str, Any]] = {}
    by_section: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    for cid, did, sid, c_ord, sp_id, r_hash, tier, status, raw_txt, f_raw in rows:
        facets = json.loads(f_raw or "{}")
        doc_type = str(facets.get("core.doc_type") or "")
        if doc_type in {"voice", "comic", "media_caption"}:
            continue
        c_obj = {
            "chunk_id": str(cid),
            "doc_id": str(did),
            "section_id": str(sid),
            "chunk_order": int(c_ord),
            "space_id": str(sp_id),
            "raw_hash": str(r_hash),
            "canon_tier": int(tier),
            "status": str(status),
            "work": str(facets.get("core.work") or ""),
            "doc_type": doc_type,
            "title_cn": str(facets.get("core.title_cn") or did),
            "section_title_cn": str(facets.get("core.section_title_cn") or sid),
            "entity_ids": list(facets.get("lore.entity_ids") or []),
            "raw_text": str(raw_txt),
            "facets_json": str(f_raw or "{}"),
        }
        chunks_meta[str(cid)] = c_obj
        by_section[(str(did), str(sid))].append(c_obj)

    grouped_docs: dict[tuple[str, bool], list[dict[str, Any]]] = defaultdict(list)
    for (did, _sid), sec_chunks in by_section.items():
        sec_chunks.sort(key=lambda x: x["chunk_order"])
        first = sec_chunks[0]
        high_val = (
            ":main:" in did
            or first["doc_type"] == "confidential_file"
            or first["work"] in {"rc", "bakery_legacy", "artbook"}
        )
        grouped_docs[(did, high_val)].extend(sec_chunks)

    openie_batches: list[dict[str, Any]] = []
    for (did, high_val), doc_chunks in sorted(grouped_docs.items()):
        doc_chunks.sort(key=lambda x: (x["section_id"], x["chunk_order"]))
        pending = [c for c in doc_chunks if c["raw_hash"] not in existing_triples]
        idx = 0
        b_idx = 0
        while idx < len(pending):
            sub: list[dict[str, Any]] = []
            char_acc = 0
            while idx < len(pending):
                c = pending[idx]
                c_chars = len(c["raw_text"]) + 100
                if sub and (
                    len(sub) >= MAX_CHUNKS_PER_BATCH or char_acc + c_chars > MAX_CHARS_PER_BATCH
                ):
                    break
                sub.append(c)
                char_acc += c_chars
                idx += 1

            linked_names = sorted(
                {canon_names[eid] for c in sub for eid in c["entity_ids"] if eid in canon_names}
            )
            first = sub[0]
            openie_batches.append(
                {
                    "batch_id": f"s2:{did}:{'hv' if high_val else 'std'}:b{b_idx:03d}",
                    "doc_id": did,
                    "doc_type": first["doc_type"],
                    "work": first["work"],
                    "title_cn": first["title_cn"],
                    "high_value": high_val,
                    "entity_names": linked_names[:40],
                    "chunks": sub,
                }
            )
            b_idx += 1

    openie_batches.sort(
        key=lambda b: (
            0 if b["high_value"] else 1,
            0
            if b["doc_type"] == "confidential_file"
            else (1 if b["work"] in {"artbook", "rc", "bakery_legacy"} else 2),
            b["doc_id"],
        )
    )

    if eff_dry:
        est = runner.estimate_workload(
            prompt_chars_list=[
                len(OPENIE_SYSTEM_PROMPT) + len(_build_stage2_user_prompt(b))
                for b in openie_batches
            ],
            chunk_counts=[len(b["chunks"]) for b in openie_batches],
            avg_output_tokens_per_chunk=220,
            repo_root=repo_root,
        )
        est["stage"] = "stage2_openie"
        est["pending_sections"] = len(
            {c["section_id"] for b in openie_batches for c in b["chunks"]}
        )
        est["pending_docs"] = len({b["doc_id"] for b in openie_batches})
        return est

    init_enrichments_db(enrich_path, recreate=False).close()
    econn = sqlite3.connect(str(enrich_path), check_same_thread=False)
    econn.execute("PRAGMA journal_mode = WAL;")

    total_batches = len(openie_batches)
    db_lock = threading.Lock()
    warnings_list: list[str] = []
    missed_chunk_ids: list[str] = []
    completed = 0
    exported = 0
    failed = 0

    def _persist_openie_hits(
        sub_chunks: list[dict[str, Any]],
        by_cid: dict[str, list[dict[str, Any]]],
        used_model: str,
    ) -> list[dict[str, Any]]:
        """仅写入模型明确返回的 chunk_id；严禁为漏返 chunk 写入 triples=[] 永久空缓存。"""
        ts = utc_now_iso()
        missed_local: list[dict[str, Any]] = []
        with db_lock:
            for c in sub_chunks:
                cid = c["chunk_id"]
                if cid not in by_cid:
                    missed_local.append(c)
                    continue
                tr_list = by_cid[cid]
                existing_triples[c["raw_hash"]] = tr_list
                emb_h = compute_embed_hash(
                    raw_hash=c["raw_hash"],
                    space_id=c["space_id"],
                    enrich_version=OPENIE_PROMPT_VER,
                    model_tag=used_model,
                )
                econn.execute(
                    """
                    INSERT OR REPLACE INTO llm_enrichments (
                        raw_hash, task_type, prompt_ver, model_id, payload_json,
                        embed_hash, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        c["raw_hash"],
                        "openie_triples",
                        OPENIE_PROMPT_VER,
                        used_model,
                        json.dumps({"chunk_id": cid, "triples": tr_list}, ensure_ascii=False),
                        emb_h,
                        ts,
                        ts,
                    ),
                )
            econn.commit()
        return missed_local

    def process_openie(batch: dict[str, Any]) -> None:
        sub = batch["chunks"]
        cids = [c["chunk_id"] for c in sub]
        try:
            parsed, used_model, _usage = runner.call_json(
                stage="stage2_openie",
                batch_id=batch["batch_id"],
                system_prompt=OPENIE_SYSTEM_PROMPT,
                user_prompt=_build_stage2_user_prompt(batch),
                high_value=batch["high_value"],
                max_output_tokens=min(16384, 6144 + 420 * len(sub)),
                validator=lambda obj: _validate_openie_payload(cids, obj),
            )
        except (OutputTruncatedError, RuntimeError) as exc:
            if isinstance(exc, (OfflineBatchDeferredError, BudgetHardStopError)):
                raise
            if len(sub) <= 1 or not budget.can_spend_more():
                raise
            mid = len(sub) // 2
            process_openie({**batch, "batch_id": f"{batch['batch_id']}:L", "chunks": sub[:mid]})
            process_openie({**batch, "batch_id": f"{batch['batch_id']}:R", "chunks": sub[mid:]})
            return
        by_cid = {
            str(x["chunk_id"]): (x.get("triples") or [])
            for x in parsed["chunks"]
            if isinstance(x, dict) and x.get("chunk_id")
        }
        missed = _persist_openie_hits(sub, by_cid, used_model)

        # 对漏返切片尝试一次定向重试（仍漏返则绝不落空缓存，留待下次增量续跑）
        if missed and retry_missed and budget.can_spend_more():
            retry_batch = {
                **batch,
                "batch_id": f"{batch['batch_id']}:retry_missed",
                "chunks": missed,
            }
            retry_cids = [c["chunk_id"] for c in missed]
            try:
                r_parsed, r_model, _ = runner.call_json(
                    stage="stage2_openie_retry",
                    batch_id=retry_batch["batch_id"],
                    system_prompt=OPENIE_SYSTEM_PROMPT,
                    user_prompt=_build_stage2_user_prompt(retry_batch),
                    high_value=batch["high_value"],
                    max_output_tokens=min(8192, 2048 + 420 * len(missed)),
                    validator=lambda obj: _validate_openie_payload(retry_cids, obj),
                )
                r_by_cid = {
                    str(x["chunk_id"]): (x.get("triples") or [])
                    for x in r_parsed["chunks"]
                    if isinstance(x, dict) and x.get("chunk_id")
                }
                missed = _persist_openie_hits(missed, r_by_cid, r_model)
            except Exception as exc:
                warnings_list.append(f"s2_retry_missed_fail {batch['batch_id']}: {exc}")

        if missed:
            with db_lock:
                for mc in missed:
                    missed_chunk_ids.append(mc["chunk_id"])
                warnings_list.append(
                    f"s2_missed_chunks {batch['batch_id']}: {[m['chunk_id'] for m in missed]}"
                )

    board.update(
        stage="Stage 2 (OpenIE)",
        status="DEGRADED_SOFT_BUDGET" if budget.soft_downgraded else "RUNNING",
        active_compute=f"{runner.backend_name} {runner.primary_model} / fast={runner.fast_model}",
        completed_batches=0,
        total_batches=total_batches,
        budget=budget,
    )

    eff_workers = max(
        1, min(int(max_workers), int(getattr(runner, "max_concurrency", max_workers)))
    )
    hard_stopped = False
    if budget.can_spend_more() and openie_batches:
        with ThreadPoolExecutor(max_workers=eff_workers) as pool:
            futs = {pool.submit(process_openie, b): b for b in openie_batches}
            for fut in as_completed(futs):
                b = futs[fut]
                try:
                    fut.result()
                    completed += 1
                except OfflineBatchDeferredError:
                    exported += 1
                except BudgetHardStopError:
                    hard_stopped = True
                except Exception as exc:
                    failed += 1
                    warnings_list.append(f"s2_fail {b['batch_id']}: {exc}")

                if (completed + failed) % 50 == 0:
                    if budget.total_cost_usd >= budget.soft_usd and not budget.soft_downgraded:
                        budget.activate_soft_downgrade(
                            f"midrun_spend_ge_{budget.soft_usd:.2f}_usd"
                        )
                    board.update(
                        stage="Stage 2 (OpenIE)",
                        status=(
                            "BUDGET_HARD_STOP"
                            if not budget.can_spend_more()
                            else ("DEGRADED_SOFT_BUDGET" if budget.soft_downgraded else "RUNNING")
                        ),
                        active_compute=(
                            f"{runner.backend_name} {runner.primary_model} / "
                            f"fast={runner.fast_model}"
                        ),
                        completed_batches=completed,
                        total_batches=total_batches,
                        budget=budget,
                        extra={"failed_batches": failed, "missed_chunks": len(missed_chunk_ids)},
                        warnings=warnings_list,
                    )

    econn.close()

    # 若处于离线批处理导出阶段且无本轮完成批次，则跳过重建图谱，等待响应回灌后再建图
    graph_stats: dict[str, Any]
    if exported > 0 and completed == 0:
        graph_stats = {"skipped": True, "reason": "offline_batch_exported"}
    else:
        graph_stats = _build_hipporag_graph(
            repo_root=repo_root,
            chunks_meta=chunks_meta,
            triples_by_hash=existing_triples,
            alias_lookup=alias_lookup,
            canon_names=canon_names,
            out_dir=hipporag_out_dir,
        )
    res = {
        "total_openie_batches": total_batches,
        "completed_batches": completed,
        "exported_batches": exported,
        "failed_batches": failed,
        "missed_chunk_ids": sorted(missed_chunk_ids),
        "hard_stopped": hard_stopped or not budget.can_spend_more(),
        "graph": graph_stats,
    }
    board.update(
        stage="Stage 2 (Graph Ready)" if not res["hard_stopped"] else "Stage 2 (Budget Hard Stop)",
        status="BUDGET_HARD_STOP" if res["hard_stopped"] else "RUNNING",
        active_compute="Vertex + Local Single-Thread igraph",
        completed_batches=completed,
        total_batches=total_batches,
        budget=budget,
        extra=res,
        warnings=warnings_list,
    )
    return res
