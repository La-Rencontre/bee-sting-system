"""HATEOAS 载荷/Bonus 路标信封封装与硬 Token 截断器。"""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel, Field


def estimate_tokens(text: str) -> int:
    """估算中英混排文本 Token 数（偏保守防超出上下文窗口）。"""
    if not text:
        return 0
    cn_chars = len(re.findall(r"[\u4e00-\u9fff]", text))
    other_chars = len(text) - cn_chars
    return max(1, int(cn_chars * 0.9 + other_chars * 0.35) + 1)


def truncate_to_token_budget(text: str, budget_tokens: int) -> tuple[str, bool]:
    """按给定 Token 预算硬截断文本并返回是否被截断。"""
    if budget_tokens <= 0:
        return ("", True)
    if estimate_tokens(text) <= budget_tokens:
        return (text, False)
    # 估算可保留的最大字符数并二分收敛
    lo, hi = 0, len(text)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if estimate_tokens(text[:mid]) <= max(1, budget_tokens - 6):
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return (text[:best].rstrip() + "\n...[截断]...", True)


class PayloadHit(BaseModel):
    """主载荷单条命中（严格来自合规正文边界内）。"""

    chunk_id: str
    doc_id: str
    section_id: str
    start_record_id: str
    end_record_id: str
    space_id: str = "official_canon"
    work: str
    doc_type: str
    canon_tier: int
    status: str
    title_cn: str
    section_title_cn: str
    section_summary_cn: str = ""
    text: str
    score: float
    entity_ids: list[str] = Field(default_factory=list)
    cg_refs: list[str] = Field(default_factory=list)
    truncated: bool = False
    raw_hash: str = ""
    facets: dict[str, Any] = Field(default_factory=dict)
    reflected_tags: list[dict[str, Any]] = Field(default_factory=list)


class QuarantineSample(BaseModel):
    """隔离库命中轻量摘要样本（不包含泄露长正文）。"""

    chunk_id: str
    doc_id: str
    title_cn: str
    canon_tier: int
    status: str


class QuarantineSignal(BaseModel):
    """隔离态（泄露废案/废弃设定）命中提示信号。"""

    total_hits: int = 0
    samples: list[QuarantineSample] = Field(default_factory=list)
    notice: str = ""


class RetconAlert(BaseModel):
    """已确诊官方吃书预警指针。"""

    retcon_id: str
    topic: str
    old_record_id: str
    new_record_id: str
    old_canon_tier: int
    new_canon_tier: int
    summary: str


class AdjacentPointer(BaseModel):
    """同书相邻切片或前后章节轻量指针。"""

    source_chunk_id: str
    prev_chunk_id: str | None = None
    next_chunk_id: str | None = None
    doc_id: str
    section_id: str


class BonusSignals(BaseModel):
    """HATEOAS 轻量 Bonus 路标区（严格控长 <= 200 Token）。"""

    query_expansions: list[str] = Field(default_factory=list)
    graph_paths: list[str] = Field(default_factory=list)
    retcon_alerts: list[RetconAlert] = Field(default_factory=list)
    quarantine_hits: QuarantineSignal = Field(default_factory=QuarantineSignal)
    adjacent_pointers: list[AdjacentPointer] = Field(default_factory=list)
    tag_definitions: dict[str, dict[str, Any]] = Field(default_factory=dict)
    degraded_modes: list[str] = Field(default_factory=list)
    skeleton_drift_warning: str = ""
    circuit_breaker: dict[str, Any] | None = Field(default=None, exclude=True)


def _bonus_tokens(bonus: BonusSignals) -> int:
    return estimate_tokens(json.dumps(bonus.model_dump(mode="json"), ensure_ascii=False))


