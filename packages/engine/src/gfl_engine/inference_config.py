"""跨平台推理边车配置统一加载、远程兼容 API 判定与 llama-server 二进制定位。"""

from __future__ import annotations

import os
import platform
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_LOCAL_HOSTNAMES = frozenset({"", "127.0.0.1", "localhost", "::1", "0.0.0.0"})


def is_local_url(url: str) -> bool:
    """判断给定 HTTP URL 是否指向本机地址（127.0.0.1 / localhost / ::1 / 空）。"""
    raw = (url or "").strip()
    if not raw:
        return True
    parsed = urlparse(raw if "://" in raw else f"http://{raw}")
    host = (parsed.hostname or "").strip().lower()
    return host in _LOCAL_HOSTNAMES


@dataclass
class RuntimeInferenceConfig:
    binary: str = "llama-server"
    llama_server_path: str = ""
    backend: str = "auto"
    device: str = "auto"
    host: str = "127.0.0.1"
    profile: str = "auto"
    vram_budget_mb: int = 0
    vram_reserve_mb: int = 800
    threads: int = 0


@dataclass
class EmbedderEndpointConfig:
    model_id: str = "Qwen/Qwen3-Embedding-4B"
    gguf_path: str = "models/gguf/Qwen3-Embedding-4B-Q4_K_M.gguf"
    base_url: str = "http://127.0.0.1:18081/v1"
    api_key: str = ""
    port: int = 18081
    mrl_dim: int = 1024
    timeout_sec: float = 15.0
    connect_timeout_sec: float = 4.0
    ctx_size: int = 1024
    batch_size: int = 256
    ubatch_size: int = 256
    kv_cache_type: str = "q8_0"
    flash_attn: str = "on"
    gpu_layers: int = 99


@dataclass
class RerankerEndpointConfig:
    model_id: str = "Qwen/Qwen3-Reranker-4B"
    gguf_path: str = "models/gguf/Qwen3-Reranker-4B.Q4_K_M.gguf"
    fallback_0_6b_path: str = "models/gguf/Qwen3-Reranker-0.6B-Q4_K_M.gguf"
    base_url: str = "http://127.0.0.1:18082"
    api_key: str = ""
    port: int = 18082
    protocol: str = "auto"
    timeout_sec: float = 25.0
    connect_timeout_sec: float = 4.0
    concurrency: int = 0
    ctx_size: int = 1024
    batch_size: int = 512
    ubatch_size: int = 512
    kv_cache_type: str = "q8_0"
    flash_attn: str = "on"
    gpu_layers: int = 99


@dataclass
class InferenceConfig:
    runtime: RuntimeInferenceConfig = field(default_factory=RuntimeInferenceConfig)
    embedder: EmbedderEndpointConfig = field(default_factory=EmbedderEndpointConfig)
    reranker: RerankerEndpointConfig = field(default_factory=RerankerEndpointConfig)
    source_path: Path | None = None

    @property
    def is_remote_mode(self) -> bool:
        """判断是否应跳过本地拉起 llama-server，直接连接外部/远程兼容 API。"""
        if self.runtime.backend.strip().lower() == "remote":
            return True
        if self.runtime.profile.strip().lower() == "remote-sidecar":
            return True
        if self.embedder.base_url and not is_local_url(self.embedder.base_url):
            return True
        return bool(self.reranker.base_url and not is_local_url(self.reranker.base_url))


def _load_yaml_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        import yaml
    except ImportError:
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _as_int(val: Any, default: int) -> int:
    if val is None or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _as_float(val: Any, default: float) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _as_str(val: Any, default: str) -> str:
    if val is None:
        return default
    return str(val).strip()


