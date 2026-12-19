"""Vertex AI 轻量并发调度客户端（自动探底思考预算、降级模型探测、Batch 探测与预算守护）。"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types
from google.oauth2 import service_account

from gfl_compiler.m3.llm_runner import JsonLlmRunner, strip_json_fences
from gfl_compiler.m3.telemetry import BudgetGuard, BudgetHardStopError

DEFAULT_PRO_MODEL = "gemini-4-neon"
FAST_MODEL_CANDIDATES = ("gemini-4-hydrogen", "gemini-2.5-flash")


def create_vertex_client(
    credentials_path: Path | None = None,
    location: str = "global",
) -> genai.Client:
    """使用 SA JSON 或环境凭据构建 Vertex AI Client（严禁硬编码密钥）。"""
    http_opts = types.HttpOptions(timeout=180_000)
    cred_file = credentials_path
    if cred_file is None and os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        cred_file = Path(os.environ["GOOGLE_APPLICATION_CREDENTIALS"])
    if cred_file and cred_file.exists():
        creds = service_account.Credentials.from_service_account_file(
            str(cred_file),
            scopes=["https://www.googleapis.com/auth/cloud-platform"],
        )
        project = os.environ.get("GOOGLE_CLOUD_PROJECT") or creds.project_id
        return genai.Client(
            vertexai=True,
            credentials=creds,
            project=project,
            location=location,
            http_options=http_opts,
        )

    api_key = os.environ.get("VERTEX_API_KEY") or os.environ.get("GEMINI_API_KEY")
    if api_key:
        return genai.Client(vertexai=True, api_key=api_key, http_options=http_opts)
    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    return genai.Client(
        vertexai=True,
        project=project,
        location=location,
        http_options=http_opts,
    )


def _strip_json_fences(raw_text: str) -> str:
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        return cleaned[start : end + 1]
    return cleaned


def _build_safety_settings(threshold: types.HarmBlockThreshold) -> list[types.SafetySetting]:
    cats = (
        types.HarmCategory.HARM_CATEGORY_HARASSMENT,
        types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
        types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
        types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
    )
    return [types.SafetySetting(category=c, threshold=threshold) for c in cats]


class VertexJsonRunner(JsonLlmRunner):
    """带最小思考预算自适配、并发指数退避、安全阈值回退与 BudgetGuard 拦截的 JSON 调用器。"""

    backend_name = "vertex"

    def __init__(
        self,
        *,
        client: genai.Client,
        budget: BudgetGuard,
        primary_model: str = DEFAULT_PRO_MODEL,
        location: str = "global",
        max_concurrency: int = 6,
        dry_run: bool = False,
    ) -> None:
        self.client = client
        self.budget = budget
        self.primary_model = primary_model
        self.location = location
        self.max_concurrency = max(1, int(max_concurrency))
        self.dry_run = dry_run
        self._thinking_cache: dict[str, types.ThinkingConfig | None] = {}
        self._safety_cache: dict[str, types.HarmBlockThreshold] = {}
        self._probe_thinking_config(self.primary_model)
        self.fast_model = self._probe_fast_model()
        self.batch_available = self._probe_batch_capability()

    def _probe_batch_capability(self) -> bool:
        """检查是否配置了 Vertex Batch GCS 桶；未配置时无缝走在线并发 API。"""
        bucket = os.environ.get("VERTEX_BATCH_GCS_BUCKET", "").strip()
        return bool(bucket)

    def _probe_thinking_config(self, model_id: str) -> types.ThinkingConfig | None:
        if model_id in self._thinking_cache:
            return self._thinking_cache[model_id]

        candidates: list[types.ThinkingConfig | None] = [
            types.ThinkingConfig(thinking_budget=0),
            types.ThinkingConfig(thinking_level="MINIMAL"),
            types.ThinkingConfig(thinking_budget=128),
            types.ThinkingConfig(thinking_level="LOW"),
            None,
        ]
        for tc in candidates:
            try:
                cfg = types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.0,
                    max_output_tokens=256,
                    thinking_config=tc,
                )
                resp = self.client.models.generate_content(
                    model=model_id,
                    contents='Return JSON {"ok": true}',
                    config=cfg,
                )
                if resp.usage_metadata:
                    self.budget.record(
                        stage="probe_thinking",
                        model_id=model_id,
                        batch_id=f"probe:{model_id}",
                        prompt_tokens=int(resp.usage_metadata.prompt_token_count or 0),
                        candidates_tokens=int(resp.usage_metadata.candidates_token_count or 0),
                        total_tokens=int(resp.usage_metadata.total_token_count or 0),
                        reported_thoughts_tokens=int(
                            getattr(resp.usage_metadata, "thoughts_token_count", 0) or 0
                        ),
                    )
                self._thinking_cache[model_id] = tc
                return tc
            except Exception as exc:
                err_s = str(exc)
                if "NOT_FOUND" in err_s or "404" in err_s or "PERMISSION_DENIED" in err_s:
                    raise
                continue
        self._thinking_cache[model_id] = None
        return None

    def _probe_fast_model(self) -> str:
        """探测低价高速备用模型（用于软降级分流）。"""
        for cand in FAST_MODEL_CANDIDATES:
            try:
                self._probe_thinking_config(cand)
                return cand
            except Exception:
                continue
        return self.primary_model

    def select_model(self, *, high_value: bool) -> str:
        if (
            not high_value and self.budget.is_soft_downgraded()
            if hasattr(self.budget, "is_soft_downgraded")
            else False
        ):
            return self.fast_model
        if not high_value and self.budget.soft_downgraded:
            return self.fast_model
        return self.primary_model

    def call_json(
        self,
        *,
        stage: str,
        batch_id: str,
        system_prompt: str,
        user_prompt: str,
        high_value: bool = True,
        max_output_tokens: int = 4096,
        validator: Any = None,
    ) -> tuple[dict[str, Any], str, dict[str, Any]]:
        """发起结构化 JSON 请求并强制计入 Thinking Token。"""
        if self.dry_run:
            raise RuntimeError("dry_run 模式下禁止发起网络调用，请调用 estimate_workload()")
        if not self.budget.can_spend_more():
            raise BudgetHardStopError(f"Vertex 预算已触及硬熔断上限 ${self.budget.hard_usd:.2f}")

        model_id = (
            self.primary_model
            if (high_value or not self.budget.soft_downgraded)
            else self.fast_model
        )
        thinking_cfg = self._probe_thinking_config(model_id)
        safety_th = self._safety_cache.get(model_id, types.HarmBlockThreshold.OFF)
        last_err = ""

        for json_attempt in range(2):
            eff_max_tokens = max(int(max_output_tokens), 8192)
            if json_attempt == 1:
                eff_max_tokens = min(32768, eff_max_tokens * 2)
            extra = (
                f"\n上次输出 JSON 解析失败({last_err})，请仅返回严格合法的单一 JSON 对象。"
                if json_attempt
                else ""
            )
            response = None
            for backoff_i in range(5):
                if not self.budget.can_spend_more():
                    raise BudgetHardStopError(
                        f"Vertex 预算已触及硬熔断上限 ${self.budget.hard_usd:.2f}"
                    )
                cfg = types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    response_mime_type="application/json",
                    temperature=0.0,
                    max_output_tokens=eff_max_tokens,
                    thinking_config=thinking_cfg,
                    safety_settings=_build_safety_settings(safety_th),
                )
                try:
                    response = self.client.models.generate_content(
                        model=model_id,
                        contents=user_prompt + extra,
                        config=cfg,
                    )
                    break
                except Exception as exc:
                    err_s = str(exc)
                    if safety_th == types.HarmBlockThreshold.OFF and (
                        "HarmBlockThreshold" in err_s
                        or "OFF" in err_s
                        or "INVALID_ARGUMENT" in err_s
                    ):
                        safety_th = types.HarmBlockThreshold.BLOCK_ONLY_HIGH
                        self._safety_cache[model_id] = safety_th
                        continue
                    if any(
                        code in err_s
                        for code in (
                            "429",
                            "500",
                            "502",
                            "503",
                            "504",
                            "RESOURCE_EXHAUSTED",
                            "UNAVAILABLE",
                            "DEADLINE_EXCEEDED",
                            "Connection",
                            "RemoteProtocolError",
                            "Timeout",
                        )
                    ):
                        time.sleep(2.0 * (2**backoff_i))
                        continue
                    raise

            if response is None:
                raise RuntimeError(f"Vertex 请求重试耗尽 ({batch_id})")

            usage_entry: dict[str, Any] = {}
            if response.usage_metadata:
                usage_entry = self.budget.record(
                    stage=stage,
                    model_id=model_id,
                    batch_id=batch_id,
                    prompt_tokens=int(response.usage_metadata.prompt_token_count or 0),
                    candidates_tokens=int(response.usage_metadata.candidates_token_count or 0),
                    total_tokens=int(response.usage_metadata.total_token_count or 0),
                    reported_thoughts_tokens=int(
                        getattr(response.usage_metadata, "thoughts_token_count", 0) or 0
                    ),
                )

            finish_reason = ""
            if getattr(response, "candidates", None):
                fr = getattr(response.candidates[0], "finish_reason", None)
                finish_reason = str(fr) if fr is not None else ""

            raw_text = response.text or ""
            if not raw_text.strip():
                last_err = f"empty response (finish_reason={finish_reason or 'UNKNOWN'})"
                continue
            try:
                parsed = json.loads(strip_json_fences(raw_text))
                if not isinstance(parsed, dict):
                    raise ValueError("JSON 根节点非对象")
                if validator is not None:
                    validator(parsed)
                return parsed, model_id, usage_entry
            except Exception as exc:
                fr_note = f" [finish_reason={finish_reason}]" if finish_reason else ""
                last_err = f"{exc}{fr_note}"

        raise RuntimeError(f"{batch_id} JSON 解析两次均失败: {last_err}")
