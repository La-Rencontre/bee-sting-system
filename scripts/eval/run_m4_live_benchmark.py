"""[WO-07-M4] 12 题少前硬核跨作实弹压测与 M3 降级 vs M4 满血对比脚手架。"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

from gfl_engine import MultiSpaceEngine

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
from init_private_space import (  # noqa: E402
    add_private_note,
    add_private_tag_assertion,
    init_private_space,
)


def _snapshot_official_sha256(official_dir: Path) -> dict[str, str]:
    digests: dict[str, str] = {}
    for p in sorted(official_dir.rglob("*")):
        if p.is_file() and not p.name.endswith(("-wal", "-shm")):
            h = hashlib.sha256()
            with p.open("rb") as fh:
                while chunk := fh.read(1024 * 1024):
                    h.update(chunk)
            digests[p.relative_to(official_dir).as_posix()] = h.hexdigest()
    return digests


def _query_nvidia_smi_mb() -> dict[str, Any]:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.free,memory.total",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=5,
        ).strip()
        parts = [x.strip() for x in out.splitlines()[0].split(",")]
        return {
            "gpu_name": parts[0],
            "memory_used_mb": int(parts[1]),
            "memory_free_mb": int(parts[2]),
            "memory_total_mb": int(parts[3]),
        }
    except Exception as exc:
        return {"error": str(exc)}


def _summarize_env(env_dict: dict[str, Any]) -> dict[str, Any]:
    top3 = [
        {
            "space_id": h["space_id"],
            "chunk_id": h["chunk_id"],
            "doc_id": h["doc_id"],
            "work": h["work"],
            "doc_type": h["doc_type"],
            "title_cn": h["title_cn"],
            "canon_tier": h["canon_tier"],
            "score": h["score"],
        }
        for h in env_dict["payload"][:3]
    ]
    return {
        "hit_count": len(env_dict["payload"]),
        "used_tokens": env_dict["used_tokens"],
        "total_candidates": env_dict["total_candidates"],
        "degraded_modes": env_dict["bonus_signals"]["degraded_modes"],
        "quarantine_total": env_dict["bonus_signals"]["quarantine_hits"]["total_hits"],
        "tag_def_keys": sorted(env_dict["bonus_signals"]["tag_definitions"].keys()),
        "top3": top3,
    }


def main() -> None:
    """运行 M3 降级基线与 M4 满血（RTX 5070 Embedding + Reranker）12 题实弹对比。"""
    parser = argparse.ArgumentParser(description="WO-07/WO-09 满血实弹压测")
    parser.add_argument("--embed-url", type=str, default="http://127.0.0.1:18081/v1")
    parser.add_argument("--rerank-url", type=str, default="http://127.0.0.1:18082")
    parser.add_argument("--warmup", action="store_true", help="模拟 MCP lifespan 启动后预热引擎")
    parser.add_argument(
        "--out",
        type=Path,
        default=REPO_ROOT / "data" / "derived" / "wo07_m4_benchmark.json",
    )
    args = parser.parse_args()

    spaces_cfg = REPO_ROOT / "config" / "spaces.yaml"
    official_dir = REPO_ROOT / "cartridges" / "official_canon"
    priv_dir = REPO_ROOT / "cartridges" / "private_notes"

    # 记录官方静态卡带 SHA-256 快照以验证路线 A 全程零修改
    sha_before = _snapshot_official_sha256(official_dir)

    # 初始化纯净私有空间并预置 BM-12 跨作笔记（BM-11 断言将动态绑定到 BM-01 首条官方命中）
    init_private_space(priv_dir, recreate=True)
    bm11_anchor: dict[str, str] = {}
    add_private_note(
        priv_dir,
        note_id="bm12_seed_plan",
        title_cn="蓝蝶契约与SEED计划跨作考据备忘",
        text=(
            "蓝蝶契约 2085 年 SEED 计划跨作关联备忘："
            "梳理遗迹技术演化脉络，并与蝴蝶事件、罗联初期南极档案对照。"
        ),
        tags={"user.bookmark_group": "SEED专题"},
    )

    cases: list[dict[str, Any]] = [
        {
            "id": "BM-01",
            "title": "蝴蝶事件与铁血叛乱",
            "query": "蝴蝶事件 莱娅 铁血叛乱",
            "tier": 25,
        },
        {
            "id": "BM-02",
            "title": "北兰岛事件与坍塌液泄漏",
            "query": "北兰岛事件 坍塌液泄漏 2030",
            "tier": 25,
        },
        {
            "id": "BM-03",
            "title": "第三次世界大战跨作设定对比",
            "query": "第三次世界大战 2045 2051 设定",
            "tier": 25,
        },
        {
            "id": "BM-04",
            "title": "HK416/可露凯跨作别名联动",
            "query": "可露凯 HK416 404小队 追放",
            "tier": 25,
        },
        {
            "id": "BM-05",
            "title": "OGAS与丹德莱/M4A1意识演化",
            "query": "OGAS 丹德莱 M4A1 心智融合",
            "tier": 25,
        },
        {
            "id": "BM-06",
            "title": "2092洁芙缇与三女神计划",
            "query": "洁芙缇 三女神计划 面包房少女 2092",
            "tier": 25,
        },
        {"id": "BM-07", "title": "泄露草案硬隔离(25 vs 30)", "query": "解包 废案 设定", "tier": 25},
        {
            "id": "BM-08",
            "title": "CF1/CF2/CF3机密档案正文检索",
            "query": "机密文件 威廉 遗迹 帕拉蒂斯",
            "tier": 25,
        },
        {
            "id": "BM-09",
            "title": "53张泄露情报图VLM摘要检索",
            "query": "西欧 战役 地图 势力 态势",
            "tier": 40,
        },
        {
            "id": "BM-10",
            "title": "年份来源与动态标签反射验证",
            "query": "1905年 通古斯 遗迹年表",
            "tier": 25,
        },
    ]

    # 1) M3 降级基线（无边车）
    deg_engine = MultiSpaceEngine(
        spaces_config_path=spaces_cfg,
        repo_root=REPO_ROOT,
        embed_url="",
        rerank_url="",
    )
    degraded_results: dict[str, Any] = {}
    for c in cases:
        t0 = time.perf_counter()
        env = deg_engine.search_lore(c["query"], mode="hybrid", canon_max_tier=c["tier"], limit=5)
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        degraded_results[c["id"]] = {
            "latency_ms": ms,
            **_summarize_env(env.model_dump(mode="json")),
        }

    # 2) M4/WO-09 满血引擎（RTX 5070 Qwen3-Embedding-4B + Qwen3-Reranker-4B）
    full_engine = MultiSpaceEngine(
        spaces_config_path=spaces_cfg,
        repo_root=REPO_ROOT,
        embed_url=args.embed_url,
        rerank_url=args.rerank_url,
    )
    warmup_info: dict[str, Any] = {}
    if args.warmup:
        t_w0 = time.perf_counter()
        warmup_info = full_engine.warmup()
        warmup_info["warmup_ms"] = round((time.perf_counter() - t_w0) * 1000.0, 1)
    full_cases = cases + [
        {
            "id": "BM-11",
            "title": "私有空间热覆写官方record_id自定义标签",
            "query": "蝴蝶事件 莱娅 铁血叛乱",
            "tier": 25,
        },
        {
            "id": "BM-12",
            "title": "官方正史+私有笔记跨空间纯文本Cross-Encoder融合",
            "query": "蓝蝶契约 2085年 SEED计划 蝴蝶事件",
            "tier": 30,
        },
    ]
    full_results: dict[str, Any] = {}
    latencies: list[float] = []
    vram_samples: list[dict[str, Any]] = []

    for c in full_cases:
        if c["id"] == "BM-11":
            add_private_tag_assertion(
                priv_dir,
                target_table="raw_units",
                target_id=bm11_anchor["record_id"],
                tag_name="user.theory_confidence",
                tag_value="high",
                reason="M4 BM-11 对 BM-01 首条官方命中 record_id 实时热覆写高置信标签",
            )
        t0 = time.perf_counter()
        env = full_engine.search_lore(c["query"], mode="hybrid", canon_max_tier=c["tier"], limit=5)
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        latencies.append(ms)
        vram_samples.append(_query_nvidia_smi_mb())
        env_d = env.model_dump(mode="json")
        assert env_d["bonus_signals"]["degraded_modes"] == [], (
            f"{c['id']} 未运行于满血态: {env_d['bonus_signals']['degraded_modes']}"
        )
        summary = _summarize_env(env_d)
        if c["id"] == "BM-01" and env_d["payload"]:
            top_h = env_d["payload"][0]
            bm11_anchor = {
                "record_id": str(top_h["start_record_id"]),
                "doc_id": str(top_h["doc_id"]),
                "section_id": str(top_h["section_id"]),
            }
        if c["id"] == "BM-07":
            assert all(
                h["canon_tier"] <= 25 or h["space_id"] != "official_canon" for h in env_d["payload"]
            )
            assert summary["quarantine_total"] > 0
        if c["id"] == "BM-11":
            has_custom = any(
                "user.theory_confidence" in h.get("facets", {}) for h in env_d["payload"]
            )
            assert has_custom or "user.theory_confidence" in summary["tag_def_keys"], (
                "BM-11 未反射私有自定义标签 user.theory_confidence"
            )
        if c["id"] == "BM-12":
            spaces_hit = {h["space_id"] for h in env_d["payload"]}
            assert "private_notes" in spaces_hit, f"BM-12 未命中私有笔记空间: {spaces_hit}"
        full_results[c["id"]] = {"latency_ms": ms, **summary}

    sha_after = _snapshot_official_sha256(official_dir)
    official_intact = sha_before == sha_after
    assert official_intact, "检测到 official_canon 卡带文件 SHA-256 发生变化！"

    peak_vram = max(
        (s.get("memory_used_mb", 0) for s in vram_samples if "memory_used_mb" in s),
        default=0,
    )
    out = {
        "official_canon_sha256_intact": official_intact,
        "warmup": warmup_info,
        "bm11_anchor": bm11_anchor,
        "latency_ms_p50": round(float(np.percentile(latencies, 50)), 1),
        "latency_ms_p95": round(float(np.percentile(latencies, 95)), 1),
        "peak_vram_mb": peak_vram,
        "vram_samples": vram_samples[:3],
        "degraded_baseline": degraded_results,
        "full_power": full_results,
    }
    out_path = args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    # 释放本地引擎句柄后再将 private_notes 恢复为纯净初始化状态
    del deg_engine, full_engine
    gc.collect()
    init_private_space(priv_dir, recreate=True)

    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
