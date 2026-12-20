"""Cross-Encoder 跨空间精排器（支持 `/v1/rerank` 与 Qwen3 logprobs，或优雅降级为 RRF）。"""

from __future__ import annotations

import contextlib
import math
import os
import re
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Literal

import httpx

from gfl_engine.envelope import PayloadHit, estimate_tokens
from gfl_engine.inference_config import is_local_url
from gfl_engine.sqlite_uri import is_low_memory_mode

QWEN3_RERANK_INSTRUCT = (
    "Given a Girls' Frontline lore search query, judge whether the Passage is relevant "
    "and provides useful canonical or analytical evidence for the query."
)

_INTENT_INSTRUCTS: dict[str, str] = {
    "auto": QWEN3_RERANK_INSTRUCT,
    "factual_detail": (
        "Given a Girls' Frontline lore search query, retrieve relevant canonical or analytical "
        "passages that answer the query, focusing on exact codenames, treaties, facilities, "
        "timeline dates, or verbatim evidence."
    ),
    "macro_summary": (
        "Given a Girls' Frontline lore search query, retrieve relevant canonical or analytical "
        "passages that answer the query, focusing on overarching chronicles, era transitions, "
        "faction geopolitics, or core world-building mechanisms."
    ),
    "entity_relation": (
        "Given a Girls' Frontline lore search query, retrieve relevant canonical or analytical "
        "passages that answer the query, focusing on character/faction relationships, "
        "cross-title identities, or causal links among entities."
    ),
    "cross_lingual": (
        "Given a Girls' Frontline lore search query with bilingual terms or aliases, retrieve "
        "relevant canonical passages in either Chinese or English that define, depict, or "
        "provide evidence for those entities or concepts."
    ),
}


def _head_tail_window(text: str, max_chars: int) -> str:
    """纯语义召回（字面零命中）时保留头 65% + 尾 35%，防止切片尾部关键答疑被裁丢。"""
    if len(text) <= max_chars:
        return text
    if max_chars <= 8:
        return text[:max_chars]
    head_len = max(1, int((max_chars - 1) * 0.65))
    tail_len = max(1, max_chars - 1 - head_len)
    return text[:head_len].rstrip() + "…" + text[-tail_len:].lstrip()


