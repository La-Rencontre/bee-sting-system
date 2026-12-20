"""阶段 2B-2：统一 JsonLlmRunner 抽象（Vertex AI / OpenAI-Compatible / Offline Batch JSONL）。

所有后端均强制支持：
- 结构化 JSON 输出解析、可选 validator 校验与指数退避重试；
- 显式 `--max-budget-usd` 预算守护（严禁硬编码 $95/$135 阈值）；
- 统一 `--dry-run` 成本/Token 预估（零网络调用、零写库）。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import httpx

from gfl_compiler.m3.telemetry import BudgetGuard, BudgetHardStopError, resolve_model_pricing

LlmBackendName = Literal["vertex", "openai", "offline_batch"]


class OfflineBatchDeferredError(RuntimeError):
    """OfflineBatchJsonRunner 导出模式下记录请求后抛出，提示调用方不写入空缓存。"""


class OutputTruncatedError(RuntimeError):
    """模型输出因 finish_reason=length 截断或 content 为空时抛出，供上层触发拆批重试。"""


def _is_thinking_openai_model(model_id: str) -> bool:
    low = model_id.lower()
    return any(tok in low for tok in ("deepseek", "reasoner", "thinking"))


def strip_json_fences(raw_text: str) -> str:
    """从模型响应中提取最外层 JSON 对象（自动剥离 Markdown 代码围栏）。"""
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        return cleaned[start : end + 1]
    return cleaned


def estimate_text_tokens(text: str) -> int:
    """保守估算中英混排文本 Token 数（约每 2 字符 1 token）。"""
    return max(1, (len(text) + 1) // 2)


class JsonLlmRunner(ABC):
    """M3 Stage 1 / Stage 2 / 三轴草案共用的结构化 JSON 调用统一接口。"""

    backend_name: str = "abstract"
    primary_model: str = ""
    fast_model: str = ""
    batch_available: bool = False
    max_concurrency: int = 6
    dry_run: bool = False
    budget: BudgetGuard | None = None

    @abstractmethod
    def call_json(
        self,
        *,
        stage: str,
        batch_id: str,
        system_prompt: str,
        user_prompt: str,
        high_value: bool = True,
        max_output_tokens: int = 4096,
        validator: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[dict[str, Any], str, dict[str, Any]]:
        """发起一次结构化 JSON 请求，返回 (parsed_dict, used_model_id, usage_dict)。"""

    def estimate_workload(
        self,
        *,
        prompt_chars_list: list[int],
        chunk_counts: list[int],
        avg_output_tokens_per_chunk: int = 180,
        repo_root: Path | None = None,
    ) -> dict[str, Any]:
        """纯本地干跑预估：计算待处理批数、切片数、输入/输出 Token 与估算费用（美元）。"""
        total_batches = len(prompt_chars_list)
        total_chunks = sum(chunk_counts)
        est_in_tok = sum(max(1, (c + 1) // 2) for c in prompt_chars_list)
        est_out_tok = max(0, total_chunks * avg_output_tokens_per_chunk)
        root = repo_root or (self.budget.repo_root if self.budget else Path.cwd())
        in_p, out_p = resolve_model_pricing(
            self.primary_model or "default",
            root,
            is_batch=(self.backend_name == "offline_batch"),
        )
        est_cost = round((est_in_tok * in_p + est_out_tok * out_p) / 1_000_000.0, 4)
        max_budget = self.budget.hard_usd if self.budget else None
        within_budget = True if max_budget is None else (
            (self.budget.total_cost_usd + est_cost) <= max_budget
        )
        return {
            "dry_run": True,
            "backend": self.backend_name,
            "model": self.primary_model,
            "pending_batches": total_batches,
            "pending_chunks": total_chunks,
            "est_input_tokens": est_in_tok,
            "est_output_tokens": est_out_tok,
            "est_cost_usd": est_cost,
            "current_spent_usd": round(self.budget.total_cost_usd, 4) if self.budget else 0.0,
            "max_budget_usd": max_budget,
            "within_budget": within_budget,
        }


class OpenAICompatJsonRunner(JsonLlmRunner):
    """兼容 OpenAI Chat Completions 协议的 JSON 调用器（vLLM / DeepSeek / Gemini Compat）。"""

    backend_name = "openai"

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str = "",
        fast_model: str | None = None,
        timeout_sec: float = 120.0,
        max_concurrency: int = 4,
        max_retries: int = 4,
        backoff_base_sec: float = 1.0,
        min_max_tokens: int | None = None,
        budget: BudgetGuard | None = None,
        dry_run: bool = False,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.primary_model = model
        self.fast_model = fast_model or model
        self.api_key = api_key
        self.timeout_sec = float(timeout_sec)
        self.max_concurrency = max(1, int(max_concurrency))
        self.max_retries = max(1, int(max_retries))
        self.backoff_base_sec = float(backoff_base_sec)
        if min_max_tokens is not None:
            self.min_max_tokens = max(0, int(min_max_tokens))
        else:
            # 思考模式下 max_tokens 同时计入思维链与输出正文，默认至少 32768
            self.min_max_tokens = 32768 if _is_thinking_openai_model(model) else 0
        self.budget = budget
        self.dry_run = dry_run
        self.batch_available = False
        self._owns_client = http_client is None
        is_local = "127.0.0.1" in self.base_url or "localhost" in self.base_url
        self._client = http_client or httpx.Client(
            timeout=httpx.Timeout(connect=15.0, read=self.timeout_sec, write=30.0, pool=30.0),
            limits=httpx.Limits(
                max_connections=max(32, self.max_concurrency * 2),
                max_keepalive_connections=max(20, self.max_concurrency),
            ),
            trust_env=not is_local,
        )
        self._sem = threading.Semaphore(self.max_concurrency)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _endpoint_url(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def _headers(self) -> dict[str, str]:
        hdrs = {"Content-Type": "application/json"}
        if self.api_key:
            hdrs["Authorization"] = f"Bearer {self.api_key}"
        return hdrs

    def call_json(
        self,
        *,
        stage: str,
        batch_id: str,
        system_prompt: str,
        user_prompt: str,
        high_value: bool = True,
        max_output_tokens: int = 4096,
        validator: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[dict[str, Any], str, dict[str, Any]]:
        if self.dry_run:
            raise RuntimeError("dry_run 模式下禁止发起网络调用，请调用 estimate_workload()")
        if self.budget is not None and not self.budget.can_spend_more():
            raise BudgetHardStopError(
                f"LLM 预算已触及硬熔断上限 ${self.budget.hard_usd:.2f}"
            )

        use_fast = (
            self.budget is not None and self.budget.soft_downgraded and not high_value
        )
        model_id = self.fast_model if use_fast else self.primary_model
        url = self._endpoint_url()
        use_response_format = True
        last_err = ""
        last_truncated = False
        eff_max_tokens = max(int(max_output_tokens), self.min_max_tokens)

        for json_attempt in range(2):
            extra = (
                f"\n上次输出 JSON 解析或校验失败({last_err})，请仅返回严格合法的单一 JSON 对象。"
                if json_attempt
                else ""
            )
            body: dict[str, Any] = {
                "model": model_id,
                "temperature": 0.0,
                "max_tokens": eff_max_tokens,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt + extra},
                ],
            }
            if use_response_format:
                body["response_format"] = {"type": "json_object"}

            resp_data: dict[str, Any] | None = None
            for attempt in range(self.max_retries):
                if self.budget is not None and not self.budget.can_spend_more():
                    raise BudgetHardStopError(
                        f"LLM 预算已触及硬熔断上限 ${self.budget.hard_usd:.2f}"
                    )
                try:
                    with self._sem:
                        resp = self._client.post(url, headers=self._headers(), json=body)
                    if resp.status_code == 400 and use_response_format:
                        # 部分自建推理服务不支持 response_format，自动降级为纯提示词 JSON 约束
                        use_response_format = False
                        body.pop("response_format", None)
                        continue
                    if resp.status_code in {429, 500, 502, 503, 504}:
                        last_err = f"HTTP_{resp.status_code}"
                        if attempt + 1 < self.max_retries:
                            time.sleep(self.backoff_base_sec * (2**attempt))
                            continue
                        resp.raise_for_status()
                    resp.raise_for_status()
                    resp_data = resp.json()
                    break
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_err = str(exc)
                    if attempt + 1 < self.max_retries:
                        time.sleep(self.backoff_base_sec * (2**attempt))
                        continue
                    raise

            if resp_data is None:
                raise RuntimeError(f"OpenAI 兼容端点重试耗尽 ({batch_id}): {last_err}")

            usage_raw = resp_data.get("usage") or {}
            prompt_tok = int(
                usage_raw.get("prompt_tokens")
                or estimate_text_tokens(system_prompt + user_prompt)
            )
            p_details = usage_raw.get("prompt_tokens_details") or {}
            c_details = usage_raw.get("completion_tokens_details") or {}
            cached_tok = int(
                usage_raw.get("prompt_cache_hit_tokens")
                or p_details.get("cached_tokens")
                or 0
            )
            reasoning_tok = int(c_details.get("reasoning_tokens") or 0)
            comp_tok = int(usage_raw.get("completion_tokens") or 0)
            tot_tok = int(usage_raw.get("total_tokens") or (prompt_tok + comp_tok))
            usage_entry: dict[str, Any] = {
                "prompt_tokens": prompt_tok,
                "cached_prompt_tokens": cached_tok,
                "candidates_tokens": comp_tok,
                "thinking_tokens": reasoning_tok,
                "total_tokens": tot_tok,
                "cost_usd": 0.0,
            }
            if self.budget is not None:
                usage_entry = self.budget.record(
                    stage=stage,
                    model_id=model_id,
                    batch_id=batch_id,
                    prompt_tokens=prompt_tok,
                    candidates_tokens=comp_tok,
                    total_tokens=tot_tok,
                    reported_thoughts_tokens=reasoning_tok,
                    cached_prompt_tokens=cached_tok,
                )

            choices = resp_data.get("choices") or []
            raw_text = ""
            finish_reason = ""
            if choices and isinstance(choices[0], dict):
                finish_reason = str(choices[0].get("finish_reason") or "").strip().lower()
                msg = choices[0].get("message")
                if isinstance(msg, dict):
                    # 严格仅从 message.content 提取正文 JSON，严禁混入 reasoning_content
                    raw_text = str(msg.get("content") or "")
                elif "text" in choices[0]:
                    raw_text = str(choices[0].get("text") or "")

            if finish_reason == "length" or not raw_text.strip():
                last_truncated = True
                last_err = (
                    f"truncated_or_empty(finish_reason={finish_reason!r}, "
                    f"content_len={len(raw_text)}, max_tokens={eff_max_tokens})"
                )
                continue

            try:
                parsed = json.loads(strip_json_fences(raw_text))
                if not isinstance(parsed, dict):
                    raise ValueError("JSON 根节点非对象")
                if validator is not None:
                    validator(parsed)
                return parsed, model_id, usage_entry
            except Exception as exc:
                last_truncated = False
                last_err = str(exc)

        if last_truncated:
            raise OutputTruncatedError(f"{batch_id} 输出被截断或正文为空: {last_err}")
        raise RuntimeError(f"{batch_id} OpenAI 兼容 JSON 校验两次均失败: {last_err}")


class OfflineBatchJsonRunner(JsonLlmRunner):
    """离线批处理 JSONL 导出/回灌 Runner（供 Colab vLLM 或对话 Agent 离线批跑）。"""

    backend_name = "offline_batch"

    def __init__(
        self,
        *,
        mode: Literal["export", "import"] = "export",
        requests_jsonl_path: Path | None = None,
        responses_jsonl_path: Path | None = None,
        model: str = "offline-batch",
        budget: BudgetGuard | None = None,
        dry_run: bool = False,
    ) -> None:
        self.mode = mode
        self.requests_jsonl_path = Path(requests_jsonl_path) if requests_jsonl_path else None
        self.responses_jsonl_path = Path(responses_jsonl_path) if responses_jsonl_path else None
        self.primary_model = model
        self.fast_model = model
        self.batch_available = True
        self.max_concurrency = 1
        self.budget = budget
        self.dry_run = dry_run
        self._lock = threading.Lock()
        self.exported_count = 0
        self._responses: dict[str, dict[str, Any]] = {}

        if self.mode == "export" and self.requests_jsonl_path is not None and not self.dry_run:
            self.requests_jsonl_path.parent.mkdir(parents=True, exist_ok=True)
            # 清空旧请求包以防重复叠加
            self.requests_jsonl_path.write_text("", encoding="utf-8")
        elif self.mode == "import":
            if self.responses_jsonl_path is None or not self.responses_jsonl_path.exists():
                raise FileNotFoundError(
                    f"OfflineBatchJsonRunner import 模式缺少响应文件: {self.responses_jsonl_path}"
                )
            self._responses = self.load_responses(self.responses_jsonl_path)

    @staticmethod
    def load_responses(responses_jsonl_path: Path) -> dict[str, dict[str, Any]]:
        """加载 JSONL 响应包，支持 custom_id / batch_id 以及 OpenAI Batch 嵌套格式。"""
        out: dict[str, dict[str, Any]] = {}
        for raw in Path(responses_jsonl_path).read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            item = json.loads(raw)
            if not isinstance(item, dict):
                continue
            bid = str(item.get("batch_id") or item.get("custom_id") or "").strip()
            if not bid:
                continue
            out[bid] = item
        return out

    def call_json(
        self,
        *,
        stage: str,
        batch_id: str,
        system_prompt: str,
        user_prompt: str,
        high_value: bool = True,
        max_output_tokens: int = 4096,
        validator: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[dict[str, Any], str, dict[str, Any]]:
        if self.dry_run:
            raise RuntimeError("dry_run 模式下禁止写盘，请调用 estimate_workload()")

        if self.mode == "export":
            if self.requests_jsonl_path is None:
                raise ValueError("OfflineBatchJsonRunner export 模式必须提供 requests_jsonl_path")
            req_row = {
                "batch_id": batch_id,
                "custom_id": batch_id,
                "stage": stage,
                "model": self.primary_model,
                "high_value": bool(high_value),
                "max_output_tokens": int(max_output_tokens),
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
            with self._lock:
                with self.requests_jsonl_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(req_row, ensure_ascii=False) + "\n")
                self.exported_count += 1
            raise OfflineBatchDeferredError(f"已导出离线请求: {batch_id}")

        # mode == "import"
        row = self._responses.get(batch_id)
        if row is None:
            raise KeyError(f"离线响应包中未找到 batch_id={batch_id}")

        used_model = str(row.get("model") or row.get("model_id") or self.primary_model)
        payload_obj: Any = row.get("response_json")
        if payload_obj is None:
            raw_content = row.get("content")
            if raw_content is None and isinstance(row.get("response"), dict):
                body = row["response"].get("body") or row["response"]
                choices = body.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    raw_content = (choices[0].get("message") or {}).get("content")
            if isinstance(raw_content, dict):
                payload_obj = raw_content
            elif isinstance(raw_content, str):
                payload_obj = json.loads(strip_json_fences(raw_content))
            else:
                raise ValueError(f"离线响应 {batch_id} 缺少 response_json / content")

        if not isinstance(payload_obj, dict):
            raise ValueError(f"离线响应 {batch_id} JSON 根节点非对象")
        if validator is not None:
            validator(payload_obj)

        usage_raw = row.get("usage") or {}
        usage_entry = {
            "prompt_tokens": int(usage_raw.get("prompt_tokens") or 0),
            "candidates_tokens": int(usage_raw.get("completion_tokens") or 0),
            "total_tokens": int(usage_raw.get("total_tokens") or 0),
            "cost_usd": float(usage_raw.get("cost_usd") or 0.0),
        }
        return payload_obj, used_model, usage_entry


def create_llm_runner(
    *,
    backend: LlmBackendName = "vertex",
    repo_root: Path,
    budget: BudgetGuard | None = None,
    max_budget_usd: float | None = None,
    soft_budget_ratio: float = 0.85,
    primary_model: str | None = None,
    fast_model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    credentials_path: Path | None = None,
    location: str = "global",
    timeout_sec: float = 120.0,
    max_concurrency: int = 6,
    min_max_tokens: int | None = None,
    offline_mode: Literal["export", "import"] = "export",
    requests_jsonl_path: Path | None = None,
    responses_jsonl_path: Path | None = None,
    dry_run: bool = False,
) -> JsonLlmRunner:
    """统一工厂：按 backend 创建 Vertex / OpenAI-Compatible / OfflineBatch Runner。"""
    eff_budget = budget
    if eff_budget is None and max_budget_usd is not None:
        hard = max(0.01, float(max_budget_usd))
        eff_budget = BudgetGuard(
            ledger_path=repo_root / "data" / "derived" / "llm_cost_ledger.jsonl",
            repo_root=repo_root,
            soft_usd=round(hard * soft_budget_ratio, 4),
            hard_usd=hard,
        )

    if backend == "offline_batch":
        return OfflineBatchJsonRunner(
            mode=offline_mode,
            requests_jsonl_path=requests_jsonl_path,
            responses_jsonl_path=responses_jsonl_path,
            model=primary_model or "offline-batch",
            budget=eff_budget,
            dry_run=dry_run,
        )

    if backend == "openai":
        eff_url = (
            base_url
            or os.environ.get("GFL_LLM_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or ""
        ).strip()
        if not eff_url:
            raise ValueError(
                "openai 后端需要 --base-url 或环境变量 GFL_LLM_BASE_URL / OPENAI_BASE_URL"
            )
        eff_key = (
            api_key
            or os.environ.get("GFL_LLM_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or ""
        ).strip()
        eff_model = (
            primary_model
            or os.environ.get("GFL_LLM_MODEL")
            or "gpt-4o-mini"
        ).strip()
        return OpenAICompatJsonRunner(
            base_url=eff_url,
            model=eff_model,
            api_key=eff_key,
            fast_model=fast_model,
            timeout_sec=timeout_sec,
            max_concurrency=max_concurrency,
            min_max_tokens=min_max_tokens,
            budget=eff_budget,
            dry_run=dry_run,
        )

    if backend == "vertex":
        from gfl_compiler.m3.vertex_client import (
            DEFAULT_PRO_MODEL,
            VertexJsonRunner,
            create_vertex_client,
        )

        if eff_budget is None:
            eff_budget = BudgetGuard(
                ledger_path=repo_root / "data" / "derived" / "vertex_cost_ledger.jsonl",
                repo_root=repo_root,
                soft_usd=160.0,
                hard_usd=185.0,
            )
        if dry_run:
            # 干跑时不初始化云端客户端与思考预算探测，避免产生任何网络请求与费用
            runner = VertexJsonRunner.__new__(VertexJsonRunner)
            runner.client = None  # type: ignore[assignment]
            runner.budget = eff_budget
            runner.primary_model = primary_model or DEFAULT_PRO_MODEL
            runner.fast_model = fast_model or runner.primary_model
            runner.location = location
            runner.batch_available = False
            runner.dry_run = True
            runner.max_concurrency = max_concurrency
            runner._thinking_cache = {}
            runner._safety_cache = {}
            return runner

        client = create_vertex_client(credentials_path=credentials_path, location=location)
        return VertexJsonRunner(
            client=client,
            budget=eff_budget,
            primary_model=primary_model or DEFAULT_PRO_MODEL,
            location=location,
        )

    raise ValueError(f"不支持的 llm-backend: {backend!r}")
