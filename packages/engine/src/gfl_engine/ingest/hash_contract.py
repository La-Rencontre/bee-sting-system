"""统一向量内容哈希契约（stage3_embed / incremental_m3 / migrate-hashes 单一事实源）。"""

from __future__ import annotations

import hashlib
from typing import Any

from gfl_engine.ingest.space_schema import normalize_cjk_ocr_spaces

HASH_CONTRACT_VERSION = "h2"


def build_chunk_vector_texts(
    *,
    raw_text: str,
    facets: dict[str, Any],
    eid_to_name: dict[str, str],
    context_prefix: str = "",
    summary_cn: str = "",
) -> tuple[str, str, str]:
    """统一构造三视角向量输入文本 (text_for_vec, summary_for_vec, meta_for_vec)。"""
    doc_type = str(facets.get("core.doc_type") or "")
    work = str(facets.get("core.work") or "")
    title_cn = str(facets.get("core.title_cn") or "")
    sec_title = str(facets.get("core.section_title_cn") or "")

    clean_raw = normalize_cjk_ocr_spaces(str(raw_text or ""))
    clean_ctx = normalize_cjk_ocr_spaces(str(context_prefix or ""))
    clean_sum = normalize_cjk_ocr_spaces(str(summary_cn or ""))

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
    return text_for_vec, summary_for_vec, meta_for_vec


def compute_unified_embed_hash(
    *,
    raw_hash: str,
    space_id: str,
    text_for_vec: str,
    summary_for_vec: str,
    meta_for_vec: str,
    embed_model_id: str = "Qwen/Qwen3-Embedding-4B",
    embed_dim: int = 1024,
    enrich_version: str = "s1_v1",
    model_tag: str = "",
) -> str:
    """计算统一切片向量内容摘要（纳入 raw_hash、context_prefix/text、summary 与 meta）。"""
    payload = "\x1f".join(
        [
            HASH_CONTRACT_VERSION,
            str(raw_hash),
            str(space_id),
            str(embed_model_id),
            str(int(embed_dim)),
            str(enrich_version),
            str(model_tag),
            str(text_for_vec),
            str(summary_for_vec),
            str(meta_for_vec),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_tree_node_hash(
    *,
    work: str,
    title_cn: str,
    section_title_cn: str,
    summary_cn: str,
    embed_model_id: str = "Qwen/Qwen3-Embedding-4B",
    embed_dim: int = 1024,
) -> str:
    """计算统一章节树节点向量内容摘要（tree_hash）。"""
    clean_sum = normalize_cjk_ocr_spaces(str(summary_cn or "").strip())
    payload = "\x1f".join(
        [
            HASH_CONTRACT_VERSION,
            "tree",
            str(embed_model_id),
            str(int(embed_dim)),
            f"[{work} | {title_cn} | {section_title_cn}] {clean_sum}",
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_graph_node_hash(
    *,
    node_id: str,
    node_type: str,
    label: str,
    embed_model_id: str = "Qwen/Qwen3-Embedding-4B",
    embed_dim: int = 1024,
) -> str:
    """计算统一 HippoRAG 图谱节点向量内容摘要（node_hash）。"""
    clean_label = normalize_cjk_ocr_spaces(str(label or "").strip())
    payload = "\x1f".join(
        [
            HASH_CONTRACT_VERSION,
            "graph_node",
            str(embed_model_id),
            str(int(embed_dim)),
            str(node_id),
            str(node_type),
            clean_label,
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
