"""WO-11 统一自动化评测与分阶段性能剖析引擎（支持桌面端 full / balanced）。"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import math
import re
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

from gfl_engine import MultiSpaceEngine
from gfl_engine.envelope import SearchEnvelope, estimate_tokens

REPO_ROOT = Path(__file__).resolve().parents[2]
EVAL_JSON = REPO_ROOT / "data" / "eval" / "golden_eval_set_v1.json"
EVAL_SHA = REPO_ROOT / "data" / "eval" / "golden_eval_set_v1.sha256"
SIDECAR_SCRIPT = REPO_ROOT / "scripts" / "local_inference" / "sidecar.py"


def _verify_frozen_eval_sha() -> str:
    expected = EVAL_SHA.read_text(encoding="utf-8").strip().splitlines()[0].strip()
    actual = hashlib.sha256(EVAL_JSON.read_bytes()).hexdigest()
    if actual != expected:
        raise RuntimeError(
            f"黄金评测集 SHA-256 校验失败！expected={expected}, actual={actual}。"
            "Phase 2 优化期间严禁篡改已冻结的评测集！"
        )
    return actual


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


class _ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def _get_process_rss_mb(pid: int | None = None) -> dict[str, float]:
    """跨平台获取当前进程或指定 PID 的当前/峰值 RSS（MiB）。"""
    if sys.platform == "win32":
        import ctypes.wintypes as wt

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wt.HANDLE
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = wt.HANDLE
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        k32.K32GetProcessMemoryInfo.argtypes = [
            wt.HANDLE,
            ctypes.POINTER(_ProcessMemoryCounters),
            wt.DWORD,
        ]
        k32.K32GetProcessMemoryInfo.restype = wt.BOOL

        handle = (
            k32.OpenProcess(0x0400 | 0x0010, False, int(pid))
            if pid is not None
            else k32.GetCurrentProcess()
        )
        if not handle:
            return {"rss_mb": 0.0, "peak_rss_mb": 0.0}
        try:
            pmc = _ProcessMemoryCounters()
            pmc.cb = ctypes.sizeof(_ProcessMemoryCounters)
            if k32.K32GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                return {
                    "rss_mb": round(pmc.WorkingSetSize / (1024 * 1024), 2),
                    "peak_rss_mb": round(pmc.PeakWorkingSetSize / (1024 * 1024), 2),
                }
        finally:
            if pid is not None:
                k32.CloseHandle(handle)
        return {"rss_mb": 0.0, "peak_rss_mb": 0.0}

    # Linux / macOS / Termux
    import resource

    usage = resource.getrusage(resource.RUSAGE_SELF)
    rss = float(usage.ru_maxrss) / 1024.0
    if pid is not None:
        status_p = Path(f"/proc/{pid}/status")
        if status_p.exists():
            for line in status_p.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("VmRSS:"):
                    kb = int(line.split()[1])
                    return {"rss_mb": round(kb / 1024.0, 2), "peak_rss_mb": round(kb / 1024.0, 2)}
    return {"rss_mb": round(rss, 2), "peak_rss_mb": round(rss, 2)}


def _read_sidecar_pids() -> dict[str, int]:
    log_dir = REPO_ROOT / "data" / "derived" / "sidecar_logs"
    out: dict[str, int] = {}
    for role in ("rerank", "embed"):
        pf = log_dir / f"{role}.pid"
        if pf.exists():
            txt = pf.read_text(encoding="ascii", errors="ignore").strip()
            if txt.isdigit():
                out[role] = int(txt)
    return out


class _StageProfiler:
    """线程安全地对 MultiSpaceEngine 内部只读阶段注入毫秒级计时，不改变任何逻辑。"""

    def __init__(self, eng: MultiSpaceEngine) -> None:
        self._lock = threading.Lock()
        self._timings: dict[str, float] = {}
        self._patch(eng)

    def reset(self) -> None:
        with self._lock:
            self._timings = {}

    def snapshot(self) -> dict[str, float]:
        with self._lock:
            return dict(self._timings)

    def _rec(self, key: str, ms: float) -> None:
        with self._lock:
            self._timings[key] = round(self._timings.get(key, 0.0) + ms, 2)

    def _wrap(self, obj: Any, attr: str, metric_key: str) -> None:
        if obj is None or not hasattr(obj, attr):
            return
        orig = getattr(obj, attr)

        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            t0 = time.perf_counter()
            try:
                return orig(*args, **kwargs)
            finally:
                self._rec(metric_key, (time.perf_counter() - t0) * 1000.0)

        setattr(obj, attr, _wrapped)

    def _patch(self, eng: MultiSpaceEngine) -> None:
        self._wrap(eng.p1, "search_lexical", "p1_fts_ms")
        self._wrap(eng.embedder, "embed_query", "embed_http_ms")
        self._wrap(eng.p2, "search_vector", "p2_vec_ms")
        self._wrap(eng.p3, "search_graph", "p3_graph_ms")
        self._wrap(eng.reranker, "rerank", "rerank_http_ms")
        self._wrap(eng, "_apply_hot_overlay", "overlay_ms")


def _hit_relevance(hit: Any, expected_docs: set[str], anchor_patterns: Sequence[str]) -> float:
    """计算分级相关性分值：命中目标 doc 且命中锚点词=2.0；仅命中目标 doc=1.0；其余=0.0。"""
    if hit.doc_id not in expected_docs:
        return 0.0
    blob = f"{hit.title_cn} {hit.section_title_cn} {hit.text}".lower()
    if anchor_patterns and any(pat.lower() in blob for pat in anchor_patterns):
        return 2.0
    return 1.0


def _compute_ir_metrics(
    env: SearchEnvelope,
    expected_doc_ids: list[str],
    anchor_patterns: list[str],
) -> dict[str, float]:
    expected_set = set(expected_doc_ids)
    rels_10 = [_hit_relevance(h, expected_set, anchor_patterns) for h in env.payload[:10]]
    rels_5 = rels_10[:5]

    recall5 = 1.0 if any(r > 0 for r in rels_5) else 0.0
    recall10 = 1.0 if any(r > 0 for r in rels_10) else 0.0

    # 额外统计文档覆盖率
    found_docs_5 = {h.doc_id for h in env.payload[:5] if h.doc_id in expected_set}
    found_docs_10 = {h.doc_id for h in env.payload[:10] if h.doc_id in expected_set}
    doc_cov5 = len(found_docs_5) / max(1, min(5, len(expected_set)))
    doc_cov10 = len(found_docs_10) / max(1, min(10, len(expected_set)))

    mrr10 = 0.0
    for idx, r in enumerate(rels_10, 1):
        if r > 0:
            mrr10 = 1.0 / idx
            break

    def _dcg(rels: list[float]) -> float:
        return sum(((2.0**r) - 1.0) / math.log2(idx + 1) for idx, r in enumerate(rels, 1))

    dcg5 = _dcg(rels_5)
    # 理想 top-5（假设至少有 min(5, max(1, len(rels_5))) 条高相关碎片可返回）
    ideal_rels = [2.0] * min(5, max(1, len(expected_set) * 2))
    ideal_rels = (ideal_rels + [0.0] * 5)[:5]
    idcg5 = _dcg(ideal_rels)
    ndcg5 = min(1.0, dcg5 / idcg5) if idcg5 > 0 else 0.0

    return {
        "recall_at_5": round(recall5, 4),
        "recall_at_10": round(recall10, 4),
        "doc_coverage_at_5": round(doc_cov5, 4),
        "doc_coverage_at_10": round(doc_cov10, 4),
        "mrr_at_10": round(mrr10, 4),
        "ndcg_at_5": round(ndcg5, 4),
    }


def _check_bonus_compliance(env: SearchEnvelope) -> tuple[bool, int]:
    raw_bonus = json.dumps(env.bonus_signals.model_dump(), ensure_ascii=False)
    toks = estimate_tokens(raw_bonus)
    return (toks <= 200, toks)


def _check_chunk_id_no_overreach(env: SearchEnvelope) -> bool:
    """确认 bonus_signals 中不存在将 chunk_id 混入永久锚点或未授权透传的情况。"""
    # adjacent_pointers 允许出现 source/prev/next chunk_id；retcon_alerts 必须是 record_id
    for ra in env.bonus_signals.retcon_alerts:
        if re.search(r":c\d+", ra.old_record_id) or re.search(r":c\d+", ra.new_record_id):
            return False
    return True


def _run_sidecar(action: str, profile: str | None = None) -> dict[str, Any]:
    cmd = [sys.executable, str(SIDECAR_SCRIPT), action]
    if action == "start" and profile:
        cmd.extend(["--profile", profile])
    out = subprocess.check_output(cmd, text=True, cwd=str(REPO_ROOT), timeout=120)
    return json.loads(out) if out.strip() else {}


def evaluate_profile(
    *,
    profile: str,
    ablate_intent: bool,
    manage_sidecar: bool,
    limit: int = 10,
) -> dict[str, Any]:
    sha = _verify_frozen_eval_sha()
    eval_data = json.loads(EVAL_JSON.read_text(encoding="utf-8"))
    questions: list[dict[str, Any]] = eval_data["questions"]

    vram_idle = _query_vram_mb()
    if manage_sidecar:
        _run_sidecar("stop")
        time.sleep(0.8)
        vram_idle = _query_vram_mb()
        _run_sidecar("start", profile=profile)
        time.sleep(1.0)

    rss_baseline = _get_process_rss_mb()
    sidecar_pids = _read_sidecar_pids()

    embed_url = "http://127.0.0.1:18081/v1"
    rerank_url = "http://127.0.0.1:18082"

    t_warm0 = time.perf_counter()
    eng = MultiSpaceEngine(
        spaces_config_path=REPO_ROOT / "config" / "spaces.yaml",
        repo_root=REPO_ROOT,
        embed_url=embed_url,
        rerank_url=rerank_url,
    )
    warm_info = eng.warmup()
    warmup_ms = round((time.perf_counter() - t_warm0) * 1000.0, 2)

    profiler = _StageProfiler(eng)

    # 先执行一次极短热身检索，避免首次 HTTP TCP 连接建池计入第 1 题热态延迟
    _ = eng.search_lore("蝴蝶事件", mode="hybrid", canon_max_tier=25, limit=5)

    per_question: list[dict[str, Any]] = []
    vram_peak_used = _query_vram_mb().get("used_mb", 0)
    sidecar_rss_peak = 0.0

    for q in questions:
        qid = q["qid"]
        subset = q["subset"]
        tier = int(q["canon_max_tier"])
        works = q.get("works")

        profiler.reset()
        t0 = time.perf_counter()
        env = eng.search_lore(
            q["query"],
            mode=q.get("mode", "hybrid"),
            query_intent=q.get("query_intent", "auto"),
            works=works,
            canon_max_tier=tier,
            limit=limit,
            max_tokens=6000,
        )
        e2e_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        stages = profiler.snapshot()

        cur_vram = _query_vram_mb().get("used_mb", 0)
        vram_peak_used = max(vram_peak_used, cur_vram)
        if sidecar_pids:
            s_rss = sum(_get_process_rss_mb(pid)["rss_mb"] for pid in sidecar_pids.values())
            sidecar_rss_peak = max(sidecar_rss_peak, s_rss)

        ir = _compute_ir_metrics(env, q["expected_doc_ids"], q["expected_anchor_patterns"])
        bonus_ok, bonus_toks = _check_bonus_compliance(env)
        no_chunk_overreach = _check_chunk_id_no_overreach(env)

        forbidden_tiers = set(q.get("forbidden_tiers") or [])
        leak_free = not any(h.canon_tier in forbidden_tiers for h in env.payload)

        row: dict[str, Any] = {
            "qid": qid,
            "subset": subset,
            "query_intent": q.get("query_intent", "auto"),
            "e2e_ms": e2e_ms,
            "stages_ms": stages,
            "degraded_modes": list(env.bonus_signals.degraded_modes),
            "bonus_tokens": bonus_toks,
            "bonus_ok": bonus_ok,
            "leak_free": leak_free,
            "no_chunk_overreach": no_chunk_overreach,
            "top_docs": [h.doc_id for h in env.payload[:5]],
            **ir,
        }

        # 子集 B：对称性评测
        if subset == "B_equivalence_parity":
            pq_b = q["pair_query_b"]
            profiler.reset()
            t_b0 = time.perf_counter()
            env_b = eng.search_lore(
                pq_b,
                mode=q.get("mode", "hybrid"),
                query_intent=q.get("query_intent", "entity_relation"),
                works=works,
                canon_max_tier=tier,
                limit=limit,
                max_tokens=6000,
            )
            e2e_b_ms = round((time.perf_counter() - t_b0) * 1000.0, 2)
            ir_b = _compute_ir_metrics(env_b, q["expected_doc_ids"], q["expected_anchor_patterns"])

            assert eng.p1 is not None
            r_a = eng.p1.resolve_entities([q["query"].split()[0]])[0]["entities"]
            r_b = eng.p1.resolve_entities([pq_b.split()[0]])[0]["entities"]
            eq_a = {
                eid
                for ent in r_a
                for eid in (ent.get("equivalent_entity_ids") or [ent["entity_id"]])
            }
            eq_b = {
                eid
                for ent in r_b
                for eid in (ent.get("equivalent_entity_ids") or [ent["entity_id"]])
            }
            entity_parity = (
                bool(eq_a) and eq_a == eq_b and set(q["expected_entity_ids"]).issubset(eq_a)
            )

            top5_a = [h.chunk_id for h in env.payload[:5]]
            top5_b = [h.chunk_id for h in env_b.payload[:5]]
            inter = len(set(top5_a) & set(top5_b))
            union = len(set(top5_a) | set(top5_b))
            top5_jaccard = (inter / union) if union else 1.0
            full_parity = 1.0 if (entity_parity and top5_a == top5_b) else 0.0

            row["pair_b_e2e_ms"] = e2e_b_ms
            row["pair_b_ir"] = ir_b
            row["entity_parity"] = entity_parity
            row["top5_chunk_jaccard"] = round(top5_jaccard, 4)
            row["equivalence_parity"] = full_parity

        # 子集 C：graph_paths 有效桥接命中率
        if subset == "C_multi_hop_graph":
            paths = list(env.bonus_signals.graph_paths)
            for h in env.payload[:8]:
                for hp in h.facets.get("lore.graph_paths") or []:
                    if hp not in paths:
                        paths.append(hp)
            bridges = [b.lower() for b in q.get("expected_bridge_entities") or []]
            joined_paths = " ".join(paths).lower()
            bridge_hit = bool(paths) and any(b in joined_paths for b in bridges)
            row["graph_paths"] = paths[:5]
            row["graph_paths_hit"] = bridge_hit

        # 子集 F：安全隔离 / retcon / VLM 检查
        if q.get("expect_quarantine_hits"):
            row["quarantine_hits"] = env.bonus_signals.quarantine_hits.total_hits
            row["quarantine_ok"] = leak_free and env.bonus_signals.quarantine_hits.total_hits > 0
        if q.get("expect_retcon_alerts"):
            r_ids = [ra.retcon_id for ra in env.bonus_signals.retcon_alerts]
            row["retcon_ids"] = r_ids
            row["retcon_ok"] = q.get("expected_retcon_id") in r_ids
        if q.get("expect_vlm_detail"):
            vlm_hit = next(
                (h for h in env.payload if h.doc_id == "leak:media_captions:vlm"),
                None,
            )
            vlm_ok = False
            asset_id = None
            if vlm_hit is not None and eng.p1 is not None:
                ctx = eng.fetch_context(vlm_hit.start_record_id, before_lines=1, after_lines=1)
                detail = ctx.get("media_asset_detail")
                if isinstance(detail, dict) and detail.get("vlm_summary_cn"):
                    vlm_ok = True
                    asset_id = detail.get("asset_id")
            row["vlm_detail_ok"] = vlm_ok
            row["vlm_asset_id"] = asset_id

        # 可选：query_intent vs auto 消融对比（子集 A / C / D / E）
        if ablate_intent and subset in {
            "A_factual_detail",
            "C_multi_hop_graph",
            "D_macro_chronicle",
            "E_cross_lingual",
        }:
            env_auto = eng.search_lore(
                q["query"],
                mode=q.get("mode", "hybrid"),
                query_intent="auto",
                works=works,
                canon_max_tier=tier,
                limit=limit,
                max_tokens=6000,
            )
            ir_auto = _compute_ir_metrics(
                env_auto, q["expected_doc_ids"], q["expected_anchor_patterns"]
            )
            row["auto_ndcg_at_5"] = ir_auto["ndcg_at_5"]
            row["auto_mrr_at_10"] = ir_auto["mrr_at_10"]

        per_question.append(row)

    rss_end = _get_process_rss_mb()

    # 汇总统计
    def _mean(vals: list[float]) -> float:
        return round(sum(vals) / len(vals), 4) if vals else 0.0

    def _p(vals: list[float], pct: int) -> float:
        return round(float(np.percentile(vals, pct)), 2) if vals else 0.0

    by_subset: dict[str, dict[str, Any]] = {}
    for sub_name in sorted({q["subset"] for q in per_question}):
        sub_rows = [r for r in per_question if r["subset"] == sub_name]
        by_subset[sub_name] = {
            "count": len(sub_rows),
            "recall_at_5": _mean([r["recall_at_5"] for r in sub_rows]),
            "recall_at_10": _mean([r["recall_at_10"] for r in sub_rows]),
            "doc_coverage_at_5": _mean([r["doc_coverage_at_5"] for r in sub_rows]),
            "mrr_at_10": _mean([r["mrr_at_10"] for r in sub_rows]),
            "ndcg_at_5": _mean([r["ndcg_at_5"] for r in sub_rows]),
            "e2e_p50_ms": _p([r["e2e_ms"] for r in sub_rows], 50),
        }

    b_rows = [r for r in per_question if r["subset"] == "B_equivalence_parity"]
    c_rows = [r for r in per_question if r["subset"] == "C_multi_hop_graph"]
    intent_rows = [r for r in per_question if "auto_ndcg_at_5" in r]

    auto_mean_ndcg = _mean([r["auto_ndcg_at_5"] for r in intent_rows])
    intent_mean_ndcg = _mean([r["ndcg_at_5"] for r in intent_rows])
    intent_gain_pct = (
        round(((intent_mean_ndcg - auto_mean_ndcg) / auto_mean_ndcg) * 100.0, 2)
        if auto_mean_ndcg > 0
        else 0.0
    )

    f_quar = [r for r in per_question if "quarantine_ok" in r]
    f_ret = [r for r in per_question if "retcon_ok" in r]
    f_vlm = [r for r in per_question if "vlm_detail_ok" in r]

    stage_keys = (
        "p1_fts_ms",
        "embed_http_ms",
        "p2_vec_ms",
        "p3_graph_ms",
        "rerank_http_ms",
        "overlay_ms",
    )
    stage_stats = {
        sk: {
            "p50": _p([r["stages_ms"].get(sk, 0.0) for r in per_question], 50),
            "p95": _p([r["stages_ms"].get(sk, 0.0) for r in per_question], 95),
            "max": round(max((r["stages_ms"].get(sk, 0.0) for r in per_question), default=0.0), 2),
        }
        for sk in stage_keys
    }

    idle_used = vram_idle.get("used_mb", 0)
    net_vram_mb = max(0, vram_peak_used - idle_used)
    engine_peak_rss = rss_end["peak_rss_mb"]
    total_ram_mb = round(engine_peak_rss + sidecar_rss_peak, 2)

    if manage_sidecar:
        _run_sidecar("stop")

    return {
        "profile": profile,
        "eval_sha256": sha,
        "question_count": len(per_question),
        "warmup_ms": warmup_ms,
        "warmup_info": warm_info,
        "overall": {
            "recall_at_5": _mean([r["recall_at_5"] for r in per_question]),
            "recall_at_10": _mean([r["recall_at_10"] for r in per_question]),
            "doc_coverage_at_5": _mean([r["doc_coverage_at_5"] for r in per_question]),
            "doc_coverage_at_10": _mean([r["doc_coverage_at_10"] for r in per_question]),
            "mrr_at_10": _mean([r["mrr_at_10"] for r in per_question]),
            "ndcg_at_5": _mean([r["ndcg_at_5"] for r in per_question]),
            "equivalence_parity": _mean([r["equivalence_parity"] for r in b_rows]),
            "entity_parity": _mean([1.0 if r["entity_parity"] else 0.0 for r in b_rows]),
            "top5_chunk_jaccard_b": _mean([r["top5_chunk_jaccard"] for r in b_rows]),
            "graph_paths_hit_rate": _mean([1.0 if r["graph_paths_hit"] else 0.0 for r in c_rows]),
            "intent_vs_auto": {
                "evaluated": bool(ablate_intent),
                "auto_ndcg_at_5": auto_mean_ndcg,
                "intent_ndcg_at_5": intent_mean_ndcg,
                "net_gain_pct": intent_gain_pct,
            },
            "safety": {
                "leak_free_rate": _mean([1.0 if r["leak_free"] else 0.0 for r in per_question]),
                "chunk_id_no_overreach_rate": _mean(
                    [1.0 if r["no_chunk_overreach"] else 0.0 for r in per_question]
                ),
                "bonus_under_200_rate": _mean(
                    [1.0 if r["bonus_ok"] else 0.0 for r in per_question]
                ),
                "quarantine_trigger_rate": _mean(
                    [1.0 if r["quarantine_ok"] else 0.0 for r in f_quar]
                ),
                "retcon_trigger_rate": _mean([1.0 if r["retcon_ok"] else 0.0 for r in f_ret]),
                "vlm_detail_rate": _mean([1.0 if r["vlm_detail_ok"] else 0.0 for r in f_vlm]),
            },
        },
        "latency": {
            "e2e_p50_ms": _p([r["e2e_ms"] for r in per_question], 50),
            "e2e_p95_ms": _p([r["e2e_ms"] for r in per_question], 95),
            "stages": stage_stats,
        },
        "resources": {
            "vram_idle_mb": idle_used,
            "vram_peak_used_mb": vram_peak_used,
            "net_vram_mb": net_vram_mb,
            "net_vram_gb": round(net_vram_mb / 1024.0, 3),
            "engine_rss_start_mb": rss_baseline["rss_mb"],
            "engine_peak_rss_mb": engine_peak_rss,
            "sidecar_rss_peak_mb": round(sidecar_rss_peak, 2),
            "total_desktop_ram_mb": total_ram_mb,
        },
        "by_subset": by_subset,
        "questions": per_question,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="WO-11 统一 36 题评测与性能剖析脚本")
    parser.add_argument(
        "--profile",
        required=True,
        choices=["full", "balanced"],
        help="待测桌面端档位",
    )
    parser.add_argument("--ablate-intent", action="store_true", help="同时测 query_intent vs auto")
    parser.add_argument(
        "--no-manage-sidecar",
        action="store_true",
        help="不自动启停 sidecar，直接连接当前已运行的 18081/18082",
    )
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    res = evaluate_profile(
        profile=args.profile,
        ablate_intent=args.ablate_intent,
        manage_sidecar=not args.no_manage_sidecar,
        limit=args.limit,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {
        k: res[k]
        for k in (
            "profile",
            "eval_sha256",
            "warmup_ms",
            "overall",
            "latency",
            "resources",
            "by_subset",
        )
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
