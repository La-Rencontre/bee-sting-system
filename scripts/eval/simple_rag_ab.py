#!/usr/bin/env python3
"""Interactive local A/B retrieval comparator & single-turn Vanilla RAG exporter.

Place this file at: scripts/eval/simple_rag_ab.py
Run from repo root:
    uv run python scripts/eval/simple_rag_ab.py

Zero cloud LLM quota required. Compares:
  [A] Pure lexical baseline (mode='lexical', neural embedder & reranker disabled)
  [B] Simplified 3-pillar RAG (mode='hybrid' by default; supports `vec:`, `vec-macro:`, `graph:`)
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import inspect
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

# prefix -> (mode_override, query_intent)
# Matches MultiSpaceEngine.search_lore:
#   mode: Literal['hybrid', 'lexical', 'vector', 'graph', 'similar']
#   query_intent: auto | factual_detail | macro_summary | entity_relation | cross_lingual
INTENT_PREFIXES: dict[str, tuple[str, str]] = {
    "vec-macro:": ("vector", "macro_summary"),
    "vec-detail:": ("vector", "factual_detail"),
    "vec-rel:": ("vector", "entity_relation"),
    "vec:": ("vector", "auto"),
    "sem:": ("vector", "auto"),
    "graph:": ("graph", "auto"),
    "lex:": ("lexical", "auto"),
    "detail:": ("hybrid", "factual_detail"),
    "macro:": ("hybrid", "macro_summary"),
    "rel:": ("hybrid", "entity_relation"),
    "xl:": ("hybrid", "cross_lingual"),
    "auto:": ("hybrid", "auto"),
}

NEURAL_ENV_KEYS = (
    "GFL_EMBED_API_BASE",
    "GFL_RERANK_API_BASE",
    "GFL_EMBED_URL",
    "GFL_RERANK_URL",
)


@contextlib.contextmanager
def temporary_env(overrides: dict[str, str | None]) -> Iterator[None]:
    saved: dict[str, str | None] = {}
    for k, v in overrides.items():
        saved[k] = os.environ.get(k)
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        yield
    finally:
        for k, old in saved.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old


def find_project_root(start: Path) -> Path:
    env_root = os.environ.get("GFL_PROJECT_ROOT")
    if env_root:
        candidate = Path(env_root).expanduser().resolve()
        if candidate.exists():
            return candidate
    for p in [start.resolve(), *start.resolve().parents]:
        if (p / "config" / "spaces.yaml").exists() or (p / "pyproject.toml").exists():
            return p
    return Path.cwd().resolve()


def resolve_spaces_config(project_root: Path) -> Path:
    env_val = os.environ.get("GFL_SPACES_CONFIG", "").strip()
    if env_val:
        return Path(env_val).expanduser()
    primary = project_root / "config" / "spaces.yaml"
    if primary.exists():
        return primary
    example = project_root / "config" / "spaces.example.yaml"
    if example.exists():
        return example
    return primary


def setup_default_env(project_root: Path, use_sidecar: bool = True) -> None:
    os.environ.setdefault("GFL_PROJECT_ROOT", str(project_root))
    os.environ.setdefault("GFL_SPACES_CONFIG", str(resolve_spaces_config(project_root)))
    os.environ.setdefault("GFL_STAGING_DB", str(project_root / "data" / "staging.db"))
    if not use_sidecar:
        for k in NEURAL_ENV_KEYS:
            os.environ.pop(k, None)


def _count_index_chunks_ro(index_p1: Path) -> int | None:
    if not index_p1.is_file():
        return None
    try:
        con = sqlite3.connect(index_p1.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            row = con.execute("SELECT COUNT(*) FROM chunks").fetchone()
            return int(row[0]) if row else None
        finally:
            con.close()
    except Exception:
        return None


def read_cartridge_banner(
    project_root: Path, spaces_config: Path, *, use_workspace: bool = False
) -> str:
    """只读读取 official_canon 卡带（或 --workspace 工作态）摘要，便于核对当前加载版本。"""
    if use_workspace:
        ws_dir = project_root / "data" / "derived"
        ws_ledger = project_root / "data" / "ledger.db"
        ws_chunks = _count_index_chunks_ro(ws_dir / "index_p1.db")
        parts = [f"WORKSPACE(ro) path={ws_dir}", f"ledger={ws_ledger.name}"]
        if ws_chunks is not None:
            parts.append(f"chunks={ws_chunks}")
        return " | ".join(parts)

    space_dir = project_root / "cartridges" / "official_canon"
    if spaces_config.exists():
        try:
            from gfl_engine.space_registry import SpaceRegistry

            reg = SpaceRegistry.from_yaml(spaces_config)
            resolved = reg.resolve_space_dir("official_canon", project_root)
            if resolved is not None:
                space_dir = resolved
        except Exception:
            pass
    mf = space_dir / "manifest.json"
    if not mf.exists():
        return f"missing ({space_dir})"
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
        ver = (
            data.get("release_tag")
            or data.get("version")
            or f"schema={data.get('schema_version', '?')}/{data.get('hash_contract_version', '?')}"
        )
        chunks = _count_index_chunks_ro(space_dir / "index_p1.db") or (
            data.get("chunks_count")
            or data.get("total_chunks")
            or data.get("updated_chunks_synced")
        )
        trees = data.get("tree_nodes_count")
        media = data.get("elmo_media_count")
        built = data.get("built_at") or data.get("published_at") or ""
        parts = [f"path={space_dir}", str(ver)]
        if chunks is not None:
            parts.append(f"chunks={chunks}")
        if trees is not None:
            parts.append(f"tree={trees}")
        if media is not None:
            parts.append(f"media={media}")
        if built:
            parts.append(f"built={built}")
        return " | ".join(parts)
    except Exception as exc:
        return f"unreadable ({exc})"


def check_workspace_ahead_notice(project_root: Path, spaces_config: Path) -> str | None:
    """检查工作态 data/derived 是否领先于已发布卡带，提前给出清晰提示。"""
    ws_p1 = project_root / "data" / "derived" / "index_p1.db"
    ws_ledger = project_root / "data" / "ledger.db"
    if not ws_p1.is_file() or not ws_ledger.is_file():
        return None
    space_dir = project_root / "cartridges" / "official_canon"
    if spaces_config.exists():
        try:
            from gfl_engine.space_registry import SpaceRegistry

            reg = SpaceRegistry.from_yaml(spaces_config)
            resolved = reg.resolve_space_dir("official_canon", project_root)
            if resolved is not None:
                space_dir = resolved
        except Exception:
            pass
    pub_p1 = space_dir / "index_p1.db"
    if not pub_p1.is_file():
        return None
    ws_cnt = _count_index_chunks_ro(ws_p1)
    pub_cnt = _count_index_chunks_ro(pub_p1)
    if ws_cnt is not None and pub_cnt is not None and ws_cnt != pub_cnt:
        return (
            f"检测到工作态 data/derived/ 含未发布更新（工作态 {ws_cnt} 片 "
            f"vs 已发布卡带 {pub_cnt} 片，尚未执行 Stage 4 发布至 cartridges/official_canon/）；"
            "如需试查工作态新数据请加 --workspace"
        )
    return None


def add_workspace_src_to_syspath(project_root: Path) -> None:
    for rel in (
        "packages/engine/src",
        "packages/mcp_server/src",
        "packages/compiler/src",
    ):
        src_dir = project_root / rel
        if src_dir.exists() and str(src_dir) not in sys.path:
            sys.path.insert(0, str(src_dir))


def check_http_health(base_url: str, timeout: float = 1.5) -> tuple[bool, str]:
    if not base_url:
        return False, "disabled"
    root = base_url.rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    for path in ("/health", "/v1/models", ""):
        url = f"{root}{path}"
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if 200 <= resp.status < 500:
                    return True, f"HTTP {resp.status} ({url})"
        except urllib.error.HTTPError as exc:
            if 200 <= exc.code < 500:
                return True, f"HTTP {exc.code} ({url})"
        except Exception:
            continue
    return False, f"unreachable ({root})"


def to_plain(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        stripped = obj.strip()
        if stripped.startswith(("{", "[")):
            try:
                return json.loads(stripped)
            except Exception:
                return obj
        return obj
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): to_plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [to_plain(v) for v in obj]
    if hasattr(obj, "model_dump") and callable(obj.model_dump):
        return to_plain(obj.model_dump())
    if hasattr(obj, "dict") and callable(obj.dict):
        try:
            return to_plain(obj.dict())
        except Exception:
            pass
    if dataclasses.is_dataclass(obj):
        return to_plain(dataclasses.asdict(obj))
    if hasattr(obj, "__dict__"):
        return to_plain(vars(obj))
    return str(obj)


def estimate_tokens(text: str) -> int:
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return int(cjk * 0.65 + other * 0.30)


def filter_kwargs_for_callable(fn: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return kwargs
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {k: v for k, v in kwargs.items() if k in params}


def disable_neural_endpoints(engine: Any) -> list[str]:
    """Force-clear any hardcoded/fallback neural HTTP endpoints on a lexical baseline engine."""
    cleared: list[str] = []
    targets = [engine]
    for sub_name in ("reranker", "embedder", "_reranker", "_embedder"):
        sub = getattr(engine, sub_name, None)
        if sub is not None:
            targets.append(sub)
    for target in targets:
        t_name = type(target).__name__
        for attr in (
            "rerank_url",
            "embed_url",
            "api_base",
            "base_url",
            "endpoint",
            "url",
            "_rerank_url",
            "_embed_url",
            "_api_base",
            "_base_url",
            "_url",
        ):
            if hasattr(target, attr):
                val = getattr(target, attr)
                if isinstance(val, str) and val.strip():
                    try:
                        setattr(target, attr, "")
                        cleared.append(f"{t_name}.{attr}")
                    except Exception:
                        pass
    return cleared


def instantiate_engine(
    project_root: Path,
    spaces_config: Path,
    embed_url: str,
    rerank_url: str,
    *,
    disable_neural: bool = False,
    use_workspace: bool = False,
) -> tuple[Any, str]:
    """Instantiate MultiSpaceEngine matching exact constructor signature."""
    from gfl_engine.space_registry import MultiSpaceEngine

    env_overrides: dict[str, str | None] = (
        {k: None for k in NEURAL_ENV_KEYS} if disable_neural else {}
    )
    extra_paths: dict[str, Any] = {}
    if use_workspace:
        extra_paths["official_dir_override"] = project_root / "data" / "derived"
        extra_paths["official_ledger_override"] = project_root / "data" / "ledger.db"

    with temporary_env(env_overrides):
        kwargs = filter_kwargs_for_callable(
            MultiSpaceEngine.__init__,
            {
                "spaces_config_path": spaces_config,
                "repo_root": project_root,
                "embed_url": "" if disable_neural else (embed_url or None),
                "rerank_url": "" if disable_neural else (rerank_url or None),
                **extra_paths,
            },
        )
        eng = MultiSpaceEngine(**kwargs)

    if disable_neural:
        cleared = disable_neural_endpoints(eng)
        suffix = f"cleared={','.join(cleared)}" if cleared else "no-neural"
        return eng, f"MultiSpaceEngine({suffix})"
    return eng, "MultiSpaceEngine(embed+rerank)"


class EngineAdapter:
    """Thin adapter around MultiSpaceEngine."""

    def __init__(self, engine: Any, label: str, strip_neural_env: bool = False) -> None:
        self.engine = engine
        self.label = label
        self.strip_neural_env = strip_neural_env

    def warmup(self) -> float:
        t0 = time.perf_counter()
        if hasattr(self.engine, "warmup") and callable(self.engine.warmup):
            self.engine.warmup()
        return (time.perf_counter() - t0) * 1000.0

    def search(
        self,
        query: str = "",
        *,
        mode: str = "hybrid",
        query_intent: str = "auto",
        spaces: list[str] | None = None,
        canon_max_tier: int = 50,
        limit: int = 5,
        max_tokens: int = 4000,
        seed_record_id: str | None = None,
        vector_view: str = "text",
        exclude_same_doc: bool = True,
    ) -> tuple[dict[str, Any], float]:
        fn = getattr(self.engine, "search_lore", None) or getattr(self.engine, "search", None)
        if not callable(fn):
            raise AttributeError(f"{type(self.engine).__name__} 缺少 search_lore/search 方法")

        kwargs = filter_kwargs_for_callable(
            fn,
            {
                "query": query,
                "mode": mode,
                "query_intent": query_intent,
                "spaces": spaces,
                "canon_max_tier": canon_max_tier,
                "limit": limit,
                "max_tokens": max_tokens,
                "seed_record_id": seed_record_id,
                "vector_view": vector_view,
                "exclude_same_doc": exclude_same_doc,
            },
        )
        env_overrides = {k: None for k in NEURAL_ENV_KEYS} if self.strip_neural_env else {}
        t0 = time.perf_counter()
        with temporary_env(env_overrides):
            raw = fn(**kwargs)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return normalize_search_response(to_plain(raw)), elapsed_ms

    def fetch_context(
        self,
        record_id: str,
        *,
        end_record_id: str | None = None,
        before_lines: int = 5,
        after_lines: int = 20,
        include_translations: bool = True,
        max_tokens: int = 2400,
    ) -> dict[str, Any]:
        fn = getattr(self.engine, "fetch_context", None)
        if not callable(fn):
            raise AttributeError(f"{type(self.engine).__name__} 缺少 fetch_context 方法")
        kwargs = filter_kwargs_for_callable(
            fn,
            {
                "record_id": record_id,
                "end_record_id": end_record_id,
                "before_lines": before_lines,
                "after_lines": after_lines,
                "include_translations": include_translations,
                "max_tokens": max_tokens,
            },
        )
        return to_plain(fn(**kwargs))

    def brief(
        self,
        query: str,
        *,
        canon_max_tier: int = 50,
        max_sections: int = 5,
        quotes_per_section: int = 2,
        max_tokens: int = 3500,
    ) -> tuple[dict[str, Any], float]:
        fn = getattr(self.engine, "brief_lore", None)
        if not callable(fn):
            raise AttributeError(f"{type(self.engine).__name__} 缺少 brief_lore 方法")
        kwargs = filter_kwargs_for_callable(
            fn,
            {
                "query": query,
                "canon_max_tier": canon_max_tier,
                "max_sections": max_sections,
                "quotes_per_section": quotes_per_section,
                "max_tokens": max_tokens,
            },
        )
        env_overrides = {k: None for k in NEURAL_ENV_KEYS} if self.strip_neural_env else {}
        t0 = time.perf_counter()
        with temporary_env(env_overrides):
            raw = fn(**kwargs)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return to_plain(raw), elapsed_ms


def _parse_spaces_arg(raw: str) -> list[str] | None:
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in {"all", "*", "全部"}:
        return None
    items = [part.strip() for part in cleaned.split(",") if part.strip()]
    return items or None


def lookup_db_section_summary(
    project_root: Path,
    section_id: str,
    *,
    space_id: str = "official_canon",
    spaces_config: Path | None = None,
    use_workspace: bool = False,
) -> tuple[str, str]:
    """Read-only helper for :show to inspect book_tree_nodes.summary_cn in the hit's space."""
    if not section_id:
        return "", ""
    eff_space = space_id or "official_canon"
    space_dir: Path | None = None
    if use_workspace and eff_space == "official_canon":
        space_dir = project_root / "data" / "derived"
    elif spaces_config and spaces_config.exists():
        try:
            from gfl_engine.space_registry import SpaceRegistry

            reg = SpaceRegistry.from_yaml(spaces_config)
            space_dir = reg.resolve_space_dir(eff_space, project_root)
        except Exception:
            space_dir = None
    if space_dir is None:
        space_dir = project_root / "cartridges" / eff_space
    p1_db = space_dir / "index_p1.db"
    if not p1_db.exists():
        return "", ""
    try:
        con = sqlite3.connect(p1_db.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            row = con.execute(
                "SELECT title_cn, summary_cn FROM book_tree_nodes WHERE section_id = ?",
                (section_id,),
            ).fetchone()
        finally:
            con.close()
        if row:
            return str(row[0] or ""), str(row[1] or "")
    except Exception:
        pass
    return "", ""


def normalize_search_response(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {"hits": [], "bonus_signals": {}, "raw": data}
    payload = data.get("payload", data)
    hits: list[dict[str, Any]] = []
    if isinstance(payload, list):
        hits = [h for h in payload if isinstance(h, dict)]
    elif isinstance(payload, dict):
        for key in ("hits", "results", "items", "chunks", "records"):
            val = payload.get(key)
            if isinstance(val, list):
                hits = [h for h in val if isinstance(h, dict)]
                break
    bonus = data.get("bonus_signals")
    if not isinstance(bonus, dict):
        bonus = {}
    return {"hits": hits, "bonus_signals": bonus, "raw": data}


def extract_hit_fields(hit: dict[str, Any]) -> dict[str, Any]:
    facets = hit.get("facets") if isinstance(hit.get("facets"), dict) else {}
    record_id = (
        hit.get("start_record_id") or hit.get("record_id") or hit.get("anchor_record_id") or ""
    )
    end_record_id = hit.get("end_record_id") or ""
    doc_id = hit.get("doc_id") or ""
    section_id = hit.get("section_id") or ""
    work = hit.get("work") or facets.get("core.work") or "?"
    doc_type = hit.get("doc_type") or facets.get("core.doc_type") or ""
    title = (
        hit.get("title_cn")
        or hit.get("doc_title")
        or hit.get("section_title")
        or hit.get("title")
        or doc_id
    )
    score = (
        hit.get("final_score")
        if hit.get("final_score") is not None
        else hit.get("rerank_score")
        if hit.get("rerank_score") is not None
        else hit.get("score")
        if hit.get("score") is not None
        else hit.get("rrf_score")
    )
    tier = hit.get("canon_tier")
    space_id = hit.get("space_id") or "official_canon"
    summary_cn = (
        hit.get("section_summary_cn")
        or facets.get("core.summary_cn")
        or hit.get("summary_cn")
        or ""
    ).strip()
    context_prefix = (hit.get("context_prefix") or "").strip()
    raw_text = (hit.get("raw_text") or hit.get("text") or hit.get("snippet") or "").strip()
    graph_paths = facets.get("lore.graph_paths") or hit.get("graph_paths") or []
    sources = hit.get("sources") or hit.get("pillars") or []
    return {
        "record_id": str(record_id),
        "end_record_id": str(end_record_id),
        "doc_id": str(doc_id),
        "section_id": str(section_id),
        "work": str(work),
        "doc_type": str(doc_type),
        "title": str(title),
        "score": float(score) if isinstance(score, (int, float)) else None,
        "canon_tier": tier,
        "space_id": str(space_id),
        "summary_cn": summary_cn,
        "context_prefix": context_prefix,
        "raw_text": raw_text,
        "graph_paths": graph_paths if isinstance(graph_paths, list) else [str(graph_paths)],
        "sources": sources if isinstance(sources, list) else [str(sources)],
    }


def compact_text(text: str, max_chars: int = 160) -> str:
    one_line = " ".join(text.split())
    if len(one_line) <= max_chars:
        return one_line
    return one_line[: max_chars - 1] + "…"


def parse_intent_prefix(raw_input: str) -> tuple[str, str, str]:
    stripped = raw_input.strip()
    lower = stripped.lower()
    for prefix, (mode_override, intent) in INTENT_PREFIXES.items():
        if lower.startswith(prefix):
            return mode_override, intent, stripped[len(prefix) :].strip()
    return "hybrid", "auto", stripped


def sort_hits_by_score_desc(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按得分从高到低排序命中切片（缺失得分排在末尾）。"""

    def _key(item: dict[str, Any]) -> tuple[bool, float]:
        sc = extract_hit_fields(item)["score"]
        return (sc is None, -(sc if sc is not None else float("-inf")))

    return sorted(hits, key=_key)


def print_result_block(
    header: str,
    resp: dict[str, Any],
    elapsed_ms: float,
    show_summary: bool = True,
) -> None:
    hits = sort_hits_by_score_desc(resp.get("hits", []))
    bonus = resp.get("bonus_signals", {})
    degraded = bonus.get("degraded_modes") or []
    q_hits = bonus.get("quarantine_hits")
    retcons = bonus.get("retcon_alerts") or []
    g_paths = bonus.get("graph_paths") or []

    print(f"\n{'=' * 78}")
    print(f"{header}  |  耗时: {elapsed_ms:.1f} ms  |  命中: {len(hits)} 条")
    if degraded:
        print(f"  [降级模式] {', '.join(map(str, degraded))}")
    if isinstance(q_hits, dict) and q_hits.get("total_hits", 0):
        print(f"  [隔离区哨兵] quarantine_hits={q_hits.get('total_hits')}")
    if retcons:
        retcon_preview = compact_text(json.dumps(retcons, ensure_ascii=False), 120)
        print(f"  [吃书预警] {len(retcons)} 条: {retcon_preview}")
    if g_paths:
        print(f"  [图谱桥接] {' | '.join(map(str, g_paths[:3]))}")
    print("-" * 78)

    if not hits:
        print("  (无命中结果)")
        return

    for idx, raw_hit in enumerate(hits, start=1):
        f = extract_hit_fields(raw_hit)
        score_s = f"{f['score']:.4f}" if f["score"] is not None else "N/A"
        tier_s = f"tier={f['canon_tier']}" if f["canon_tier"] is not None else "tier=?"
        rec_s = f["record_id"] or f["doc_id"]
        src_s = f" | src={','.join(map(str, f['sources']))}" if f["sources"] else ""
        meta_tag = f"{f['work']}/{f['doc_type'] or 'doc'} | {tier_s} | {f['space_id']}{src_s}"
        print(f"  #{idx} [{score_s}] [{meta_tag}] {f['title']}")
        print(f"      anchor: {rec_s}  (doc: {f['doc_id']})")
        if show_summary and f["summary_cn"]:
            print(f"      摘要: {compact_text(f['summary_cn'], 150)}")
        elif f["context_prefix"]:
            print(f"      语境: {compact_text(f['context_prefix'], 150)}")
        if f["raw_text"]:
            print(f"      原文: {compact_text(f['raw_text'], 160)}")
        if f["graph_paths"]:
            print(f"      路径: {compact_text(' ; '.join(map(str, f['graph_paths'][:2])), 150)}")


def format_fetched_context(ctx_data: dict[str, Any]) -> str:
    payload = ctx_data.get("payload", ctx_data)
    if isinstance(payload, str):
        return payload.strip()
    if not isinstance(payload, dict):
        return json.dumps(payload, ensure_ascii=False, indent=2)

    lines: list[str] = []
    for key in ("lines", "units", "records", "context_lines", "entries"):
        items = payload.get(key)
        if isinstance(items, list) and items:
            for item in items:
                if isinstance(item, dict):
                    rid = item.get("record_id") or item.get("unit_id") or ""
                    spk = item.get("speaker_raw") or item.get("speaker") or ""
                    txt = (
                        item.get("text_primary")
                        or item.get("text_cn")
                        or item.get("content_cn")
                        or item.get("text")
                        or item.get("raw_text")
                        or ""
                    )
                    prefix = f"[{rid}] " if rid else ""
                    if spk:
                        lines.append(f"{prefix}{spk}: {txt}")
                    else:
                        lines.append(f"{prefix}{txt}")
                else:
                    lines.append(str(item))
            break

    if not lines:
        for key in ("context_text", "text", "raw_text", "content"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                lines.append(val.strip())
                break

    media_detail = payload.get("media_asset_detail")
    if isinstance(media_detail, dict) and media_detail:
        lines.append("[VLM 情报图结构化解析]")
        lines.append(json.dumps(media_detail, ensure_ascii=False, indent=2))

    media_refs = payload.get("media_refs")
    if isinstance(media_refs, list) and media_refs:
        lines.append(f"[关联多模态附件 (共 {len(media_refs)} 项)]")
        for idx, ref in enumerate(media_refs, 1):
            if isinstance(ref, dict):
                aid = ref.get("asset_id") or ""
                cap = ref.get("caption_cn") or ref.get("paired_caption") or "(无图注)"
                rpath = (
                    ref.get("resolved_path")
                    or ref.get("absolute_path")
                    or ref.get("relative_path")
                    or ""
                )
                lines.append(f"  - [{idx}] asset_id={aid} | caption={cap} | resolved_path={rpath}")
            else:
                lines.append(f"  - [{idx}] {ref}")

    if not lines:
        return json.dumps(payload, ensure_ascii=False, indent=2)
    return "\n".join(lines)


def build_vanilla_rag_prompt(
    query: str,
    group_label: str,
    hits: list[dict[str, Any]],
    adapter: EngineAdapter,
    before_lines: int = 5,
    after_lines: int = 20,
) -> str:
    blocks: list[str] = []
    for idx, raw_hit in enumerate(hits, start=1):
        f = extract_hit_fields(raw_hit)
        anchor = f["record_id"]
        expanded = ""
        if anchor:
            try:
                ctx = adapter.fetch_context(
                    anchor,
                    before_lines=before_lines,
                    after_lines=after_lines,
                    include_translations=True,
                )
                expanded = format_fetched_context(ctx)
            except Exception as exc:
                expanded = f"(fetch_context 失败: {exc})\n{f['raw_text']}"
        else:
            expanded = f["raw_text"]

        hdr = (
            f"### 资料 #{idx} | {f['work']} | {f['title']}"
            f" | tier={f['canon_tier']} | space={f['space_id']}"
        )
        block = [
            hdr,
            f"- 不可变锚点：`doc_id={f['doc_id']}` / `record_id={anchor or 'N/A'}`",
        ]
        if f["summary_cn"]:
            block.append(f"- 章节/切片摘要：{f['summary_cn']}")
        if f["graph_paths"]:
            block.append(f"- 图谱桥接路径：{' ; '.join(map(str, f['graph_paths'][:3]))}")
        block.append("```text")
        block.append(expanded.strip() or "(空)")
        block.append("```")
        blocks.append("\n".join(block))

    joined_blocks = "\n\n".join(blocks) if blocks else "(本次检索未命中任何资料)"
    return f"""你正在参与一次单轮极简 RAG（Vanilla RAG）对照测试（资料来源组：{group_label}）。

【严格作答规则】
1. 仅依据下方提供的资料作答，**严禁使用预训练记忆补充资料中未提及的剧情、年代或台词**。
2. 每一条事实论断必须附带对应资料中的不可变 `doc_id` / `record_id`。
3. 若下方资料不足以回答问题或存在视角/版本冲突，请直接指出“所给资料未查得实证”或并列呈现差异。

【考据问题】
{query}

【单轮检索召回资料（已展开前 {before_lines} / 后 {after_lines} 行上下文）】

{joined_blocks}
"""


def append_log(log_path: Path, entry: dict[str, Any]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def run_ab_query(
    raw_query: str,
    lexical_adapter: EngineAdapter,
    hybrid_adapter: EngineAdapter,
    *,
    spaces: list[str] | None = None,
    canon_max_tier: int,
    limit: int,
    log_path: Path,
) -> dict[str, Any]:
    mode_b, intent, query = parse_intent_prefix(raw_query)
    if not query:
        return {}

    resp_a, ms_a = lexical_adapter.search(
        query,
        mode="lexical",
        query_intent="auto",
        spaces=spaces,
        canon_max_tier=canon_max_tier,
        limit=limit,
    )
    resp_b, ms_b = hybrid_adapter.search(
        query,
        mode=mode_b,
        query_intent=intent,
        spaces=spaces,
        canon_max_tier=canon_max_tier,
        limit=limit,
    )

    resp_a["hits"] = sort_hits_by_score_desc(resp_a.get("hits", []))
    resp_b["hits"] = sort_hits_by_score_desc(resp_b.get("hits", []))

    spaces_label = ",".join(spaces) if spaces else "all"
    print(
        f"\n>>> 查询: {query}  (mode_b={mode_b}, intent={intent}, "
        f"spaces={spaces_label}, tier={canon_max_tier}, top_k={limit})"
    )
    print_result_block(
        f"[对照组 A: 纯词法无AI基线 / {lexical_adapter.label}]",
        resp_a,
        ms_a,
        show_summary=False,
    )
    print_result_block(
        f"[实验组 B: {mode_b.upper()} / {hybrid_adapter.label}]",
        resp_b,
        ms_b,
        show_summary=True,
    )

    a_docs = {extract_hit_fields(h)["doc_id"] for h in resp_a.get("hits", []) if h}
    b_docs = {extract_hit_fields(h)["doc_id"] for h in resp_b.get("hits", []) if h}
    only_b = sorted(b_docs - a_docs)
    print(f"\n[A/B 摘要] A 耗时 {ms_a:.1f}ms vs B 耗时 {ms_b:.1f}ms | B 独有文档数: {len(only_b)}")
    if only_b:
        print(f"           B 独有 doc_id: {', '.join(only_b[:5])}")

    record = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "query": query,
        "mode_b": mode_b,
        "query_intent": intent,
        "canon_max_tier": canon_max_tier,
        "limit": limit,
        "group_a": {
            "ms": round(ms_a, 2),
            "degraded": resp_a.get("bonus_signals", {}).get("degraded_modes", []),
            "top_docs": [extract_hit_fields(h)["doc_id"] for h in resp_a.get("hits", [])],
            "top_records": [extract_hit_fields(h)["record_id"] for h in resp_a.get("hits", [])],
        },
        "group_b": {
            "ms": round(ms_b, 2),
            "degraded": resp_b.get("bonus_signals", {}).get("degraded_modes", []),
            "graph_paths": resp_b.get("bonus_signals", {}).get("graph_paths", []),
            "top_docs": [extract_hit_fields(h)["doc_id"] for h in resp_b.get("hits", [])],
            "top_records": [extract_hit_fields(h)["record_id"] for h in resp_b.get("hits", [])],
        },
    }
    append_log(log_path, record)
    return {
        "query": query,
        "mode_b": mode_b,
        "intent": intent,
        "resp_a": resp_a,
        "resp_b": resp_b,
    }


def print_brief_result(brief: dict[str, Any], elapsed_ms: float) -> None:
    """格式化打印 brief_lore 三层动态剧情速览结果。"""
    bonus = brief.get("bonus_signals") or {}
    deg = bonus.get("degraded_modes") or []
    print(f"\n[brief_lore 动态剧情速览]  耗时: {elapsed_ms:.1f} ms")
    print(
        f"  used_tokens={brief.get('used_tokens', 0)}/{brief.get('max_tokens', 0)} | "
        f"degraded={deg or '无 (满血)'}"
    )
    sub = brief.get("causal_subgraph") or {}
    paths = sub.get("paths") or []
    ents = sub.get("entities") or []
    print("-" * 78)
    print(f"  [二层·跨作因果子图] 实体({len(ents)}): {', '.join(ents[:10]) or '无'}")
    for p_str in paths:
        print(f"    • {p_str}")
    sections = sorted(
        brief.get("sections") or [],
        key=lambda s: float(s.get("relevance_score") or 0.0),
        reverse=True,
    )
    print("-" * 78)
    print(f"  [一层/三层·按得分降序章节概览 & 定点台词] 共 {len(sections)} 节:")
    for idx, sec in enumerate(sections, 1):
        ymin = sec.get("story_year_min")
        ymax = sec.get("story_year_max")
        yr_s = (
            f"{ymin}"
            if ymin == ymax and ymin is not None
            else (f"{ymin}-{ymax}" if ymin is not None else "年份未知")
        )
        print(
            f"\n  #{idx} [{yr_s}] [{sec.get('work')}] {sec.get('title_cn')} / "
            f"{sec.get('section_title_cn')} (score={sec.get('relevance_score', 0.0):.4f}, "
            f"section_id={sec.get('section_id')})"
        )
        if sec.get("summary_cn"):
            print(f"      摘要: {compact_text(str(sec['summary_cn']), 220)}")
        quotes = sorted(
            sec.get("key_quotes") or [],
            key=lambda q: float(q.get("score") or 0.0),
            reverse=True,
        )
        for q_idx, qt in enumerate(quotes, 1):
            print(
                f"      台词#{q_idx} [{qt.get('score', 0.0):.4f}] "
                f"({qt.get('start_record_id')} .. {qt.get('end_record_id')}):"
            )
            print(f"        {compact_text(str(qt.get('text') or ''), 220)}")


def print_help() -> None:
    print(
        """
可用指令与意图前缀：
  直接输入问题             -> hybrid + auto，并排运行 A(纯词法无AI) vs B(简化三支柱RAG)
  :brief <问题>            -> 调用 brief_lore 生成三层动态剧情速览（编年章节+因果子图+定点台词）
  vec: / sem: <问题>       -> B 组跑纯向量语义检索 (mode=vector, intent=auto)
  vec-macro: <问题>        -> B 组跑纯向量 + 宏观摘要权重 (mode=vector, intent=macro_summary)
  graph: <问题>            -> B 组跑纯支柱三图谱检索 (mode=graph)
  detail: <问题>           -> hybrid + factual_detail (精确台词/细节)
  macro: <问题>            -> hybrid + macro_summary  (宏观战役/编年)
  rel: <问题>              -> hybrid + entity_relation (跨作关系/多跳图谱)
  xl: <问题>               -> hybrid + cross_lingual  (外文缩写/术语穿透)
  :show <编号>             -> 打印 B 组第 N 条的完整命中切片 + 库内章节摘要 + 前5后20行上下文
  :sim <编号> [视图]       -> 取 B 组第 N 条 record_id 执行跨文档向量跳跃 (text|summary|blend)
  :export [文件名]         -> 展开 B 组 Top-K 上下文，导出单轮 Vanilla RAG Prompt
  :export-a [文件名]       -> 展开 A 组 Top-K 上下文，导出纯词法对照单轮 Prompt
  :tier <数字>             -> 切换 canon_max_tier (默认 50 全层级可见；设 30 可仅限正史)
  :space <名称|all>        -> 切换检索空间 (all / official_canon / private_notes，支持逗号分隔)
  :k <数字>                -> 切换 Top-K 数量 (默认 5)
  :help                    -> 显示本帮助
  :quit / :q               -> 退出
"""
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="本地零额度 A/B 检索对照台与单轮 Prompt 导出器")
    parser.add_argument("--query", "-q", type=str, default="", help="单次非交互查询后退出")
    parser.add_argument("--batch", type=Path, default=None, help="批量问题文件（每行一题）")
    parser.add_argument("--limit", "-k", type=int, default=5, help="Top-K 命中数量（默认 5）")
    parser.add_argument("--tier", type=int, default=50, help="canon_max_tier（默认 50 全层级）")
    parser.add_argument(
        "--space",
        type=str,
        default="all",
        help="检索空间过滤（默认 all；可传 private_notes / official_canon 或逗号分隔）",
    )
    parser.add_argument("--no-sidecar", action="store_true", help="强制禁用本地推理边车")
    parser.add_argument(
        "--workspace",
        "-w",
        action="store_true",
        help="只读挂载工作态 data/ledger.db + data/derived/（用于 Stage 4 发布前验收新数据）",
    )
    parser.add_argument(
        "--export-on-single", action="store_true", help="--query 模式下自动导出单轮 Prompt"
    )
    args = parser.parse_args()

    project_root = find_project_root(Path(__file__).resolve())
    setup_default_env(project_root, use_sidecar=not args.no_sidecar)
    add_workspace_src_to_syspath(project_root)

    spaces_config = Path(os.environ["GFL_SPACES_CONFIG"])
    embed_base = ""
    rerank_base = ""
    if not args.no_sidecar:
        try:
            from gfl_engine.inference_config import load_inference_config

            inf_cfg = load_inference_config(project_root)
            embed_base = (
                os.environ.get("GFL_EMBED_API_BASE") or inf_cfg.embedder.base_url or ""
            ).strip()
            rerank_base = (
                os.environ.get("GFL_RERANK_API_BASE") or inf_cfg.reranker.base_url or ""
            ).strip()
        except Exception:
            embed_base = os.environ.get("GFL_EMBED_API_BASE", "http://127.0.0.1:18081/v1")
            rerank_base = os.environ.get("GFL_RERANK_API_BASE", "http://127.0.0.1:18082")
    log_path = project_root / "data" / "derived" / "simple_rag_ab_log.jsonl"
    export_dir = project_root / "data" / "derived"

    print(f"[初始化] 项目根目录: {project_root}")
    print(f"[初始化] 空间配置:   {spaces_config}")
    print(
        f"[初始化] 官方卡带:   "
        f"{read_cartridge_banner(project_root, spaces_config, use_workspace=args.workspace)}"
    )
    if not args.workspace:
        ahead_msg = check_workspace_ahead_notice(project_root, spaces_config)
        if ahead_msg:
            print(f"[提示] {ahead_msg}")
    if not args.no_sidecar:
        ok_e, msg_e = check_http_health(embed_base)
        ok_r, msg_r = check_http_health(rerank_base)
        print(f"[边车探测] Embedder ({embed_base}): {'OK' if ok_e else 'OFFLINE'} - {msg_e}")
        print(f"[边车探测] Reranker ({rerank_base}): {'OK' if ok_r else 'OFFLINE'} - {msg_r}")
        if not ok_e or not ok_r:
            print(
                "  提示: 如需满血对照，请先运行: "
                "uv run python scripts/local_inference/sidecar.py start --profile auto"
            )

    try:
        hybrid_eng, hybrid_src = instantiate_engine(
            project_root,
            spaces_config,
            "" if args.no_sidecar else "",
            "" if args.no_sidecar else "",
            disable_neural=args.no_sidecar,
            use_workspace=args.workspace,
        )
    except Exception as exc:
        print(f"[错误] 实验组 B 引擎初始化失败: {exc}", file=sys.stderr)
        return 1

    hybrid_adapter = EngineAdapter(hybrid_eng, hybrid_src, strip_neural_env=args.no_sidecar)
    warm_b = hybrid_adapter.warmup()
    print(f"[预热完成] 实验组 B ({hybrid_adapter.label}) 耗时 {warm_b:.1f} ms")

    try:
        lex_eng, lex_src = instantiate_engine(
            project_root,
            spaces_config,
            "",
            "",
            disable_neural=True,
            use_workspace=args.workspace,
        )
        lexical_adapter = EngineAdapter(lex_eng, f"NoAI-Lexical/{lex_src}", strip_neural_env=True)
        warm_a = lexical_adapter.warmup()
        print(f"[预热完成] 对照组 A ({lexical_adapter.label}) 耗时 {warm_a:.1f} ms")
    except Exception as exc:
        print(f"[提示] 无法独立构建无边车词法引擎({exc})，A 组将复用 B 组引擎跑 mode=lexical")
        lexical_adapter = EngineAdapter(hybrid_eng, "Lexical-SharedEngine", strip_neural_env=True)

    canon_max_tier = args.tier
    top_k = args.limit
    active_spaces = _parse_spaces_arg(args.space)
    last_state: dict[str, Any] = {}

    if args.query:
        if args.query.startswith(":brief "):
            b_query = args.query.split(maxsplit=1)[1].strip()
            brief_res, brief_ms = hybrid_adapter.brief(
                b_query,
                canon_max_tier=canon_max_tier,
                max_sections=top_k,
            )
            print_brief_result(brief_res, brief_ms)
            return 0
        last_state = run_ab_query(
            args.query,
            lexical_adapter,
            hybrid_adapter,
            spaces=active_spaces,
            canon_max_tier=canon_max_tier,
            limit=top_k,
            log_path=log_path,
        )
        if args.export_on_single and last_state:
            out_path = export_dir / "last_vanilla_prompt.md"
            prompt_text = build_vanilla_rag_prompt(
                last_state["query"],
                "实验组 B（简化三支柱 RAG）",
                last_state["resp_b"].get("hits", []),
                hybrid_adapter,
            )
            out_path.write_text(prompt_text, encoding="utf-8")
            print(
                f"\n[已导出单轮 Prompt] {out_path} "
                f"({len(prompt_text)} 字 / ~{estimate_tokens(prompt_text)} Token)"
            )
        return 0

    if args.batch:
        if not args.batch.exists():
            print(f"[错误] 批量文件不存在: {args.batch}", file=sys.stderr)
            return 1
        questions = [
            line.strip()
            for line in args.batch.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        for idx, q in enumerate(questions, start=1):
            print(f"\n################ 批量测试 {idx}/{len(questions)} ################")
            run_ab_query(
                q,
                lexical_adapter,
                hybrid_adapter,
                spaces=active_spaces,
                canon_max_tier=canon_max_tier,
                limit=top_k,
                log_path=log_path,
            )
        print(f"\n[批量完成] 已写入记录: {log_path}")
        return 0

    print_help()
    while True:
        try:
            line = input("\nGFL-AB> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出。")
            break

        if not line:
            continue
        if line in (":q", ":quit", ":exit"):
            break
        if line in (":h", ":help"):
            print_help()
            continue
        if line.startswith(":space"):
            arg_sp = line.split(maxsplit=1)[1] if len(line.split(maxsplit=1)) > 1 else ""
            if not arg_sp.strip():
                cur = ",".join(active_spaces) if active_spaces else "all"
                print(f"[当前空间] {cur}  (用法: :space all | private_notes | official_canon)")
            else:
                active_spaces = _parse_spaces_arg(arg_sp)
                cur = ",".join(active_spaces) if active_spaces else "all"
                print(f"[配置更新] spaces = {cur}")
            continue
        if line.startswith(":tier "):
            try:
                canon_max_tier = int(line.split(maxsplit=1)[1])
                print(f"[配置更新] canon_max_tier = {canon_max_tier}")
            except ValueError:
                print("[错误] 用法: :tier 30")
            continue
        if line.startswith(":k "):
            try:
                top_k = max(1, min(20, int(line.split(maxsplit=1)[1])))
                print(f"[配置更新] top_k = {top_k}")
            except ValueError:
                print("[错误] 用法: :k 5")
            continue
        if line.startswith(":show "):
            if not last_state:
                print("[提示] 请先执行一次查询。")
                continue
            try:
                idx = int(line.split(maxsplit=1)[1]) - 1
                hits = last_state["resp_b"].get("hits", [])
                hit = hits[idx]
            except (ValueError, IndexError):
                print("[错误] 编号越界，用法: :show 1")
                continue
            f = extract_hit_fields(hit)
            print(
                f"\n--- #{idx + 1} 完整命中切片 "
                f"({f['space_id']} | {f['work']} | {f['title']} | {f['record_id']}) ---"
            )
            sec_title, sec_summary = lookup_db_section_summary(
                project_root,
                f["section_id"],
                space_id=f["space_id"],
                spaces_config=spaces_config,
                use_workspace=args.workspace,
            )
            if sec_summary:
                print(
                    f"[DB章节摘要 | {f['space_id']} | {f['section_id']} {sec_title}]: "
                    f"{sec_summary}\n"
                )
            if f["raw_text"]:
                print(f["raw_text"])
            if f["record_id"]:
                print(f"\n--- #{idx + 1} 扩展上下文 (前 5 行 / 后 20 行) ---")
                ctx = hybrid_adapter.fetch_context(f["record_id"], before_lines=5, after_lines=20)
                print(format_fetched_context(ctx))
            continue
        if line.startswith(":sim "):
            if not last_state:
                print("[提示] 请先执行一次查询。")
                continue
            parts = line.split()
            try:
                idx = int(parts[1]) - 1
                hits = last_state["resp_b"].get("hits", [])
                hit = hits[idx]
            except (ValueError, IndexError):
                print("[错误] 编号越界，用法: :sim 1 [text|summary|blend]")
                continue
            v_view = parts[2].lower() if len(parts) > 2 else "text"
            if v_view not in ("text", "summary", "blend"):
                print("[错误] vector_view 仅支持 text / summary / blend")
                continue
            f = extract_hit_fields(hit)
            seed_rid = f["record_id"] or f["doc_id"]
            sim_resp, sim_ms = hybrid_adapter.search(
                "",
                mode="similar",
                spaces=active_spaces,
                seed_record_id=seed_rid,
                vector_view=v_view,
                exclude_same_doc=True,
                canon_max_tier=canon_max_tier,
                limit=top_k,
            )
            print_result_block(
                f"[横向向量跳跃 | seed=#{idx + 1} {seed_rid} | view={v_view}]",
                sim_resp,
                sim_ms,
                show_summary=True,
            )
            continue
        if line.startswith(":brief "):
            b_query = line.split(maxsplit=1)[1].strip()
            if not b_query:
                print("[错误] 用法: :brief <问题>")
                continue
            brief_res, brief_ms = hybrid_adapter.brief(
                b_query,
                canon_max_tier=canon_max_tier,
                max_sections=top_k,
            )
            print_brief_result(brief_res, brief_ms)
            append_log(
                log_path,
                {
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "query": b_query,
                    "mode_b": "brief",
                    "canon_max_tier": canon_max_tier,
                    "limit": top_k,
                    "brief": {
                        "ms": round(brief_ms, 2),
                        "degraded": (brief_res.get("bonus_signals") or {}).get(
                            "degraded_modes", []
                        ),
                        "sections": [
                            s.get("section_id") for s in (brief_res.get("sections") or [])
                        ],
                    },
                },
            )
            continue
        if line.startswith(":export"):
            if not last_state:
                print("[提示] 请先执行一次查询。")
                continue
            parts = line.split(maxsplit=1)
            is_group_a = parts[0] == ":export-a"
            default_name = "last_lexical_prompt.md" if is_group_a else "last_vanilla_prompt.md"
            out_path = (
                Path(parts[1]).expanduser() if len(parts) > 1 else (export_dir / default_name)
            )
            out_path.parent.mkdir(parents=True, exist_ok=True)
            hits = last_state["resp_a" if is_group_a else "resp_b"].get("hits", [])
            label = "对照组 A（纯词法无AI基线）" if is_group_a else "实验组 B（简化三支柱 RAG）"
            prompt_text = build_vanilla_rag_prompt(
                last_state["query"],
                label,
                hits,
                hybrid_adapter,
            )
            out_path.write_text(prompt_text, encoding="utf-8")
            print(
                f"[已导出] {out_path}\n"
                f"         大小: {len(prompt_text)} 字符 / "
                f"估算 ~{estimate_tokens(prompt_text)} Token"
            )
            continue

        last_state = run_ab_query(
            line,
            lexical_adapter,
            hybrid_adapter,
            spaces=active_spaces,
            canon_max_tier=canon_max_tier,
            limit=top_k,
            log_path=log_path,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