def _extract_focused_window(text: str, keywords: list[str] | None, max_chars: int) -> str:
    """扫描查询词出现位置择优居中窗口；纯语义零字面命中时采用头尾保留策略。"""
    if len(text) <= max_chars:
        return text
    if not keywords:
        return _head_tail_window(text, max_chars)
    low = text.lower()
    uniq_kws: list[str] = []
    seen_kw: set[str] = set()
    for kw in keywords:
        k = kw.strip().lower()
        if len(k) >= 2 and k not in seen_kw:
            seen_kw.add(k)
            uniq_kws.append(k)
    if not uniq_kws:
        return _head_tail_window(text, max_chars)

    cand_starts: list[int] = [0]
    for k in uniq_kws:
        pos = low.find(k)
        while pos >= 0:
            s = max(0, min(len(text) - max_chars, pos - max_chars // 3))
            if s not in cand_starts:
                cand_starts.append(s)
            if len(cand_starts) >= 16:
                break
            pos = low.find(k, pos + max(2, len(k)))
        if len(cand_starts) >= 16:
            break

    best_start = 0
    best_cov = 0
    best_pos_tie = 10**9
    for start in cand_starts:
        win_low = low[start : start + max_chars]
        cov = sum(1 for k in uniq_kws if k in win_low)
        if cov > best_cov or (cov == best_cov and cov > 0 and start < best_pos_tie):
            best_cov = cov
            best_start = start
            best_pos_tie = start

    if best_cov == 0:
        return _head_tail_window(text, max_chars)

    end = best_start + max_chars
    prefix = "…" if best_start > 0 else ""
    return prefix + text[best_start:end]


def _format_qwen3_rerank_prompt(query: str, document: str, instruct: str) -> str:
    return (
        "<|im_start|>system\n"
        "Judge whether the Document meets the requirements based on the Query and the "
        'Instruct provided. Note that the answer can only be "yes" or "no".'
        "<|im_end|>\n"
        "<|im_start|>user\n"
        f"<Instruct>: {instruct}\n"
        f"<Query>: {query}\n"
        f"<Document>: {document}<|im_end|>\n"
        "<|im_start|>assistant\n"
        "<think>\n\n</think>\n\n"
    )


def _extract_yes_no_score(resp_json: dict[str, Any]) -> float | None:
    """兼容 llama.cpp `/completion` 与 OpenAI `/v1/completions` 的 yes/no 概率提取。"""
    yes_prob = 0.0
    no_prob = 0.0

    # 1) llama.cpp 原生 /completion 格式（兼容旧版 top_probs/probs 与新版 top_logprobs）
    comp_probs = resp_json.get("completion_probabilities")
    if isinstance(comp_probs, list) and comp_probs:
        first = comp_probs[0]
        top_list = (
            first.get("top_probs")
            or first.get("probs")
            or first.get("top_logprobs")
            or []
        )
        for entry in top_list:
            tok = str(entry.get("tok_str") or entry.get("token") or "").strip().lower()
            if "prob" in entry:
                p = float(entry["prob"])
            elif "logprob" in entry:
                p = math.exp(float(entry["logprob"]))
            else:
                continue
            if tok == "yes":
                yes_prob += p
            elif tok == "no":
                no_prob += p

    # 2) OpenAI /v1/completions 格式
    choices = resp_json.get("choices")
    if (yes_prob + no_prob) == 0.0 and isinstance(choices, list) and choices:
        lp_obj = choices[0].get("logprobs") or {}
        top_lp = lp_obj.get("top_logprobs")
        if isinstance(top_lp, list) and top_lp and isinstance(top_lp[0], dict):
            for raw_tok, lp_val in top_lp[0].items():
                tok = str(raw_tok).strip().lower()
                p = math.exp(float(lp_val))
                if tok == "yes":
                    yes_prob += p
                elif tok == "no":
                    no_prob += p
        elif isinstance(lp_obj.get("content"), list) and lp_obj["content"]:
            for entry in lp_obj["content"][0].get("top_logprobs") or []:
                tok = str(entry.get("token") or "").strip().lower()
                p = math.exp(float(entry["logprob"]))
                if tok == "yes":
                    yes_prob += p
                elif tok == "no":
                    no_prob += p

    denom = yes_prob + no_prob
    if denom > 0.0:
        return round(yes_prob / denom, 6)
    return None


class CrossSpaceReranker:
    """跨空间终审精排器（严格禁止在在线包中加载本地神经网络权重）。"""

    def __init__(
        self,
        *,
        rerank_url: str | None = None,
        api_key: str | None = None,
        model_id: str = "Qwen/Qwen3-Reranker-4B",
        protocol: Literal["auto", "rerank", "qwen3_logprob"] | None = None,
        timeout: float = 25.0,
        connect_timeout: float = 4.0,
        concurrency: int | None = None,
    ) -> None:
        self.rerank_url = (
            rerank_url
            if rerank_url is not None
            else (os.environ.get("GFL_RERANK_API_BASE") or "")
        ).rstrip("/")
        self.api_key = (
            api_key if api_key is not None else (os.environ.get("GFL_RERANK_API_KEY") or "")
        )
        self.model_id = model_id
        raw_proto = protocol or os.environ.get("GFL_RERANK_PROTOCOL") or "auto"
        self.protocol = raw_proto if raw_proto in {"auto", "rerank", "qwen3_logprob"} else "auto"
        self.timeout = float(timeout)
        self.connect_timeout = float(connect_timeout)
        self._configured_concurrency = (
            int(concurrency) if concurrency is not None and int(concurrency) > 0 else None
        )
        self._detected_slot_count: int | None = None
        self._rerank_endpoint_unsupported = False
        self._native_completion_unsupported = False
        self._client: httpx.Client | None = None
        self._tls = threading.local()
        self._tracked_clients: list[httpx.Client] = []
        self._state_lock = threading.Lock()
        self._slot_probed = False
        raw_max_tok = os.environ.get("GFL_RERANK_MAX_PROMPT_TOKENS", "").strip()
        self._prompt_token_budget: int = int(raw_max_tok) if raw_max_tok.isdigit() else 420
        init_sem = max(4, (self._configured_concurrency or 2) * 2)
        self._inflight_sem = threading.BoundedSemaphore(init_sem)
        weakref.finalize(self, self._close_all_clients, self._tracked_clients)

    @staticmethod
    def _close_all_clients(clients: list[httpx.Client]) -> None:
        for cli in clients:
            with contextlib.suppress(Exception):
                if not getattr(cli, "is_closed", False):
                    cli.close()
        clients.clear()

    def close(self) -> None:
        with self._state_lock:
            self._close_all_clients(self._tracked_clients)

    def _get_client(self) -> httpx.Client:
        if self._client is not None and not getattr(self._client, "is_closed", False):
            return self._client
        cli = getattr(self._tls, "client", None)
        if cli is None or getattr(cli, "is_closed", False):
            cli = httpx.Client(
                timeout=httpx.Timeout(self.timeout, connect=self.connect_timeout),
                limits=httpx.Limits(max_connections=12, max_keepalive_connections=6),
                trust_env=not is_local_url(self.rerank_url),
            )
            self._tls.client = cli
            with self._state_lock:
                self._tracked_clients.append(cli)
        return cli

    def _detect_prompt_budget(self, client: Any, base: str, headers: dict[str, str]) -> int:
        has_env = os.environ.get("GFL_RERANK_MAX_PROMPT_TOKENS", "").strip().isdigit()
        if self._slot_probed or has_env:
            return self._prompt_token_budget
        with self._state_lock:
            if self._slot_probed:
                return self._prompt_token_budget
            self._slot_probed = True
            if hasattr(client, "get") and is_local_url(base):
                with contextlib.suppress(Exception):
                    r = client.get(f"{base}/slots", headers=headers)
                    if r.is_success:
                        slots = r.json()
                        if isinstance(slots, list):
                            if len(slots) > 0:
                                self._detected_slot_count = len(slots)
                            ctxs = [
                                int(s["n_ctx"])
                                for s in slots
                                if isinstance(s, dict) and int(s.get("n_ctx") or 0) > 0
                            ]
                            if ctxs:
                                slot_ctx = min(ctxs)
                                # 保守预留 30% 并封顶 420 tokens，防止大槽膨胀 prefill
                                self._prompt_token_budget = min(420, max(240, int(slot_ctx * 0.70)))
            return self._prompt_token_budget

    @staticmethod
    def _is_context_overflow_resp(resp: Any) -> int | None:
        if int(getattr(resp, "status_code", 0)) not in {400, 413, 422}:
            return None
        body = str(getattr(resp, "text", "") or "").lower()
        markers = ("exceed_context_size", "context size", "n_ctx", "too many tokens")
        if any(k in body for k in markers):
            m = re.search(r"(?:context size\s*\(|\"n_ctx\"\s*:\s*)(\d+)", body)
            return int(m.group(1)) if m else 512
        return None

    @staticmethod
    def _authority_bonus(canon_tier: int) -> float:
        if canon_tier <= 10:
            return 1.15
        if canon_tier <= 25:
            return 1.05
        if canon_tier <= 30:
            return 0.95
        return 0.75

    def _base_root_url(self) -> str:
        url = self.rerank_url
        for suffix in ("/v1/rerank", "/rerank", "/v1/completions", "/completion", "/v1"):
            if url.endswith(suffix):
                return url[: -len(suffix)]
        return url

    @staticmethod
    def _hit_matches_entity_group(h: PayloadHit, group: set[str]) -> bool:
        if not group:
            return False
        for eid in h.entity_ids or []:
            if str(eid).strip().lower() in group:
                return True
        gpaths = h.facets.get("lore.graph_paths") or []
        gtri = h.facets.get("lore.graph_triples") or []
        haystack = " ".join(
            [
                h.title_cn or "",
                h.section_title_cn or "",
                h.section_summary_cn or "",
                str(h.facets.get("core.summary_cn") or ""),
                h.text or "",
                " ".join(str(p) for p in gpaths),
                " ".join(str(t) for t in gtri),
            ]
        ).lower()
        return any(tok in haystack for tok in group if ":" not in tok and len(tok) >= 2)

    @classmethod
    def _apply_entity_grounding(
        cls,
        scored: list[tuple[float, PayloadHit]],
        query_entity_groups: list[set[str]] | None,
    ) -> list[tuple[float, PayloadHit]]:
        """当查询显式点名已解析实体时，对完全未命中任何目标实体的模板误匹配候选施加保守衰减。"""
        if not scored or not query_entity_groups:
            return scored
        match_counts = [
            sum(1 for grp in query_entity_groups if cls._hit_matches_entity_group(h, grp))
            for _, h in scored
        ]
        if not any(cnt > 0 for cnt in match_counts):
            return scored
        adjusted: list[tuple[float, PayloadHit]] = []
        for (sc, h), cnt in zip(scored, match_counts, strict=True):
            adjusted.append((sc if cnt > 0 else sc * 0.30, h))
        return adjusted

    def _rerank_via_endpoint(
        self,
        client: httpx.Client,
        headers: dict[str, str],
        query: str,
        candidates: list[PayloadHit],
        limit: int,
        *,
        query_entity_groups: list[set[str]] | None = None,
    ) -> list[PayloadHit] | None:
        base = self._base_root_url()
        url = self.rerank_url if self.rerank_url.endswith("/rerank") else f"{base}/v1/rerank"
        valid_pairs: list[tuple[PayloadHit, str]] = []
        for h in candidates:
            body_txt = (h.text or "").strip()
            if not body_txt:
                continue
            doc_str = f"{h.title_cn} {h.section_title_cn}\n{body_txt}"[:1600]
            valid_pairs.append((h, doc_str))
        if not valid_pairs:
            return None

        payload: dict[str, Any] = {
            "model": self.model_id,
            "query": query.strip()[:512],
            "documents": [d for _, d in valid_pairs],
            "top_n": min(limit, len(valid_pairs)),
        }
        with self._inflight_sem:
            resp = client.post(url, json=payload, headers=headers)
            if resp.status_code in {500, 502, 503, 504}:
                time.sleep(0.15)
                resp = client.post(url, json=payload, headers=headers)
        if resp.status_code in {400, 404, 405, 501} and (
            resp.status_code != 400 or self._is_context_overflow_resp(resp) is None
        ):
            return None
        resp.raise_for_status()
        data = resp.json()
        scored_ep: list[tuple[float, PayloadHit]] = []
        for item in data.get("results") or []:
            idx = int(item["index"])
            if 0 <= idx < len(valid_pairs):
                scored_ep.append((float(item["relevance_score"]), valid_pairs[idx][0]))
        if not scored_ep:
            return None
        scored_ep = self._apply_entity_grounding(scored_ep, query_entity_groups)
        scored_ep.sort(key=lambda x: (-x[0], x[1].canon_tier))
        return [h.model_copy(update={"score": round(sc, 4)}) for sc, h in scored_ep[:limit]]

    def _build_doc_str(
        self,
        h: PayloadHit,
        *,
        query_intent: str,
        query_keywords: list[str] | None,
        max_doc_chars: int,
    ) -> str:
        header = f"[{h.space_id} | Tier {h.canon_tier}] {h.title_cn} {h.section_title_cn}"
        extra_parts: list[str] = []
        sec_sum = (h.section_summary_cn or str(h.facets.get("core.summary_cn") or "")).strip()
        if sec_sum:
            extra_parts.append(f"摘要:{sec_sum[:140]}")
        if query_intent in {"auto", "entity_relation"}:
            gpaths = h.facets.get("lore.graph_paths") or []
            if gpaths:
                extra_parts.append("图谱:" + "; ".join(str(p) for p in gpaths[:2])[:90])
            else:
                gtri = h.facets.get("lore.graph_triples") or []
                if gtri:
                    extra_parts.append("关系:" + "; ".join(str(t) for t in gtri[:2])[:90])

        extra_prefix = ("[" + " | ".join(extra_parts) + "]\n") if extra_parts else ""
        remain = max(120, max_doc_chars - len(extra_prefix))
        body = _extract_focused_window(h.text, query_keywords, remain)
        return f"{header}\n{extra_prefix}{body}"

    def _rerank_via_qwen3_logprob(
        self,
        client: httpx.Client,
        headers: dict[str, str],
        query: str,
        candidates: list[PayloadHit],
        limit: int,
        *,
        query_intent: str = "auto",
        query_keywords: list[str] | None = None,
        max_doc_chars: int = 420,
        rrf_scores: dict[str, float] | None = None,
        query_entity_groups: list[set[str]] | None = None,
    ) -> list[PayloadHit] | None:
        base = self._base_root_url()
        native_url = f"{base}/completion"
        oai_url = f"{base}/v1/completions"
        instruct = _INTENT_INSTRUCTS.get(query_intent, QWEN3_RERANK_INSTRUCT)
        prompt_budget = self._detect_prompt_budget(client, base, headers)

        def _bounded_prompt(doc_str: str, tok_limit: int) -> str:
            p_raw = _format_qwen3_rerank_prompt(query, doc_str, instruct)
            if estimate_tokens(p_raw) <= tok_limit:
                return p_raw
            lo, hi = 40, len(doc_str)
            best = min(lo, len(doc_str))
            while lo <= hi:
                mid = (lo + hi) // 2
                cand_p = _format_qwen3_rerank_prompt(query, doc_str[:mid], instruct)
                if estimate_tokens(cand_p) <= tok_limit:
                    best = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            return _format_qwen3_rerank_prompt(query, doc_str[:best], instruct)

        def _post_with_retry(ep_url: str, body: dict[str, Any]) -> Any:
            with self._inflight_sem:
                resp = client.post(ep_url, json=body, headers=headers)
                if int(getattr(resp, "status_code", 0)) in {500, 502, 503, 504}:
                    time.sleep(0.15)
                    resp = client.post(ep_url, json=body, headers=headers)
                return resp

        def _score_one(h: PayloadHit) -> tuple[float, PayloadHit] | None:
            if not (h.text or "").strip() and not (h.section_summary_cn or "").strip():
                return (0.0, h)
            doc_str = self._build_doc_str(
                h,
                query_intent=query_intent,
                query_keywords=query_keywords,
                max_doc_chars=max_doc_chars,
            )
            cur_budget = self._prompt_token_budget or prompt_budget
            prompt = _bounded_prompt(doc_str, cur_budget)
            score_val: float | None = None

            if not self._native_completion_unsupported:
                nat_resp = _post_with_retry(
                    native_url,
                    {
                        "prompt": prompt,
                        "n_predict": 1,
                        "temperature": 0.0,
                        "n_probs": 10,
                        "cache_prompt": True,
                    },
                )
                overflow_ctx = self._is_context_overflow_resp(nat_resp)
                if overflow_ctx is not None:
                    tight_budget = min(int(cur_budget * 0.60), max(200, int(overflow_ctx * 0.65)))
                    self._prompt_token_budget = tight_budget
                    prompt = _bounded_prompt(doc_str, tight_budget)
                    nat_resp = _post_with_retry(
                        native_url,
                        {
                            "prompt": prompt,
                            "n_predict": 1,
                            "temperature": 0.0,
                            "n_probs": 10,
                            "cache_prompt": True,
                        },
                    )
                if nat_resp.is_success:
                    score_val = _extract_yes_no_score(nat_resp.json())
                    if score_val is None:
                        with self._state_lock:
                            self._native_completion_unsupported = True
                elif nat_resp.status_code in {404, 405, 501} or (
                    nat_resp.status_code == 400 and self._is_context_overflow_resp(nat_resp) is None
                ):
                    with self._state_lock:
                        self._native_completion_unsupported = True

            if score_val is None:
                oai_resp = _post_with_retry(
                    oai_url,
                    {
                        "model": self.model_id,
                        "prompt": prompt,
                        "max_tokens": 1,
                        "temperature": 0.0,
                        "logprobs": 10,
                    },
                )
                overflow_ctx2 = self._is_context_overflow_resp(oai_resp)
                if overflow_ctx2 is not None:
                    tight_budget = min(int(cur_budget * 0.55), max(180, int(overflow_ctx2 * 0.62)))
                    self._prompt_token_budget = tight_budget
                    prompt = _bounded_prompt(doc_str, tight_budget)
                    oai_resp = _post_with_retry(
                        oai_url,
                        {
                            "model": self.model_id,
                            "prompt": prompt,
                            "max_tokens": 1,
                            "temperature": 0.0,
                            "logprobs": 10,
                        },
                    )
                oai_resp.raise_for_status()
                score_val = _extract_yes_no_score(oai_resp.json())

            if score_val is None:
                return None
            return (score_val, h)

        raw_conc = os.environ.get("GFL_RERANK_CONCURRENCY", "").strip()
        if raw_conc.isdigit() and int(raw_conc) > 0:
            workers = max(1, int(raw_conc))
        elif self._configured_concurrency is not None:
            workers = self._configured_concurrency
        elif self._detected_slot_count is not None and is_local_url(base):
            workers = max(1, min(self._detected_slot_count, 4))
        else:
            workers = 1 if is_low_memory_mode() else 2
        scored: list[tuple[float, PayloadHit]] = []
        if workers > 1 and len(candidates) > 2:
            # 先单发第 1 条填充 cache_prompt 公共前缀，再双槽并发其余候选
            first_res = _score_one(candidates[0])
            if first_res is None:
                return None
            scored.append(first_res)
            with ThreadPoolExecutor(max_workers=min(workers, len(candidates) - 1)) as pool:
                for res in pool.map(_score_one, candidates[1:]):
                    if res is None:
                        return None
                    scored.append(res)
        else:
            for h in candidates:
                res = _score_one(h)
                if res is None:
                    return None
                scored.append(res)

        max_rrf = 0.0
        if rrf_scores:
            max_rrf = max(
                (rrf_scores.get(f"{h.space_id}::{h.chunk_id}", 0.0) for h in candidates),
                default=0.0,
            )

        blended: list[tuple[float, PayloadHit]] = []
        for ce_prob, h in scored:
            if max_rrf > 0.0 and rrf_scores is not None:
                rrf_norm = rrf_scores.get(f"{h.space_id}::{h.chunk_id}", 0.0) / max_rrf
                final_sc = 0.85 * ce_prob + 0.15 * rrf_norm
            else:
                final_sc = ce_prob
            blended.append((final_sc, h))

        blended = self._apply_entity_grounding(blended, query_entity_groups)
        blended.sort(key=lambda x: (-x[0], x[1].canon_tier))
        return [h.model_copy(update={"score": round(sc, 4)}) for sc, h in blended[:limit]]

    def rerank(
        self,
        query: str,
        pillar_lists: list[list[PayloadHit]],
        *,
        pillar_weights: list[float] | None = None,
        pillar_names: list[str] | None = None,
        query_intent: str = "auto",
        query_keywords: list[str] | None = None,
        query_entity_groups: list[set[str]] | None = None,
        limit: int = 8,
        pool_limit: int | None = None,
        max_per_doc: int | None = 3,
    ) -> tuple[list[PayloadHit], list[str]]:
        """融合多支柱/多空间候选：RRF 消融均衡入池，P3单路槽位隔离，优先外部精排服务。"""
        degraded: list[str] = []
        rrf_scores: dict[str, float] = {}
        hit_by_key: dict[str, PayloadHit] = {}
        hit_pillars: dict[str, set[str]] = {}
        pillar_ranked: list[tuple[str, list[str]]] = []
        rrf_k = 40.0

        for idx_p, hits in enumerate(pillar_lists):
            p_weight = (
                float(pillar_weights[idx_p])
                if pillar_weights is not None and idx_p < len(pillar_weights)
                else 1.0
            )
            p_name = (
                pillar_names[idx_p]
                if pillar_names is not None and idx_p < len(pillar_names)
                else f"p{idx_p + 1}"
            )
            p_keys: list[str] = []
            for rank, hit in enumerate(hits, 1):
                key = f"{hit.space_id}::{hit.chunk_id}"
                hit_by_key.setdefault(key, hit)
                hit_pillars.setdefault(key, set()).add(p_name)
                rrf_scores[key] = rrf_scores.get(key, 0.0) + (
                    p_weight * self._authority_bonus(hit.canon_tier) / (rrf_k + rank)
                )
                if key not in p_keys:
                    p_keys.append(key)
            if p_keys:
                pillar_ranked.append((p_name, p_keys))

        if not hit_by_key:
            return [], degraded

        low_mem = is_low_memory_mode()
        if pool_limit is not None:
            pool_size = max(1, int(pool_limit))
        else:
            pool_size = min(max(limit, 6), 8) if low_mem else min(max(limit * 3, 16), 20)
        max_doc_chars = 260 if low_mem else 420
        p3_only_cap = min(4, max(1, pool_size // 4))
        has_p1_or_p2 = any(pn in {"p1", "p2"} for pn, _ in pillar_ranked)

        ranked_keys = [k for k, _ in sorted(rrf_scores.items(), key=lambda x: -x[1])]
        selected_keys: list[str] = []
        seen_sel: set[str] = set()
        doc_counts: dict[str, int] = {}
        p3_only_count = 0

        def _is_p3_only(k: str) -> bool:
            return has_p1_or_p2 and hit_pillars.get(k) == {"p3"}

        def _try_add(k: str, *, enforce_doc_cap: bool = True, enforce_p3_cap: bool = True) -> bool:
            nonlocal p3_only_count
            if k in seen_sel or len(selected_keys) >= pool_size:
                return False
            is_p3_only = _is_p3_only(k)
            if enforce_p3_cap and is_p3_only and p3_only_count >= p3_only_cap:
                return False
            did = hit_by_key[k].doc_id
            if (
                enforce_doc_cap
                and max_per_doc is not None
                and doc_counts.get(did, 0) >= max_per_doc
            ):
                return False
            selected_keys.append(k)
            seen_sel.add(k)
            doc_counts[did] = doc_counts.get(did, 0) + 1
            if is_p3_only:
                p3_only_count += 1
            return True

        # 1) 路线 A 空间公平保障
        by_space: dict[str, list[str]] = {}
        for k in ranked_keys:
            by_space.setdefault(hit_by_key[k].space_id, []).append(k)
        if len(by_space) > 1:
            per_space_quota = max(2, min(4, pool_size // len(by_space)))
            for sp_keys in by_space.values():
                added = 0
                for k in sp_keys:
                    if added >= per_space_quota:
                        break
                    if _try_add(k):
                        added += 1

        # 2) 三支柱保底配额：每个非空召回支柱至少保底前 2 条进精排池（受 P3 单路槽位上限约束）
        for _p_name, p_keys in pillar_ranked:
            p_sorted = sorted(p_keys, key=lambda k: -rrf_scores[k])
            added = 0
            for k in p_sorted:
                if added >= 2:
                    break
                if _try_add(k):
                    added += 1

        for k in ranked_keys:
            if len(selected_keys) >= pool_size:
                break
            _try_add(k, enforce_doc_cap=True, enforce_p3_cap=True)
        for k in ranked_keys:
            if len(selected_keys) >= pool_size:
                break
            _try_add(k, enforce_doc_cap=False, enforce_p3_cap=True)
        # 仅当非 P3 候选严重不足时，放开 P3 槽位上限兜底补足至 limit
        if len(selected_keys) < min(limit, len(ranked_keys)):
            for k in ranked_keys:
                if len(selected_keys) >= min(limit, pool_size):
                    break
                _try_add(k, enforce_doc_cap=False, enforce_p3_cap=False)

        candidates = [hit_by_key[k] for k in selected_keys]

        if self.rerank_url:
            headers: dict[str, str] = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            try:
                client = self._get_client()
                reordered: list[PayloadHit] | None = None
                if self.protocol in {"auto", "rerank"} and not self._rerank_endpoint_unsupported:
                    reordered = self._rerank_via_endpoint(
                        client,
                        headers,
                        query,
                        candidates,
                        limit,
                        query_entity_groups=query_entity_groups,
                    )
                    if reordered is None and self.protocol == "auto":
                        with self._state_lock:
                            self._rerank_endpoint_unsupported = True
                if reordered is None and self.protocol in {"auto", "qwen3_logprob"}:
                    reordered = self._rerank_via_qwen3_logprob(
                        client,
                        headers,
                        query,
                        candidates,
                        limit,
                        query_intent=query_intent,
                        query_keywords=query_keywords,
                        max_doc_chars=max_doc_chars,
                        rrf_scores=rrf_scores,
                        query_entity_groups=query_entity_groups,
                    )
                if reordered:
                    # 低内存模式窄精排池后，使用 RRF 剩余高质量候选顺延补足至 limit，保障 Recall@10
                    seen_out = {f"{h.space_id}::{h.chunk_id}" for h in reordered}
                    tail_fill = [
                        hit_by_key[k].model_copy(update={"score": round(rrf_scores[k], 6)})
                        for k in ranked_keys
                        if k not in seen_out
                    ]
                    return (reordered + tail_fill)[:limit], degraded
                degraded.append("reranker_empty_fallback_rrf")
            except httpx.HTTPStatusError as exc:
                degraded.append(f"reranker_fallback_rrf:HTTP_{exc.response.status_code}")
            except Exception as exc:
                degraded.append(f"reranker_fallback_rrf:{type(exc).__name__}")
        else:
            degraded.append("reranker_fallback_rrf")

        out = [
            hit_by_key[k].model_copy(update={"score": round(rrf_scores[k], 6)})
            for k in selected_keys[:limit]
        ]
        return out, degraded
