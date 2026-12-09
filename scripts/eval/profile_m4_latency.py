"""分阶段剖析 MultiSpaceEngine 全链路混合检索延迟（诊断 RTX 5070 边车瓶颈）。"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import numpy as np

from gfl_engine import MultiSpaceEngine

REPO_ROOT = Path(__file__).resolve().parents[2]


def _query_vram_mb() -> dict[str, int]:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.free,memory.total",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=5,
        ).strip()
        u, f, t = (int(x.strip()) for x in out.splitlines()[0].split(","))
        return {"used_mb": u, "free_mb": f, "total_mb": t}
    except Exception:
        return {}


def main() -> None:
    parser = argparse.ArgumentParser(description="分阶段剖析 M4/WO-08 混合检索延迟")
    parser.add_argument("--embed-url", type=str, default="http://127.0.0.1:18081/v1")
    parser.add_argument("--rerank-url", type=str, default="http://127.0.0.1:18082")
    parser.add_argument(
        "--out",
        type=Path,
        default=REPO_ROOT / "data" / "derived" / "wo08_latency_profile.json",
    )
    args = parser.parse_args()

    eng = MultiSpaceEngine(
        spaces_config_path=REPO_ROOT / "config" / "spaces.yaml",
        repo_root=REPO_ROOT,
        embed_url=args.embed_url,
        rerank_url=args.rerank_url,
    )
    # 预热一次（加载 HippoRAG 图谱 Parquet 与 LanceDB）
    _ = eng.search_lore("蝴蝶事件", mode="hybrid", canon_max_tier=25, limit=5)

    queries = [
        ("BM-01", "蝴蝶事件 莱娅 铁血叛乱", 25),
        ("BM-03", "第三次世界大战 2045 2051 设定", 25),
        ("BM-07", "解包 废案 设定", 25),
        ("BM-12", "蓝蝶契约 2085年 SEED计划 蝴蝶事件", 30),
    ]

    stage_rows: list[dict[str, Any]] = []
    assert eng.p1 is not None
    for qid, q, tier in queries:
        t0 = time.perf_counter()
        e1 = eng.p1.search_lexical(q, canon_max_tier=tier, limit=12, max_tokens=8000)
        ms_p1 = (time.perf_counter() - t0) * 1000.0

        t0 = time.perf_counter()
        q_vec, emb_err = eng.embedder.embed_query(q)
        ms_emb = (time.perf_counter() - t0) * 1000.0

        ms_p2 = 0.0
        p2_hits = []
        if eng.p2 is not None and q_vec is not None:
            t0 = time.perf_counter()
            e2 = eng.p2.search_vector(q, q_vec, canon_max_tier=tier, limit=12, max_tokens=8000)
            ms_p2 = (time.perf_counter() - t0) * 1000.0
            p2_hits = e2.payload

        ms_p3 = 0.0
        p3_hits = []
        if eng.p3 is not None:
            t0 = time.perf_counter()
            e3 = eng.p3.search_graph(
                q, query_vec=q_vec, canon_max_tier=tier, limit=12, max_tokens=8000
            )
            ms_p3 = (time.perf_counter() - t0) * 1000.0
            p3_hits = e3.payload

        t0 = time.perf_counter()
        priv_lists = [
            eng._search_private_space(sp_id, sdir, q, limit=5)
            for sp_id, sdir in eng.private_spaces.items()
        ]
        ms_priv = (time.perf_counter() - t0) * 1000.0

        pillar_lists = [e1.payload, p2_hits, p3_hits] + [pl for pl in priv_lists if pl]
        merged_reg = eng._merged_tag_registry()
        t0 = time.perf_counter()
        rr_hits, rr_deg = eng.reranker.rerank(q, pillar_lists, limit=10)
        ms_rerank = (time.perf_counter() - t0) * 1000.0

        t0 = time.perf_counter()
        overlaid = eng._apply_hot_overlay(rr_hits, merged_reg)
        _ = eng._collect_tag_definitions(overlaid[:5], merged_reg)
        ms_overlay = (time.perf_counter() - t0) * 1000.0

        # 实测端到端 MultiSpaceEngine.search_lore（含并发优化）
        t0 = time.perf_counter()
        e2e = eng.search_lore(q, mode="hybrid", canon_max_tier=tier, limit=5)
        ms_e2e = (time.perf_counter() - t0) * 1000.0

        stage_rows.append(
            {
                "id": qid,
                "p1_fts_ms": round(ms_p1, 1),
                "embed_http_ms": round(ms_emb, 1),
                "p2_lance_ms": round(ms_p2, 1),
                "p3_hipporag_ms": round(ms_p3, 1),
                "private_fts_ms": round(ms_priv, 1),
                "rerank_http_ms": round(ms_rerank, 1),
                "overlay_reflect_ms": round(ms_overlay, 1),
                "e2e_search_lore_ms": round(ms_e2e, 1),
                "degraded": bool(emb_err or rr_deg or e2e.bonus_signals.degraded_modes),
                "degraded_modes": e2e.bonus_signals.degraded_modes,
            }
        )

    summary = {
        "vram": _query_vram_mb(),
        "p50_e2e_ms": round(
            float(np.percentile([r["e2e_search_lore_ms"] for r in stage_rows], 50)), 1
        ),
        "p50_rerank_ms": round(
            float(np.percentile([r["rerank_http_ms"] for r in stage_rows], 50)), 1
        ),
        "p50_p3_graph_ms": round(
            float(np.percentile([r["p3_hipporag_ms"] for r in stage_rows], 50)), 1
        ),
        "p50_embed_ms": round(
            float(np.percentile([r["embed_http_ms"] for r in stage_rows], 50)), 1
        ),
        "stages": stage_rows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
