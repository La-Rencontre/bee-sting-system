"""OpenAI 兼容 `/v1/embeddings` 客户端（Qwen3 指令头、MRL 归一化、连接池复用）。"""

from __future__ import annotations

import contextlib
import math
import os
import threading
import weakref
from typing import Any

import httpx

from gfl_engine.inference_config import is_local_url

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


def _close_tracked_clients(clients: list[httpx.Client]) -> None:
    for cli in clients:
        with contextlib.suppress(Exception):
            if not getattr(cli, "is_closed", False):
                cli.close()
    clients.clear()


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
        connect_timeout: float = 4.0,
    ) -> None:
        self.base_url = (
            base_url if base_url is not None else (os.environ.get("GFL_EMBED_API_BASE") or "")
        ).rstrip("/")
        self.api_key = (
            api_key if api_key is not None else (os.environ.get("GFL_EMBED_API_KEY") or "")
        )
        self.model_id = model_id
        self.embed_dim = embed_dim
        self.timeout = float(timeout)
        self.connect_timeout = float(connect_timeout)
        self._tls = threading.local()
        self._clients_lock = threading.Lock()
        self._tracked_clients: list[httpx.Client] = []
        self._client_trust_env: bool | None = None
        weakref.finalize(self, _close_tracked_clients, self._tracked_clients)

    def _get_client(self, url: str) -> httpx.Client:
        trust_env = not is_local_url(url)
        cli = getattr(self._tls, "client", None)
        cli_te = getattr(self._tls, "trust_env", None)
        if cli is not None and not getattr(cli, "is_closed", False) and cli_te == trust_env:
            return cli
        if cli is not None:
            with contextlib.suppress(Exception):
                cli.close()
        new_cli = httpx.Client(
            timeout=httpx.Timeout(self.timeout, connect=self.connect_timeout),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
            trust_env=trust_env,
        )
        self._tls.client = new_cli
        self._tls.trust_env = trust_env
        with self._clients_lock:
            self._tracked_clients.append(new_cli)
        return new_cli

    def close(self) -> None:
        """显式关闭全部线程局部 HTTP 长连接客户端。"""
        with self._clients_lock:
            _close_tracked_clients(self._tracked_clients)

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
            client = self._get_client(url)
            resp = client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            raw_vec = data["data"][0]["embedding"]
            return self.mrl_normalize(raw_vec, self.embed_dim), None
        except Exception as exc:
            return None, f"embedder_unreachable:{type(exc).__name__}"
