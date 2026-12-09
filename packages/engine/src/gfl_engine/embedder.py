"""OpenAI 兼容 `/v1/embeddings` 客户端（Qwen3-4B 指令头、1024 维 MRL 与无 numpy 懒加载降级）。"""

from __future__ import annotations

import math
import os
from typing import Any

import httpx

DEFAULT_QUERY_INSTRUCT = (
    "Instruct: Given a Girls' Frontline lore query, retrieve relevant story passages, "
    "confidential files, and character records.\nQuery: "
)


def _load_numpy() -> Any | None:
    try:
        import numpy as np

        return np
    except ImportError:
        return None


class EmbedderClient:
    """只读轻量 HTTP 向量编码客户端（严禁加载任何本地神经网络权重）。"""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model_id: str = "Qwen/Qwen3-Embedding-4B",
        embed_dim: int = 1024,
        timeout: float = 15.0,
    ) -> None:
        self.base_url = (base_url or os.environ.get("GFL_EMBED_API_BASE") or "").rstrip("/")
        self.api_key = api_key or os.environ.get("GFL_EMBED_API_KEY") or ""
        self.model_id = model_id
        self.embed_dim = embed_dim
        self.timeout = timeout

    def is_configured(self) -> bool:
        return bool(self.base_url)

    def format_query(self, query: str) -> str:
        """按 Qwen3-Embedding 规范为检索问句附加检索指令前缀。"""
        if query.startswith("Instruct:"):
            return query
        return f"{DEFAULT_QUERY_INSTRUCT}{query}"

    @staticmethod
    def mrl_normalize(vec: list[float] | Any, dim: int = 1024) -> Any:
        """执行 MRL 前 dim 维截断与 L2 归一化，零 NaN/Inf 容忍（无 numpy 时回退纯 Python）。"""
        np = _load_numpy()
        if np is not None:
            arr = np.asarray(vec, dtype=np.float32)[:dim]
            if np.isnan(arr).any() or np.isinf(arr).any():
                raise ValueError("Embedding 向量含 NaN 或 Inf")
            norm = float(np.linalg.norm(arr))
            if norm > 0.0:
                arr = arr / norm
            return arr

        vals = [float(x) for x in list(vec)[:dim]]
        if any(math.isnan(v) or math.isinf(v) for v in vals):
            raise ValueError("Embedding 向量含 NaN 或 Inf")
        norm = math.sqrt(sum(v * v for v in vals))
        if norm > 0.0:
            vals = [v / norm for v in vals]
        return vals

    def embed_query(self, query: str) -> tuple[Any | None, str | None]:
        """编码单条检索问句；未配置或端点不可用时返回 (None, degraded_reason)。"""
        if not self.base_url:
            return None, "embedder_not_configured"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload: dict[str, Any] = {
            "model": self.model_id,
            "input": [self.format_query(query)],
        }
        url = (
            self.base_url
            if self.base_url.endswith("/embeddings")
            else f"{self.base_url}/embeddings"
        )
        try:
            with httpx.Client(
                timeout=httpx.Timeout(self.timeout, connect=0.5),
                trust_env="127.0.0.1" not in url and "localhost" not in url,
            ) as client:
                resp = client.post(url, json=payload, headers=headers)
                resp.raise_for_status()
                data = resp.json()
            raw_vec = data["data"][0]["embedding"]
            return self.mrl_normalize(raw_vec, self.embed_dim), None
        except Exception as exc:
            return None, f"embedder_unreachable:{type(exc).__name__}"