def _trim_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def compact_bonus_signals(bonus: BonusSignals, max_tokens: int = 200) -> BonusSignals:
    """将 BonusSignals 精确压缩至 <= max_tokens（优先保留漂移告警、降级态与反射开关）。"""
    cur = bonus.model_copy(deep=True)
    if _bonus_tokens(cur) <= max_tokens:
        return cur

    # 1) 优先裁掉最易膨胀的辅助指针与样本列表
    cur.adjacent_pointers = []
    cur.quarantine_hits.samples = []
    if len(cur.query_expansions) > 4:
        cur.query_expansions = cur.query_expansions[:4]
    if len(cur.graph_paths) > 3:
        cur.graph_paths = [_trim_text(gp, 56) for gp in cur.graph_paths[:3]]
    else:
        cur.graph_paths = [_trim_text(gp, 56) for gp in cur.graph_paths]
    if _bonus_tokens(cur) <= max_tokens:
        return cur

    # 2) 清空 query_expansions，精简 graph_paths、quarantine notice 与 retcon 摘要
    cur.query_expansions = []
    cur.graph_paths = [_trim_text(gp, 44) for gp in cur.graph_paths[:2]]
    if cur.quarantine_hits.total_hits > 0:
        cur.quarantine_hits.notice = f"隔离区有{cur.quarantine_hits.total_hits}条相关记录未展开"
    cur.retcon_alerts = [
        ra.model_copy(
            update={
                "topic": _trim_text(ra.topic, 20),
                "summary": _trim_text(ra.summary, 20),
            }
        )
        for ra in cur.retcon_alerts[:2]
    ]
    if _bonus_tokens(cur) <= max_tokens:
        return cur

    # 3) 精简 tag_definitions（保留关键键名与 disclosure_required，剔除长文本描述）
    compact_defs: dict[str, dict[str, Any]] = {}
    ordered_tags = sorted(
        cur.tag_definitions.items(),
        key=lambda kv: (
            0 if kv[1].get("disclosure_required") else 1,
            0 if kv[0].startswith(("user.", "core.has_retcon")) else 1,
            kv[0],
        ),
    )
    for tname, meta in ordered_tags:
        compact_defs[tname] = {
            "disclosure_required": bool(meta.get("disclosure_required", False)),
            "rule": _trim_text(str(meta.get("llm_handling_rule") or ""), 20),
        }
    cur.tag_definitions = compact_defs
    if _bonus_tokens(cur) <= max_tokens:
        return cur

    # 4) 若仍超预算，优先保留前 2 条紧凑 retcon_alerts 与安全开关并逐步压缩次要字段
    cur.retcon_alerts = [
        ra.model_copy(
            update={
                "topic": _trim_text(ra.topic, 12),
                "summary": _trim_text(ra.summary, 10),
                "old_record_id": _trim_text(ra.old_record_id, 30),
                "new_record_id": _trim_text(ra.new_record_id, 30),
            }
        )
        for ra in cur.retcon_alerts[:2]
    ]
    if cur.skeleton_drift_warning:
        cur.skeleton_drift_warning = _trim_text(cur.skeleton_drift_warning, 40)
    if cur.quarantine_hits.total_hits > 0:
        cur.quarantine_hits.notice = f"隔离:{cur.quarantine_hits.total_hits}"

    while _bonus_tokens(cur) > max_tokens and cur.tag_definitions:
        # 优先移除无需披露的次要标签
        drop_key = next(
            (k for k, v in cur.tag_definitions.items() if not v.get("disclosure_required")),
            next(reversed(cur.tag_definitions)),
        )
        del cur.tag_definitions[drop_key]

    if _bonus_tokens(cur) > max_tokens:
        cur.graph_paths = cur.graph_paths[:1]
    if _bonus_tokens(cur) > max_tokens:
        cur.quarantine_hits.notice = ""
    if _bonus_tokens(cur) > max_tokens:
        cur.graph_paths = []
    if _bonus_tokens(cur) > max_tokens:
        cur.degraded_modes = [d[:20] for d in cur.degraded_modes[:2]]
    if _bonus_tokens(cur) > max_tokens and len(cur.retcon_alerts) > 1:
        cur.retcon_alerts = [
            ra.model_copy(
                update={
                    "topic": _trim_text(ra.topic, 10),
                    "summary": "",
                    "old_record_id": _trim_text(ra.old_record_id, 24),
                    "new_record_id": _trim_text(ra.new_record_id, 24),
                }
            )
            for ra in cur.retcon_alerts[:2]
        ]
    if _bonus_tokens(cur) > max_tokens and len(cur.retcon_alerts) > 1:
        cur.retcon_alerts = cur.retcon_alerts[:1]
    if _bonus_tokens(cur) > max_tokens and cur.retcon_alerts:
        cur.retcon_alerts = [
            cur.retcon_alerts[0].model_copy(
                update={
                    "topic": _trim_text(cur.retcon_alerts[0].topic, 10),
                    "summary": "",
                    "old_record_id": _trim_text(cur.retcon_alerts[0].old_record_id, 24),
                    "new_record_id": _trim_text(cur.retcon_alerts[0].new_record_id, 24),
                }
            )
        ]
    if _bonus_tokens(cur) > max_tokens:
        cur.retcon_alerts = []
    if _bonus_tokens(cur) > max_tokens and cur.skeleton_drift_warning:
        cur.skeleton_drift_warning = _trim_text(cur.skeleton_drift_warning, 20)
    return cur


class SearchEnvelope(BaseModel):
    """支柱检索统一返回信封：正文载荷与 Bonus 路标物理分离。"""

    query: str
    canon_max_tier: int
    used_tokens: int
    max_tokens: int
    total_candidates: int
    payload: list[PayloadHit] = Field(default_factory=list)
    bonus_signals: BonusSignals = Field(default_factory=BonusSignals)


class BriefQuoteItem(BaseModel):
    """brief_lore 章内定点精选原台词切片。"""

    chunk_id: str
    start_record_id: str
    end_record_id: str
    score: float
    text: str
    truncated: bool = False


class BriefSectionItem(BaseModel):
    """brief_lore 动态编年章节条目（含章节摘要、年份锚点与章内原台词）。"""

    section_id: str
    doc_id: str
    work: str
    doc_type: str = ""
    title_cn: str
    section_title_cn: str
    summary_cn: str = ""
    story_year_min: int | None = None
    story_year_max: int | None = None
    canon_tier: int = 30
    relevance_score: float = 0.0
    cg_refs: list[str] = Field(default_factory=list)
    doc_media_refs: list[dict[str, Any]] = Field(default_factory=list)
    key_quotes: list[BriefQuoteItem] = Field(default_factory=list)


class BriefCausalSubgraph(BaseModel):
    """brief_lore 问题级跨作因果子图（1–2 跳实体路径与去重实体）。"""

    paths: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)
    entity_ids: list[str] = Field(default_factory=list)


class BriefLoreEnvelope(BaseModel):
    """brief_lore 三层动态剧情速览信封（零云端 LLM 本地组装）。"""

    query: str
    sections: list[BriefSectionItem] = Field(default_factory=list)
    causal_subgraph: BriefCausalSubgraph = Field(default_factory=BriefCausalSubgraph)
    used_tokens: int = 0
    max_tokens: int = 3500
    bonus_signals: BonusSignals = Field(default_factory=BonusSignals)
