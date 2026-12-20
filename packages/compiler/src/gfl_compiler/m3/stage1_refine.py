"""Stage 1：章级批处理语境锚点、三级摘要与显式年份推断（Vertex AI 纯云端 + 确定性零成本模板）。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from gfl_compiler.db.sqlite_store import (
    compute_embed_hash,
    init_enrichments_db,
    init_ledger_db,
    upsert_tag_assertion,
    utc_now_iso,
)
from gfl_compiler.m3.llm_runner import (
    JsonLlmRunner,
    OfflineBatchDeferredError,
    OutputTruncatedError,
)
from gfl_compiler.m3.telemetry import BudgetGuard, BudgetHardStopError, LiveStatusBoard

PROMPT_VER = "s1_v1"
MAX_CHUNKS_PER_BATCH = 12
MAX_CHARS_PER_BATCH = 10500

STAGE1_SYSTEM_PROMPT = (
    "你是《少女前线》系列（少前1/少前2追放/云图计划/逆向坍塌/设定集/早期废案）"
    "的语料档案精炼专家。给定同一篇目内连续的若干章节切片，请严格返回合法 JSON 对象：\n"
    "{\n"
    '  "sections": [\n'
    "    {\n"
    '      "section_id": "原样复制输入中的section_id",\n'
    '      "section_summary_cn": "80-150字中文精要",\n'
    '      "story_year_min": null,\n'
    '      "story_year_max": null,\n'
    '      "year_evidence": null\n'
    "    }\n"
    "  ],\n"
    '  "chunks": [\n'
    "    {\n"
    '      "chunk_id": "原样复制输入的chunk_id",\n'
    '      "context_prefix": "35-70字中文语境定位前缀",\n'
    '      "summary_cn": "50-100字中文高信息密度摘要"\n'
    "    }\n"
    "  ]\n"
    "}\n"
    "规则：\n"
    "1. chunks 数组必须一比一覆盖输入中的所有 chunk_id，禁止漏条或篡改 chunk_id；\n"
    "2. sections 数组覆盖本批涉及的各个 section_id，提供精要与显式年代（无明确线索填 null）；\n"
    "3. 严禁编造年份！仅当正文或章节标题显式给出明确年份/年代线索"
    "（如2062年、2045年、第二次联合作战等）时，"
    "才可填写整数 story_year_min/max 并摘录原文短句至 year_evidence，否则一律填 null；\n"
    "4. 英文/日文/韩文片段务必生成高质量中文 context_prefix 与 summary_cn 以便跨语言检索。"
)


def _deterministic_rule_entry(chunk: dict[str, Any]) -> tuple[str, str]:
    work = str(chunk["work"]).upper()
    doc_type = str(chunk["doc_type"])
    title_cn = str(chunk["title_cn"])
    sec_title = str(chunk["section_title_cn"])
    facets = chunk["facets"]
    raw_txt = str(chunk["raw_text"]).strip()
    snippet = " ".join(raw_txt.splitlines())[:110].strip()

    if doc_type == "voice":
        vcat = str(facets.get("lore.voice_category") or "角色语音")
        prefix = f"[{work} 官方语音 | {sec_title} · {vcat}] 角色日常、战斗或好感交互台词汇编。"
        summary = f"{sec_title}（{vcat}）：{snippet}"[:130]
        return prefix, summary
    if doc_type == "media_caption":
        itype = str(facets.get("lore.image_type") or facets.get("lore.media_type") or "情报图")
        prefix = f"[早期泄露设定图 | {itype}] 视觉解析图注与战役/地理信息考据摘要。"
        summary = snippet[:130]
        return prefix, summary
    prefix = f"[{work} 图鉴词条 | {title_cn} · {sec_title}] 官方背景设定与世界观术语词条。"
    summary = f"{sec_title}：{snippet}"[:130]
    return prefix, summary


def _is_high_value_batch(doc_id: str, work: str, doc_type: str, canon_tier: int) -> bool:
    if doc_type == "confidential_file":
        return True
    if work in {"rc", "bakery_legacy", "artbook"} and canon_tier <= 25:
        return True
    return bool(":main:" in doc_id and canon_tier <= 25)


def _validate_stage1_payload(expected_cids: list[str], payload: dict[str, Any]) -> None:
    items = payload.get("chunks")
    if not isinstance(items, list) or not items:
        raise ValueError("chunks 必须为非空列表")
    got = {str(x.get("chunk_id") or "") for x in items if isinstance(x, dict)}
    missing = [cid for cid in expected_cids if cid not in got]
    if missing:
        raise ValueError(f"漏返 chunk_id: {missing[:3]} (共缺 {len(missing)} 个)")
    for x in items:
        if (
            not str(x.get("context_prefix") or "").strip()
            or not str(x.get("summary_cn") or "").strip()
        ):
            raise ValueError(f"存在空 context_prefix 或 summary_cn: {x.get('chunk_id')}")


def _merge_section_summary_values(
    old_sum: str,
    old_ymin: int | None,
    old_ymax: int | None,
    old_yev: str | None,
    new_sum: str,
    new_ymin: int | None,
    new_ymax: int | None,
    new_yev: str | None,
) -> tuple[str, int | None, int | None, str | None]:
    """跨 batch 合并同 section_id 的章节摘要与年份证据，防止后批覆写前批。"""
    s_old = (old_sum or "").strip()
    s_new = (new_sum or "").strip()
    if not s_old:
        merged_sum = s_new
    elif not s_new or s_new in s_old:
        merged_sum = s_old
    elif s_old in s_new:
        merged_sum = s_new
    else:
        merged_sum = f"{s_old}；{s_new}"[:500]

    mins = [v for v in (old_ymin, new_ymin) if isinstance(v, int)]
    maxs = [v for v in (old_ymax, new_ymax) if isinstance(v, int)]
    merged_ymin = min(mins) if mins else None
    merged_ymax = max(maxs) if maxs else merged_ymin

    ev_parts: list[str] = []
    for raw_ev in (old_yev, new_yev):
        for seg in str(raw_ev or "").split(" | "):
            seg_c = seg.strip()
            if seg_c and seg_c not in ev_parts:
                ev_parts.append(seg_c)
    merged_yev = " | ".join(ev_parts)[:400] if ev_parts else None
    return merged_sum, merged_ymin, merged_ymax, merged_yev


def _build_stage1_user_prompt(batch: dict[str, Any]) -> str:
    lines = [
        f"作品：{batch['work']} | 体裁：{batch['doc_type']} | 信源Tier：{batch['canon_tier']}",
        f"篇目：{batch['title_cn']}",
    ]
    if batch["prev_hint"]:
        lines.append(f"【前情衔接参考】：{batch['prev_hint']}")
    lines.append("【待精炼切片列表】：")
    for c in batch["chunks"]:
        lines.append(
            f"--- chunk_id={c['chunk_id']} | section_id={c['section_id']} | "
            f"section_title={c['section_title_cn']} (lang={c['lang_primary']}) ---\n"
            f"{c['raw_text']}"
        )
    return "\n".join(lines)


def run_stage1(
    *,
    repo_root: Path,
    runner: JsonLlmRunner,
    budget: BudgetGuard,
    board: LiveStatusBoard,
    max_workers: int = 6,
    dry_run: bool = False,
    index_path: Path | None = None,
    enrich_path: Path | None = None,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """执行 Stage 1：确定性零成本模板 + 3 册自动冒烟自检 + 全量章级 LLM 精炼。"""
    board.reset_timer()
    eff_dry = bool(dry_run or getattr(runner, "dry_run", False))
    index_path = (
        Path(index_path) if index_path else (repo_root / "data" / "derived" / "index_p1.db")
    )
    enrich_path = (
        Path(enrich_path)
        if enrich_path
        else (repo_root / "data" / "enrichments" / "enrichments.db")
    )
    ledger_path = Path(ledger_path) if ledger_path else (repo_root / "data" / "ledger.db")

    done_hashes: set[str] = set()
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
                done_hashes = {
                    str(r[0])
                    for r in ro_econn.execute(
                        "SELECT raw_hash FROM llm_enrichments "
                        "WHERE task_type = 'chunk_refine' AND prompt_ver = ?",
                        (PROMPT_VER,),
                    ).fetchall()
                }
        finally:
            ro_econn.close()

    iconn = sqlite3.connect(f"file:{index_path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        rows = iconn.execute(
            """
            SELECT chunk_id, doc_id, section_id, chunk_order, space_id,
                   raw_hash, canon_tier, raw_text, char_count, facets_json
            FROM chunks
            WHERE index_in_rag = 1
            ORDER BY doc_id, section_id, chunk_order
            """
        ).fetchall()
    finally:
        iconn.close()

    rule_chunks: list[dict[str, Any]] = []
    llm_sections: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    for cid, did, sid, c_ord, sp_id, r_hash, tier, raw_txt, c_len, f_raw in rows:
        facets = json.loads(f_raw or "{}")
        work = str(facets.get("core.work") or "")
        doc_type = str(facets.get("core.doc_type") or "")
        title_cn = str(facets.get("core.title_cn") or did)
        sec_title = str(facets.get("core.section_title_cn") or sid)
        lang_primary = str(facets.get("core.lang_primary") or "zh")
        item = {
            "chunk_id": str(cid),
            "doc_id": str(did),
            "section_id": str(sid),
            "chunk_order": int(c_ord),
            "space_id": str(sp_id),
            "raw_hash": str(r_hash),
            "canon_tier": int(tier),
            "raw_text": str(raw_txt),
            "char_count": int(c_len),
            "work": work,
            "doc_type": doc_type,
            "title_cn": title_cn,
            "section_title_cn": sec_title,
            "lang_primary": lang_primary,
            "facets": facets,
        }
        if doc_type in {"voice", "media_caption"} or (doc_type == "codex" and int(c_len) < 200):
            rule_chunks.append(item)
        else:
            llm_sections[(str(did), str(sid))].append(item)

    # 1) 提前组装 LLM 批处理列表，便于 dry_run 零写入即刻返回成本预估
    grouped_docs: dict[tuple[str, bool], list[dict[str, Any]]] = defaultdict(list)
    for (_did, _sid), sec_chunks in llm_sections.items():
        sec_chunks.sort(key=lambda x: x["chunk_order"])
        for c in sec_chunks:
            hv = _is_high_value_batch(c["doc_id"], c["work"], c["doc_type"], c["canon_tier"])
            grouped_docs[(c["doc_id"], hv)].append(c)

    all_batches: list[dict[str, Any]] = []
    for (did, high_val), doc_chunks in sorted(grouped_docs.items()):
        doc_chunks.sort(key=lambda x: (x["section_id"], x["chunk_order"]))
        pending_chunks = [c for c in doc_chunks if c["raw_hash"] not in done_hashes]
        idx = 0
        b_idx = 0
        while idx < len(pending_chunks):
            sub: list[dict[str, Any]] = []
            char_acc = 0
            while idx < len(pending_chunks):
                c = pending_chunks[idx]
                c_chars = len(c["raw_text"]) + 120
                if sub and (
                    len(sub) >= MAX_CHUNKS_PER_BATCH or char_acc + c_chars > MAX_CHARS_PER_BATCH
                ):
                    break
                sub.append(c)
                char_acc += c_chars
                idx += 1

            first = sub[0]
            prev_hint = ""
            # 若本批首个切片在原 doc 中紧接前一个同章切片，则注入 200 字前情衔接
            pos_in_doc = doc_chunks.index(first)
            if pos_in_doc > 0 and doc_chunks[pos_in_doc - 1]["section_id"] == first["section_id"]:
                prev_hint = doc_chunks[pos_in_doc - 1]["raw_text"][-200:].strip()

            all_batches.append(
                {
                    "batch_id": f"s1:{did}:{'hv' if high_val else 'std'}:b{b_idx:03d}",
                    "doc_id": did,
                    "work": first["work"],
                    "doc_type": first["doc_type"],
                    "canon_tier": first["canon_tier"],
                    "title_cn": first["title_cn"],
                    "high_value": high_val,
                    "prev_hint": prev_hint,
                    "chunks": sub,
                }
            )
            b_idx += 1

    pending_rule_count = sum(1 for ch in rule_chunks if ch["raw_hash"] not in done_hashes)
    if eff_dry:
        est = runner.estimate_workload(
            prompt_chars_list=[
                len(STAGE1_SYSTEM_PROMPT) + len(_build_stage1_user_prompt(b)) for b in all_batches
            ],
            chunk_counts=[len(b["chunks"]) for b in all_batches],
            avg_output_tokens_per_chunk=160,
            repo_root=repo_root,
        )
        est["stage"] = "stage1_refine"
        est["rule_chunks_pending"] = pending_rule_count
        est["pending_sections"] = len({c["section_id"] for b in all_batches for c in b["chunks"]})
        est["pending_docs"] = len({b["doc_id"] for b in all_batches})
        return est

    init_enrichments_db(enrich_path, recreate=False).close()
    econn = sqlite3.connect(str(enrich_path), check_same_thread=False)
    econn.execute("PRAGMA journal_mode = WAL;")

    # 2) 确定性零成本模板落盘
    now = utc_now_iso()
    rule_written = 0
    for ch in rule_chunks:
        if ch["raw_hash"] in done_hashes:
            continue
        ctx_prefix, sum_cn = _deterministic_rule_entry(ch)
        emb_h = compute_embed_hash(
            raw_hash=ch["raw_hash"],
            space_id=ch["space_id"],
            enrich_version=PROMPT_VER,
            model_tag="rule_v1",
            chunk_summary=sum_cn,
            chunk_keywords_json="[]",
        )
        payload = {
            "chunk_id": ch["chunk_id"],
            "context_prefix": ctx_prefix,
            "summary_cn": sum_cn,
            "section_summary_cn": sum_cn,
        }
        econn.execute(
            """
            INSERT OR REPLACE INTO llm_enrichments (
                raw_hash, task_type, prompt_ver, model_id,
                payload_json, embed_hash, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ch["raw_hash"],
                "chunk_refine",
                PROMPT_VER,
                "rule_v1",
                json.dumps(payload, ensure_ascii=False),
                emb_h,
                now,
                now,
            ),
        )
        econn.execute(
            """
            INSERT OR REPLACE INTO chunk_enrichments (
                raw_hash, entity_ids_json, jieba_tokens, chunk_summary,
                chunk_keywords_json, model_tag, enrich_version, embed_hash, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ch["raw_hash"],
                json.dumps(ch["facets"].get("lore.entity_ids") or [], ensure_ascii=False),
                "",
                sum_cn,
                "[]",
                "rule_v1",
                PROMPT_VER,
                emb_h,
                now,
            ),
        )
        done_hashes.add(ch["raw_hash"])
        rule_written += 1
    econn.commit()

    total_batches = len(all_batches)
    db_lock = threading.Lock()
    warnings_list: list[str] = []
    completed_batches = 0
    exported_batches = 0
    failed_batches = 0
    smoke_stats: dict[str, Any] = {}

    def process_batch(batch: dict[str, Any]) -> dict[str, Any]:
        sub_chunks = batch["chunks"]
        cids = [c["chunk_id"] for c in sub_chunks]
        user_prompt = _build_stage1_user_prompt(batch)

        try:
            parsed, used_model, usage = runner.call_json(
                stage="stage1_refine",
                batch_id=batch["batch_id"],
                system_prompt=STAGE1_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                high_value=batch["high_value"],
                max_output_tokens=min(16384, 6144 + 320 * len(sub_chunks)),
                validator=lambda obj: _validate_stage1_payload(cids, obj),
            )
        except (OutputTruncatedError, RuntimeError) as exc:
            if isinstance(exc, (OfflineBatchDeferredError, BudgetHardStopError)):
                raise
            if len(sub_chunks) <= 1 or not budget.can_spend_more():
                raise
            mid = len(sub_chunks) // 2
            left_b = {**batch, "batch_id": f"{batch['batch_id']}:L", "chunks": sub_chunks[:mid]}
            right_b = {**batch, "batch_id": f"{batch['batch_id']}:R", "chunks": sub_chunks[mid:]}
            res_l = process_batch(left_b)
            res_r = process_batch(right_b)
            return {
                "model": res_r["model"],
                "usage": {
                    "cost_usd": float(res_l["usage"].get("cost_usd", 0.0))
                    + float(res_r["usage"].get("cost_usd", 0.0))
                },
            }

        by_cid = {str(x["chunk_id"]): x for x in parsed["chunks"]}
        sec_map: dict[str, dict[str, Any]] = {}
        for sx in parsed.get("sections") or []:
            if isinstance(sx, dict) and sx.get("section_id"):
                sec_map[str(sx["section_id"])] = sx
        ts = utc_now_iso()

        # 按 section_id 聚合切片摘要，缺失 section 条目时自动合成
        chunks_by_sec: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for c in sub_chunks:
            chunks_by_sec[c["section_id"]].append(c)

        sec_resolved: dict[str, tuple[str, int | None, int | None, str | None]] = {}
        fallback_sec_sum = str(parsed.get("section_summary_cn") or "").strip()
        for sid, s_list in chunks_by_sec.items():
            s_info = sec_map.get(sid) or {}
            s_sum = str(s_info.get("section_summary_cn") or fallback_sec_sum or "").strip()
            if not s_sum:
                s_sum = "；".join(
                    str(by_cid[ch["chunk_id"]]["summary_cn"]).strip() for ch in s_list[:3]
                )[:220]
            y_min = (
                s_info.get("story_year_min")
                if isinstance(s_info.get("story_year_min"), int)
                else None
            )
            y_max = (
                s_info.get("story_year_max")
                if isinstance(s_info.get("story_year_max"), int)
                else None
            )
            y_ev = str(s_info.get("year_evidence") or "").strip() or None
            sec_resolved[sid] = (s_sum, y_min, y_max, y_ev)

        with db_lock:
            for c in sub_chunks:
                item = by_cid[c["chunk_id"]]
                ctx_p = str(item["context_prefix"]).strip()
                sum_c = str(item["summary_cn"]).strip()
                sec_sum = sec_resolved[c["section_id"]][0]
                emb_h = compute_embed_hash(
                    raw_hash=c["raw_hash"],
                    space_id=c["space_id"],
                    enrich_version=PROMPT_VER,
                    model_tag=used_model,
                    chunk_summary=sum_c,
                    chunk_keywords_json="[]",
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
                        "chunk_refine",
                        PROMPT_VER,
                        used_model,
                        json.dumps(
                            {
                                "chunk_id": c["chunk_id"],
                                "context_prefix": ctx_p,
                                "summary_cn": sum_c,
                                "section_summary_cn": sec_sum,
                            },
                            ensure_ascii=False,
                        ),
                        emb_h,
                        ts,
                        ts,
                    ),
                )
                econn.execute(
                    """
                    INSERT OR REPLACE INTO chunk_enrichments (
                        raw_hash, entity_ids_json, jieba_tokens, chunk_summary,
                        chunk_keywords_json, model_tag, enrich_version, embed_hash, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        c["raw_hash"],
                        json.dumps(c["facets"].get("lore.entity_ids") or [], ensure_ascii=False),
                        "",
                        sum_c,
                        "[]",
                        used_model,
                        PROMPT_VER,
                        emb_h,
                        ts,
                    ),
                )
            for sid, (s_sum, y_min, y_max, y_ev) in sec_resolved.items():
                prev_row = econn.execute(
                    """
                    SELECT summary_cn, story_year_min, story_year_max, year_evidence
                    FROM section_doc_summaries
                    WHERE target_level = 'section' AND target_id = ? AND prompt_ver = ?
                    """,
                    (sid, PROMPT_VER),
                ).fetchone()
                if prev_row is not None:
                    s_sum, y_min, y_max, y_ev = _merge_section_summary_values(
                        str(prev_row[0] or ""),
                        prev_row[1] if isinstance(prev_row[1], int) else None,
                        prev_row[2] if isinstance(prev_row[2], int) else None,
                        str(prev_row[3]) if prev_row[3] is not None else None,
                        s_sum,
                        y_min,
                        y_max,
                        y_ev,
                    )
                econn.execute(
                    """
                    INSERT OR REPLACE INTO section_doc_summaries (
                        target_level, target_id, prompt_ver, model_id,
                        summary_cn, story_year_min, story_year_max, year_evidence, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "section",
                        sid,
                        PROMPT_VER,
                        used_model,
                        s_sum,
                        y_min,
                        y_max,
                        y_ev,
                        ts,
                    ),
                )
            econn.commit()

        return {"model": used_model, "usage": usage}

    # 3) 3 册自动冒烟自检（gfl1:main:g1-ep-10.5, gfl2:main:g2-main-2, artbook:v3:cn）
    smoke_targets = ("gfl1:main:g1-ep-10.5", "gfl2:main:g2-main-2", "artbook:v3:cn")
    smoke_batches: list[dict[str, Any]] = []
    remaining_batches: list[dict[str, Any]] = []
    picked_docs: set[str] = set()
    for b in all_batches:
        if b["doc_id"] in smoke_targets and b["doc_id"] not in picked_docs:
            smoke_batches.append(b)
            picked_docs.add(b["doc_id"])
        else:
            remaining_batches.append(b)

    board.update(
        stage="Stage 1 (3-Book Smoke Check)",
        status="RUNNING",
        active_compute=f"Vertex {runner.primary_model} (batch_api={runner.batch_available})",
        completed_batches=0,
        total_batches=total_batches,
        budget=budget,
        extra={"rule_written": rule_written, "pending_llm_batches": total_batches},
    )

    smoke_ok = 0
    smoke_cost = 0.0
    if smoke_batches:
        with ThreadPoolExecutor(max_workers=len(smoke_batches)) as smoke_pool:
            futs = {smoke_pool.submit(process_batch, sb): sb for sb in smoke_batches}
            for fut in as_completed(futs):
                sb = futs[fut]
                try:
                    res = fut.result()
                    smoke_ok += 1
                    completed_batches += 1
                    smoke_cost += float(res["usage"].get("cost_usd", 0.0))
                except OfflineBatchDeferredError:
                    exported_batches += 1
                except BudgetHardStopError:
                    break
                except Exception as exc:
                    failed_batches += 1
                    warnings_list.append(f"smoke_fail {sb['batch_id']}: {exc}")

    remaining_batches.sort(
        key=lambda b: (
            0 if b["high_value"] else 1,
            0 if b["doc_type"] == "confidential_file" else 1,
            b["canon_tier"],
            b["doc_id"],
        )
    )

    if smoke_batches:
        avg_smoke_cost = smoke_cost / max(1, smoke_ok)
        est_s1_cost = avg_smoke_cost * len(all_batches)
        est_total_s1_s2 = est_s1_cost * 1.65
        smoke_stats = {
            "smoke_batches": len(smoke_batches),
            "smoke_passed": smoke_ok,
            "smoke_cost_usd": round(smoke_cost, 4),
            "extrapolated_s1_s2_usd": round(est_total_s1_s2, 2),
        }
        if est_total_s1_s2 > budget.soft_usd:
            budget.activate_soft_downgrade(
                f"smoke_extrapolation_{est_total_s1_s2:.2f}_gt_{budget.soft_usd:.0f}"
            )
        board.update(
            stage="Stage 1 (Full Run)",
            status="DEGRADED_SOFT_BUDGET" if budget.soft_downgraded else "RUNNING",
            active_compute=f"Vertex {runner.primary_model} / fast={runner.fast_model}",
            completed_batches=completed_batches,
            total_batches=total_batches,
            budget=budget,
            extra=smoke_stats,
            warnings=warnings_list,
        )

    # 4) 全量并发执行剩余批次（按 runner.max_concurrency 上限控制）
    eff_workers = max(
        1, min(int(max_workers), int(getattr(runner, "max_concurrency", max_workers)))
    )
    hard_stopped = False
    if budget.can_spend_more() and remaining_batches:
        with ThreadPoolExecutor(max_workers=eff_workers) as pool:
            futs = {pool.submit(process_batch, b): b for b in remaining_batches}
            for fut in as_completed(futs):
                b = futs[fut]
                try:
                    fut.result()
                    completed_batches += 1
                except OfflineBatchDeferredError:
                    exported_batches += 1
                except BudgetHardStopError:
                    hard_stopped = True
                except Exception as exc:
                    failed_batches += 1
                    warnings_list.append(f"s1_fail {b['batch_id']}: {exc}")

                if (completed_batches + failed_batches) % 50 == 0:
                    if budget.total_cost_usd >= budget.soft_usd and not budget.soft_downgraded:
                        budget.activate_soft_downgrade(
                            f"midrun_spend_ge_{budget.soft_usd:.2f}_usd"
                        )
                    board.update(
                        stage="Stage 1 (Full Run)",
                        status=(
                            "BUDGET_HARD_STOP"
                            if not budget.can_spend_more()
                            else ("DEGRADED_SOFT_BUDGET" if budget.soft_downgraded else "RUNNING")
                        ),
                        active_compute=f"Vertex {runner.primary_model} / fast={runner.fast_model}",
                        completed_batches=completed_batches,
                        total_batches=total_batches,
                        budget=budget,
                        extra={"failed_batches": failed_batches, **smoke_stats},
                        warnings=warnings_list,
                    )

    # 5) 汇总 doc_summary_cn 并向 ledger.db 回填低优先级显式推断年份断言
    sec_rows = econn.execute(
        """
        SELECT target_id, summary_cn, story_year_min, story_year_max, year_evidence, model_id
        FROM section_doc_summaries
        WHERE target_level = 'section' AND prompt_ver = ?
        ORDER BY target_id
        """,
        (PROMPT_VER,),
    ).fetchall()

    iconn = sqlite3.connect(f"file:{index_path.resolve().as_posix()}?mode=ro", uri=True)
    sec_to_doc = {
        str(r[0]): str(r[1])
        for r in iconn.execute("SELECT DISTINCT section_id, doc_id FROM chunks").fetchall()
    }
    iconn.close()

    doc_secs: dict[str, list[tuple[str, int | None, int | None, str | None, str]]] = defaultdict(
        list
    )
    for sid, s_sum, y_min, y_max, y_ev, mid in sec_rows:
        did = sec_to_doc.get(str(sid))
        if did:
            doc_secs[did].append((str(s_sum), y_min, y_max, y_ev, str(mid)))

    lconn = init_ledger_db(ledger_path, recreate=False)
    official_year_docs = {
        str(r[0])
        for r in lconn.execute(
            "SELECT target_id FROM tag_assertions WHERE target_table = 'documents' "
            "AND tag_name = 'core.story_year_min' AND active = 1 AND priority > 50"
        ).fetchall()
    }

    now = utc_now_iso()
    inferred_year_docs = 0
    for did, items in doc_secs.items():
        combined_sum = "；".join(x[0] for x in items[:5])[:500]
        yrs_min = [x[1] for x in items if isinstance(x[1], int) and 1900 <= x[1] <= 2120]
        yrs_max = [x[2] for x in items if isinstance(x[2], int) and 1900 <= x[2] <= 2120]
        d_ymin = min(yrs_min) if yrs_min else None
        d_ymax = max(yrs_max) if yrs_max else d_ymin
        d_ev = next((x[3] for x in items if x[3]), None)
        econn.execute(
            """
            INSERT OR REPLACE INTO section_doc_summaries (
                target_level, target_id, prompt_ver, model_id,
                summary_cn, story_year_min, story_year_max, year_evidence, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("doc", did, PROMPT_VER, items[0][4], combined_sum, d_ymin, d_ymax, d_ev, now),
        )
        if d_ymin is not None and did not in official_year_docs:
            upsert_tag_assertion(
                lconn,
                assertion_id=f"assert:m3:doc:{did}:core.story_year_min",
                target_table="documents",
                target_id=did,
                tag_name="core.story_year_min",
                tag_value=int(d_ymin),
                source="m3_llm_inferred",
                priority=50,
                reason=str(d_ev or "Stage 1 explicit timeline clue"),
            )
            upsert_tag_assertion(
                lconn,
                assertion_id=f"assert:m3:doc:{did}:core.story_year_max",
                target_table="documents",
                target_id=did,
                tag_name="core.story_year_max",
                tag_value=int(d_ymax or d_ymin),
                source="m3_llm_inferred",
                priority=50,
                reason=str(d_ev or "Stage 1 explicit timeline clue"),
            )
            upsert_tag_assertion(
                lconn,
                assertion_id=f"assert:m3:doc:{did}:core.story_year_source",
                target_table="documents",
                target_id=did,
                tag_name="core.story_year_source",
                tag_value="m3_llm_inferred",
                source="m3_llm_inferred",
                priority=50,
            )
            inferred_year_docs += 1
    lconn.commit()
    lconn.close()
    econn.commit()
    econn.close()

    res_summary = {
        "rule_written": rule_written,
        "total_llm_batches": total_batches,
        "completed_batches": completed_batches,
        "exported_batches": exported_batches,
        "failed_batches": failed_batches,
        "inferred_year_docs": inferred_year_docs,
        "hard_stopped": hard_stopped or not budget.can_spend_more(),
        "smoke": smoke_stats,
    }
    board.update(
        stage="Stage 1 (Done)" if not res_summary["hard_stopped"] else "Stage 1 (Budget Hard Stop)",
        status="BUDGET_HARD_STOP" if res_summary["hard_stopped"] else "RUNNING",
        active_compute=f"Vertex {runner.primary_model} / fast={runner.fast_model}",
        completed_batches=completed_batches,
        total_batches=total_batches,
        budget=budget,
        extra=res_summary,
        warnings=warnings_list,
    )
    time.sleep(0.2)
    return res_summary