def load_inference_config(
    repo_root: Path,
    *,
    explicit_path: Path | None = None,
    overrides: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> InferenceConfig:
    """加载统一推理配置。

    优先级严格为：环境变量 (GFL_*) > overrides 显式参数 > YAML 文件 > 默认值。
    YAML 查找顺序：explicit_path -> config/inference.local.yaml -> config/inference.yaml
    -> config/inference.example.yaml。
    """
    environ = os.environ if env is None else env
    root = Path(repo_root).resolve()

    candidates: list[Path] = []
    if explicit_path is not None:
        candidates.append(Path(explicit_path))
    cfg_dir = root / "config"
    candidates.extend(
        [
            cfg_dir / "inference.local.yaml",
            cfg_dir / "inference.yaml",
            cfg_dir / "inference.example.yaml",
        ]
    )

    chosen_path: Path | None = None
    data: dict[str, Any] = {}
    for cand in candidates:
        if cand.is_file():
            chosen_path = cand
            data = _load_yaml_dict(cand)
            break

    models_sec = data.get("models") if isinstance(data.get("models"), dict) else {}
    rt_sec = dict(data.get("runtime") or {}) if isinstance(data.get("runtime"), dict) else {}
    emb_raw = data.get("embedder") or models_sec.get("embedder") or {}
    emb_sec = dict(emb_raw) if isinstance(emb_raw, dict) else {}
    rrk_raw = data.get("reranker") or models_sec.get("reranker") or {}
    rrk_sec = dict(rrk_raw) if isinstance(rrk_raw, dict) else {}

    ov = dict(overrides or {})
    if isinstance(ov.get("runtime"), dict):
        rt_sec.update({k: v for k, v in ov["runtime"].items() if v is not None})
    if isinstance(ov.get("embedder"), dict):
        emb_sec.update({k: v for k, v in ov["embedder"].items() if v is not None})
    if isinstance(ov.get("reranker"), dict):
        rrk_sec.update({k: v for k, v in ov["reranker"].items() if v is not None})

    # 也支持扁平化 overrides（例如 CLI 参数覆盖）
    for flat_k, target_k in (
        ("llama_server_path", "llama_server_path"),
        ("backend", "backend"),
        ("device", "device"),
        ("host", "host"),
        ("profile", "profile"),
        ("vram_budget_mb", "vram_budget_mb"),
        ("vram_reserve_mb", "vram_reserve_mb"),
        ("threads", "threads"),
    ):
        if ov.get(flat_k) is not None:
            rt_sec[target_k] = ov[flat_k]

    if ov.get("embed_port") is not None:
        emb_sec["port"] = ov["embed_port"]
    if ov.get("embed_base_url") is not None:
        emb_sec["base_url"] = ov["embed_base_url"]
    if ov.get("rerank_port") is not None:
        rrk_sec["port"] = ov["rerank_port"]
    if ov.get("rerank_base_url") is not None:
        rrk_sec["base_url"] = ov["rerank_base_url"]

    rt = RuntimeInferenceConfig(
        binary=_as_str(rt_sec.get("binary"), "llama-server") or "llama-server",
        llama_server_path=_as_str(rt_sec.get("llama_server_path"), ""),
        backend=(_as_str(rt_sec.get("backend"), "auto") or "auto").lower(),
        device=_as_str(rt_sec.get("device"), "auto") or "auto",
        host=_as_str(rt_sec.get("host"), "127.0.0.1") or "127.0.0.1",
        profile=(_as_str(rt_sec.get("profile"), "auto") or "auto").lower(),
        vram_budget_mb=_as_int(rt_sec.get("vram_budget_mb"), 0),
        vram_reserve_mb=max(0, _as_int(rt_sec.get("vram_reserve_mb"), 800)),
        threads=max(0, _as_int(rt_sec.get("threads"), 0)),
    )

    emb_port = _as_int(emb_sec.get("port"), 18081)
    emb_explicit_url = _as_str(emb_sec.get("base_url"), "")
    emb_default_url = f"http://{rt.host}:{emb_port}/v1"
    emb = EmbedderEndpointConfig(
        model_id=_as_str(emb_sec.get("model_id"), "Qwen/Qwen3-Embedding-4B"),
        gguf_path=_as_str(emb_sec.get("gguf_path"), "models/gguf/Qwen3-Embedding-4B-Q4_K_M.gguf"),
        base_url=(emb_explicit_url or emb_default_url).rstrip("/"),
        api_key=_as_str(emb_sec.get("api_key"), ""),
        port=emb_port,
        mrl_dim=max(1, _as_int(emb_sec.get("mrl_dim"), 1024)),
        timeout_sec=max(1.0, _as_float(emb_sec.get("timeout_sec"), 15.0)),
        connect_timeout_sec=max(0.2, _as_float(emb_sec.get("connect_timeout_sec"), 4.0)),
        ctx_size=max(128, _as_int(emb_sec.get("ctx_size"), 1024)),
        batch_size=max(32, _as_int(emb_sec.get("batch_size"), 256)),
        ubatch_size=max(32, _as_int(emb_sec.get("ubatch_size"), 256)),
        kv_cache_type=_as_str(emb_sec.get("kv_cache_type"), "q8_0") or "q8_0",
        flash_attn=_as_str(emb_sec.get("flash_attn"), "on") or "on",
        gpu_layers=_as_int(emb_sec.get("gpu_layers"), 99),
    )

    rrk_port = _as_int(rrk_sec.get("port"), 18082)
    rrk_explicit_url = _as_str(rrk_sec.get("base_url"), "")
    rrk_default_url = f"http://{rt.host}:{rrk_port}"
    rrk = RerankerEndpointConfig(
        model_id=_as_str(rrk_sec.get("model_id"), "Qwen/Qwen3-Reranker-4B"),
        gguf_path=_as_str(rrk_sec.get("gguf_path"), "models/gguf/Qwen3-Reranker-4B.Q4_K_M.gguf"),
        fallback_0_6b_path=_as_str(
            rrk_sec.get("fallback_0_6b_path"),
            "models/gguf/Qwen3-Reranker-0.6B-Q4_K_M.gguf",
        ),
        base_url=(rrk_explicit_url or rrk_default_url).rstrip("/"),
        api_key=_as_str(rrk_sec.get("api_key"), ""),
        port=rrk_port,
        protocol=(_as_str(rrk_sec.get("protocol"), "auto") or "auto").lower(),
        timeout_sec=max(1.0, _as_float(rrk_sec.get("timeout_sec"), 25.0)),
        connect_timeout_sec=max(0.2, _as_float(rrk_sec.get("connect_timeout_sec"), 4.0)),
        concurrency=max(0, _as_int(rrk_sec.get("concurrency"), 0)),
        ctx_size=max(128, _as_int(rrk_sec.get("ctx_size"), 1024)),
        batch_size=max(32, _as_int(rrk_sec.get("batch_size"), 512)),
        ubatch_size=max(32, _as_int(rrk_sec.get("ubatch_size"), 512)),
        kv_cache_type=_as_str(rrk_sec.get("kv_cache_type"), "q8_0") or "q8_0",
        flash_attn=_as_str(rrk_sec.get("flash_attn"), "on") or "on",
        gpu_layers=_as_int(rrk_sec.get("gpu_layers"), 99),
    )

    # 最高优先级：GFL_* 环境变量
    if str(environ.get("GFL_LLAMA_SERVER") or "").strip():
        rt.llama_server_path = str(environ["GFL_LLAMA_SERVER"]).strip()
    if str(environ.get("GFL_INFERENCE_BACKEND") or "").strip():
        rt.backend = str(environ["GFL_INFERENCE_BACKEND"]).strip().lower()
    if str(environ.get("GFL_INFERENCE_PROFILE") or "").strip():
        rt.profile = str(environ["GFL_INFERENCE_PROFILE"]).strip().lower()
    if str(environ.get("GFL_INFERENCE_DEVICE") or "").strip():
        rt.device = str(environ["GFL_INFERENCE_DEVICE"]).strip()
    if str(environ.get("GFL_INFERENCE_THREADS") or "").strip():
        rt.threads = max(0, _as_int(environ["GFL_INFERENCE_THREADS"], rt.threads))
    if str(environ.get("GFL_VRAM_RESERVE_MB") or "").strip():
        rt.vram_reserve_mb = max(0, _as_int(environ["GFL_VRAM_RESERVE_MB"], rt.vram_reserve_mb))

    if "GFL_EMBED_API_BASE" in environ:
        emb.base_url = str(environ.get("GFL_EMBED_API_BASE") or "").strip().rstrip("/")
    if str(environ.get("GFL_EMBED_API_KEY") or "").strip():
        emb.api_key = str(environ["GFL_EMBED_API_KEY"]).strip()
    if str(environ.get("GFL_EMBED_MODEL") or "").strip():
        emb.model_id = str(environ["GFL_EMBED_MODEL"]).strip()
    if str(environ.get("GFL_EMBED_TIMEOUT") or "").strip():
        emb.timeout_sec = max(1.0, _as_float(environ["GFL_EMBED_TIMEOUT"], emb.timeout_sec))

    if "GFL_RERANK_API_BASE" in environ:
        rrk.base_url = str(environ.get("GFL_RERANK_API_BASE") or "").strip().rstrip("/")
    if str(environ.get("GFL_RERANK_API_KEY") or "").strip():
        rrk.api_key = str(environ["GFL_RERANK_API_KEY"]).strip()
    if str(environ.get("GFL_RERANK_MODEL") or "").strip():
        rrk.model_id = str(environ["GFL_RERANK_MODEL"]).strip()
    if str(environ.get("GFL_RERANK_PROTOCOL") or "").strip():
        rrk.protocol = str(environ["GFL_RERANK_PROTOCOL"]).strip().lower()
    if str(environ.get("GFL_RERANK_TIMEOUT") or "").strip():
        rrk.timeout_sec = max(1.0, _as_float(environ["GFL_RERANK_TIMEOUT"], rrk.timeout_sec))
    if str(environ.get("GFL_RERANK_CONCURRENCY") or "").strip():
        rrk.concurrency = max(0, _as_int(environ["GFL_RERANK_CONCURRENCY"], rrk.concurrency))

    return InferenceConfig(runtime=rt, embedder=emb, reranker=rrk, source_path=chosen_path)


def _resolve_bin_candidate(raw_path: str, repo_root: Path | None) -> Path | None:
    text = (raw_path or "").strip()
    if not text:
        return None
    cand = Path(text).expanduser()
    if cand.is_file():
        return cand.resolve()
    if repo_root is not None and not cand.is_absolute():
        rel = (repo_root / cand).resolve()
        if rel.is_file():
            return rel
    return None


def find_llama_server(
    *,
    repo_root: Path | None = None,
    config_path_hint: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """桌面三端统一定位 llama-server 可执行文件。"""
    environ = os.environ if env is None else env

    # 1) GFL_LLAMA_SERVER 环境变量
    env_cand = _resolve_bin_candidate(str(environ.get("GFL_LLAMA_SERVER") or ""), repo_root)
    if env_cand is not None:
        return str(env_cand)

    # 2) inference.yaml runtime.llama_server_path
    cfg_cand = _resolve_bin_candidate(config_path_hint or "", repo_root)
    if cfg_cand is not None:
        return str(cfg_cand)

    # 3) PATH 查找
    which_bin = shutil.which("llama-server")
    if which_bin:
        return which_bin

    # 4) 项目内 bin/ 与 tools/ 目录
    root = repo_root or Path(__file__).resolve().parents[4]
    sys_name = platform.system()
    local_bins = [
        root / "bin" / "llama-server.exe",
        root / "bin" / "llama-server",
        root / "tools" / "llama-cpp-cuda" / "llama-server.exe",
        root / "tools" / "llama-cpp-cuda" / "llama-server",
    ]
    for p in local_bins:
        if p.is_file():
            return str(p.resolve())

    # 5) 操作系统默认安装位置
    if sys_name == "Windows":
        local_app = str(environ.get("LOCALAPPDATA") or "")
        if local_app:
            winget_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
            if winget_root.exists():
                for cand in winget_root.rglob("llama-server.exe"):
                    return str(cand)
    elif sys_name == "Darwin":
        for p in (
            Path("/opt/homebrew/bin/llama-server"),
            Path("/usr/local/bin/llama-server"),
        ):
            if p.is_file():
                return str(p)
    else:
        for p in (
            Path("/usr/local/bin/llama-server"),
            Path("/usr/bin/llama-server"),
            Path.home() / ".local" / "bin" / "llama-server",
        ):
            if p.is_file():
                return str(p)
    return None
