"""【强制门禁】跨端向量空间对齐自检：比对本机 llama-server 4B GGUF 与云端 A100 存盘向量。

强制断言（不得带着失准向量进入基准压测）：
- 10 条跨作品样本平均余弦相似度 >= 0.98
- 单条最小余弦相似度 >= 0.96
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import lancedb
import numpy as np

from gfl_compiler.text_hygiene import normalize_cjk_ocr_spaces
from gfl_engine import EmbedderClient

REPO_ROOT = Path(__file__).resolve().parents[2]


def _pick_10_diverse_rows(cart_dir: Path) -> list[dict[str, Any]]:
    db = lancedb.connect(str(cart_dir / "vectors.lance"))
    tbl = db.open_table("chunks")
    all_rows = (
        tbl.search()
        .where("canon_tier <= 30 AND status = 'active'")
        .select(["chunk_id", "raw_hash", "facets_json", "char_count", "text_vec"])
        .limit(40000)
        .to_list()
    )
    # 按作品与体裁分散挑选 10 条（含中/英/机密档案/设定集/剧本）
    picked: list[dict[str, Any]] = []
    seen_buckets: set[str] = set()
    for r in all_rows:
        facets = json.loads(r.get("facets_json") or "{}")
        bucket = f"{facets.get('core.work', '')}:{facets.get('core.doc_type', '')}"
        if bucket not in seen_buckets and 60 <= int(r.get("char_count") or 0) <= 1200:
            seen_buckets.add(bucket)
            picked.append(r)
            if len(picked) >= 10:
                break
    return picked


def verify_vector_alignment(
    *,
    cartridge_dir: Path,
    embed_url: str,
    enrichments_db: Path | None = None,
    mean_min: float = 0.98,
    single_min: float = 0.96,
    out_report_path: Path | None = None,
) -> dict[str, Any]:
    """运行 10 样本跨端向量空间对齐门禁并返回结构化校验报告。"""
    cart_dir = Path(cartridge_dir).resolve()
    enrich_db = (
        Path(enrichments_db)
        if enrichments_db
        else (REPO_ROOT / "data" / "enrichments" / "enrichments.db")
    )
    samples = _pick_10_diverse_rows(cart_dir)
    if not samples:
        raise AssertionError(f"未采到任何有效向量样本: {cart_dir}")

    cids = [str(s["chunk_id"]) for s in samples]
    rhashes = [str(s["raw_hash"]) for s in samples]

    iconn = sqlite3.connect(
        f"file:{(cart_dir / 'index_p1.db').resolve().as_posix()}?mode=ro", uri=True
    )
    ph = ",".join("?" for _ in cids)
    chunk_meta: dict[str, tuple[str, str, str]] = {}
    for cid_r, did_r, sid_r, raw_r in iconn.execute(
        f"SELECT chunk_id, doc_id, section_id, raw_text FROM chunks WHERE chunk_id IN ({ph})",
        cids,
    ):
        chunk_meta[str(cid_r)] = (str(did_r or ""), str(sid_r or ""), str(raw_r or ""))

    doc_titles: dict[str, str] = {}
    sec_titles: dict[str, str] = {}
    ldb = lancedb.connect(str(cart_dir / "vectors.lance"))
    if "tree_nodes" in set(ldb.list_tables().tables):
        t_rows = (
            ldb.open_table("tree_nodes")
            .search()
            .select(["doc_id", "section_id", "title_cn", "section_title_cn"])
            .limit(20000)
            .to_list()
        )
        for tr in t_rows:
            if tr.get("doc_id") and tr.get("title_cn"):
                doc_titles[str(tr["doc_id"])] = str(tr["title_cn"])
            if tr.get("section_id") and tr.get("section_title_cn"):
                sec_titles[str(tr["section_id"])] = str(tr["section_title_cn"])
    iconn.close()

    ctx_prefixes: dict[str, str] = {}
    if enrich_db.exists():
        econn = sqlite3.connect(f"file:{enrich_db.resolve().as_posix()}?mode=ro", uri=True)
        eph = ",".join("?" for _ in rhashes)
        for rh, pjson in econn.execute(
            f"SELECT raw_hash, payload_json FROM llm_enrichments "
            f"WHERE task_type = 'chunk_refine' AND raw_hash IN ({eph})",
            rhashes,
        ):
            with contextlib.suppress(json.JSONDecodeError):
                ctx_prefixes[str(rh)] = str(json.loads(pjson).get("context_prefix") or "").strip()
        econn.close()

    url = embed_url.rstrip("/")
    if not url.endswith("/embeddings"):
        url = f"{url}/embeddings"

    sims: list[float] = []
    details: list[dict[str, Any]] = []
    with httpx.Client(
        timeout=30.0,
        trust_env="127.0.0.1" not in url and "localhost" not in url,
    ) as client:
        for s in samples:
            cid = str(s["chunk_id"])
            rh = str(s["raw_hash"])
            facets = json.loads(s.get("facets_json") or "{}")
            ctx_p = ctx_prefixes.get(rh, "")
            did_r, sid_r, raw_txt = chunk_meta[cid]
            doc_type = str(facets.get("core.doc_type") or "")
            if not ctx_p and doc_type in {"codex", "dossier"}:
                work = str(facets.get("core.work") or "")
                kind_cn = "词典" if doc_type == "codex" else "档案"
                title_cn = doc_titles.get(did_r) or did_r
                sec_title = sec_titles.get(sid_r) or sid_r
                ctx_p = f"[{work} | {kind_cn}] {title_cn} - {sec_title}"
            clean_raw = normalize_cjk_ocr_spaces(raw_txt)
            clean_ctx = normalize_cjk_ocr_spaces(ctx_p)
            text_for_vec = f"{clean_ctx}\n{clean_raw}".strip() if clean_ctx else clean_raw

            # 对齐云端文档编码（不加查询 Instruct 头）
            resp = client.post(
                url,
                json={"model": "Qwen/Qwen3-Embedding-4B", "input": [text_for_vec]},
            )
            resp.raise_for_status()
            local_vec = EmbedderClient.mrl_normalize(resp.json()["data"][0]["embedding"], dim=1024)
            cloud_vec = np.asarray(s["text_vec"], dtype=np.float32)
            cos = float(np.dot(local_vec, cloud_vec))
            sims.append(cos)
            details.append(
                {
                    "chunk_id": cid,
                    "work": facets.get("core.work", ""),
                    "doc_type": facets.get("core.doc_type", ""),
                    "cosine_sim": round(cos, 6),
                }
            )

    mean_cos = float(np.mean(sims))
    min_cos = float(np.min(sims))
    report = {
        "sample_count": len(details),
        "mean_cosine": round(mean_cos, 6),
        "min_cosine": round(min_cos, 6),
        "mean_threshold": mean_min,
        "single_threshold": single_min,
        "passed": bool(mean_cos >= mean_min and min_cos >= single_min),
        "details": details,
    }
    if out_report_path is not None:
        out_report_path.parent.mkdir(parents=True, exist_ok=True)
        out_report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return report


def main() -> None:
    """运行 10 样本跨端向量空间对齐门禁并输出统计结果。"""
    parser = argparse.ArgumentParser(description="本机推理边车 vs 云端存盘向量对齐门禁")
    parser.add_argument(
        "--cartridge-dir",
        type=Path,
        default=REPO_ROOT / "cartridges" / "official_canon",
    )
    parser.add_argument(
        "--enrichments",
        type=Path,
        default=REPO_ROOT / "data" / "enrichments" / "enrichments.db",
    )
    parser.add_argument(
        "--embed-url",
        type=str,
        default=os.environ.get("GFL_EMBED_API_BASE", "http://127.0.0.1:18081/v1"),
    )
    parser.add_argument("--mean-min", type=float, default=0.98)
    parser.add_argument("--single-min", type=float, default=0.96)
    args = parser.parse_args()

    report = verify_vector_alignment(
        cartridge_dir=args.cartridge_dir,
        embed_url=args.embed_url,
        enrichments_db=args.enrichments,
        mean_min=args.mean_min,
        single_min=args.single_min,
        out_report_path=REPO_ROOT / "data" / "derived" / "wo07_vector_alignment.json",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    assert report["passed"], (
        f"跨端向量对齐门禁失败: mean={report['mean_cosine']:.4f} (<{args.mean_min}) "
        f"或 min={report['min_cosine']:.4f} (<{args.single_min})"
    )


if __name__ == "__main__":
    main()
