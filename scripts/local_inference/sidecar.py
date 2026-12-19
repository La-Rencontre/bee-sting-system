"""桌面三端（Windows / macOS / Linux）llama-server HTTP 推理边车统一管理器。"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

VALID_PROFILES = (
    "auto",
    "full",
    "balanced",
    "remote-sidecar",
    "embed-only",
    "cpu",
)

_INTEGRATED_GPU_MARKERS = (
    "610m",
    "680m",
    "760m",
    "780m",
    "uhd",
    "iris",
    "vega",
    "integrated",
    "radeon(tm) graphics",
)
_DISCRETE_GPU_MARKERS = (
    "nvidia",
    "rtx",
    "geforce",
    "gtx",
    "quadro",
    "tesla",
    "radeon rx",
    "arc ",
)


def resolve_repo_root() -> Path:
    env_root = os.environ.get("GFL_PROJECT_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


def _import_inference_config() -> Any:
    try:
        from gfl_engine import inference_config

        return inference_config
    except ImportError:
        eng_src = str(resolve_repo_root() / "packages" / "engine" / "src")
        if eng_src not in sys.path:
            sys.path.insert(0, eng_src)
        from gfl_engine import inference_config

        return inference_config


def _detect_mem_total_mb() -> int | None:
    """尽最大努力探测系统物理总内存（MiB，支持 Linux / macOS / Windows）。"""
    try:
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    return kb // 1024
    except Exception:
        pass
    sys_name = platform.system()
    if sys_name == "Darwin":
        try:
            out = subprocess.check_output(
                ["sysctl", "-n", "hw.memsize"], text=True, timeout=3
            ).strip()
            if out.isdigit():
                return int(out) // (1024 * 1024)
        except Exception:
            pass
    if sys_name == "Windows":
        try:
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx(dwLength=ctypes.sizeof(_MemoryStatusEx))
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return int(stat.ullTotalPhys // (1024 * 1024))
        except Exception:
            pass
    return None


def detect_runtime_environment(
    *,
    system_name: str | None = None,
    machine: str | None = None,
    env: Mapping[str, str] | None = None,
    cpu_count: int | None = None,
    mem_total_mb: int | None = None,
    vram_free_mb: int | None = None,
) -> dict[str, Any]:
    """探测桌面端运行环境（OS、架构、CPU 核数、内存与推荐档位）。"""
    sys_name = system_name or platform.system()
    mach = machine or platform.machine()
    _ = env
    cores = cpu_count if cpu_count is not None else (os.cpu_count() or 4)
    mem_mb = mem_total_mb if mem_total_mb is not None else _detect_mem_total_mb()
    is_arm64 = mach.lower() in {"arm64", "aarch64"}
    rec_threads = max(4, min(12, cores))

    rec_profile = "full"
    if vram_free_mb is not None:
        if vram_free_mb < 2200:
            rec_profile = "cpu"
        elif vram_free_mb < 6200:
            rec_profile = "balanced"
        else:
            rec_profile = "full"
    elif sys_name == "Darwin" and is_arm64 and mem_mb is not None and mem_mb < 16384:
        rec_profile = "balanced"

    return {
        "os": sys_name,
        "machine": mach,
        "is_arm64": is_arm64,
        "cpu_count": cores,
        "mem_total_mb": mem_mb,
        "vram_free_mb": vram_free_mb,
        "recommended_threads": rec_threads,
        "recommended_profile": rec_profile,
    }


def find_llama_server(
    env: Mapping[str, str] | None = None,
    *,
    repo_root: Path | None = None,
    config_path_hint: str | None = None,
) -> str | None:
    """桌面三端统一定位 llama-server 可执行文件（复用 inference_config.find_llama_server）。"""
    ic = _import_inference_config()
    root = repo_root or resolve_repo_root()
    hint = config_path_hint
    if hint is None:
        with contextlib.suppress(Exception):
            hint = ic.load_inference_config(root, env=env).runtime.llama_server_path
    return ic.find_llama_server(repo_root=root, config_path_hint=hint, env=env)


def parse_devices_info(devices_output: str) -> list[dict[str, Any]]:
    """解析 llama-server --list-devices 输出为结构化多厂商设备列表。"""
    devices: list[dict[str, Any]] = []
    dev_re = re.compile(
        r"^(?P<dev_id>(?:CUDA|MTL|Metal|ROCm|HIP|Vulkan|SYCL)\d*)\s*:\s*(?P<desc>.+)$",
        re.IGNORECASE,
    )
    mem_re = re.compile(
        r"\(\s*(\d+)\s*MiB(?:\s*,\s*(\d+)\s*MiB\s*free)?\s*\)",
        re.IGNORECASE,
    )
    for raw in devices_output.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        m = dev_re.match(ln)
        if not m:
            continue
        dev_id = m.group("dev_id").strip()
        desc = m.group("desc").strip()
        low_id = dev_id.lower()
        low_desc = desc.lower()

        if low_id.startswith("cuda"):
            backend = "cuda"
        elif low_id.startswith(("mtl", "metal")):
            backend = "metal"
        elif low_id.startswith(("rocm", "hip")):
            backend = "rocm"
        elif low_id.startswith("vulkan"):
            backend = "vulkan"
        else:
            backend = "sycl"

        mm = mem_re.search(desc)
        total_mb = int(mm.group(1)) if mm else None
        free_mb = int(mm.group(2)) if (mm and mm.group(2)) else total_mb
        is_integrated = any(k in low_desc for k in _INTEGRATED_GPU_MARKERS) and not any(
            k in low_desc for k in _DISCRETE_GPU_MARKERS
        )
        devices.append(
            {
                "device_id": dev_id,
                "backend": backend,
                "description": desc,
                "total_mb": total_mb,
                "free_mb": free_mb,
                "is_integrated": is_integrated,
            }
        )
    return devices


def select_backend_from_devices(
    *,
    system_name: str,
    machine: str,
    devices_output: str,
) -> tuple[str, str | None]:
    """根据平台与 `llama-server --list-devices` 输出纯函数确定最优推理后端与设备名。"""
    parsed = parse_devices_info(devices_output)
    lines = [ln.strip() for ln in devices_output.splitlines() if ln.strip()]

    if system_name == "Darwin":
        mtl = [d for d in parsed if d["backend"] == "metal"]
        if mtl:
            return ("metal", str(mtl[0]["device_id"]))
        for ln in lines:
            if "metal" in ln.lower() or "apple" in ln.lower():
                dev_id = ln.split(":", 1)[0].strip()
                return ("metal", dev_id)
        if machine.lower() in {"arm64", "aarch64"}:
            return ("metal", None)
        return ("cpu", None)

    for cand_backend in ("cuda", "rocm", "sycl", "vulkan"):
        matches = [d for d in parsed if d["backend"] == cand_backend]
        if not matches:
            continue
        discrete = [d for d in matches if not d["is_integrated"]]
        chosen = discrete[0] if discrete else matches[0]
        return (cand_backend, str(chosen["device_id"]))

    return ("cpu", None)


def query_nvidia_free_mb() -> int | None:
    """查询本机 NVIDIA GPU 当前可用显存（MiB），无 nvidia-smi 时返回 None。"""
    if not shutil.which("nvidia-smi"):
        return None
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            text=True,
            timeout=5,
        ).strip()
        return int(out.splitlines()[0].strip())
    except Exception:
        return None


def probe_llama_server_capabilities(llama_bin: str) -> dict[str, Any]:
    """探测 llama-server --help 参数能力矩阵，兼容新旧 llama.cpp 版本标志。"""
    caps: dict[str, Any] = {
        "flash_attn_mode": "arg",
        "supports_kv_unified": False,
        "supports_cache_ram": True,
        "supports_device": True,
        "supports_reranking": True,
    }
    try:
        proc = subprocess.run(
            [llama_bin, "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=8,
        )
        help_txt = f"{proc.stdout}\n{proc.stderr}"
    except Exception:
        return caps

    if not help_txt.strip():
        return caps

    if re.search(r"--flash-attn\s+\[on\|off", help_txt, re.IGNORECASE) or re.search(
        r"-fa,\s+--flash-attn\s+\[", help_txt
    ):
        caps["flash_attn_mode"] = "arg"
    elif re.search(r"(?:^|\s)(?:-fa|--flash-attn)\b", help_txt, re.MULTILINE):
        caps["flash_attn_mode"] = "flag"
    else:
        caps["flash_attn_mode"] = "none"

    caps["supports_kv_unified"] = bool(
        re.search(r"(?:--kv-unified|-kvu)\b", help_txt)
    )
    caps["supports_cache_ram"] = bool(
        re.search(r"(?:--cache-ram|-cram)\b", help_txt)
    )
    caps["supports_device"] = bool(
        re.search(r"(?:--device|-dev)\b", help_txt)
    )
    caps["supports_reranking"] = bool(
        re.search(r"(?:--rerank|--reranking)\b", help_txt)
    )
    return caps


SMALL_RERANK_MIN_GPU_FREE_MB = 1200
EMBED_4B_EST_VRAM_MB = 2600


def compute_embed_ngl(
    *,
    profile: str,
    backend: str,
    free_mb_after_rerank: int | None,
    vram_reserve_mb: int = 800,
) -> int:
    """计算 Embedder GPU 层数：预留安全显存防 WDDM 共享内存溢出。"""
    if backend == "cpu" or profile in {"cpu", "remote-sidecar"}:
        return 0
    if profile == "embed-only":
        return 99
    if free_mb_after_rerank is None:
        return 99
    if free_mb_after_rerank >= 2700:
        return 99
    reserve = max(650, int(vram_reserve_mb))
    avail = int(free_mb_after_rerank) - reserve
    if avail < 400:
        return 0
    return max(4, min(34, int(avail / 68)))


def compute_small_rerank_ngl(
    *,
    backend: str,
    free_mb_after_embed: int | None,
    min_full_gpu_mb: int = SMALL_RERANK_MIN_GPU_FREE_MB,
    vram_reserve_mb: int = 650,
) -> int:
    """计算 balanced 档 0.6B Reranker GPU 层数（充足时全层上卡，紧张时卸载或退 CPU）。"""
    if backend == "cpu":
        return 0
    if free_mb_after_embed is None:
        return 99
    free_val = int(free_mb_after_embed)
    if free_val >= int(min_full_gpu_mb):
        return 99
    reserve = max(500, min(int(vram_reserve_mb), max(500, int(min_full_gpu_mb) - 350)))
    avail = free_val - reserve
    if avail < 200:
        return 0
    return max(4, min(24, int(avail / 20)))


def _pick_small_reranker(models_dir: Path) -> Path:
    for name in (
        "Qwen3-Reranker-0.6B-Q4_K_M.gguf",
        "Qwen3-Reranker-0.6B.Q4_K_M.gguf",
        "Qwen3-Reranker-0.6B-Q8_0.gguf",
        "Qwen3-Reranker-0.6B.Q8_0.gguf",
    ):
        cand = models_dir / name
        if cand.exists():
            return cand
    return models_dir / "Qwen3-Reranker-0.6B-Q4_K_M.gguf"


def _validate_no_06b_embedding(embed_model_hint: str) -> None:
    low = embed_model_hint.lower()
    if "0.6b" in low or "0_6b" in low or "0.6-b" in low:
        raise ValueError(
            "绝对红线拦截：严禁使用 Qwen3-Embedding-0.6B 查询由 Qwen3-Embedding-4B 构建的 "
            "vectors.lance 向量库！0.6B 模型仅限用于纯文本 Reranker。"
        )


def _append_flash_attn(args: list[str], mode: str, value: str) -> None:
    if mode == "arg":
        args.extend(["--flash-attn", value or "on"])
    elif mode == "flag":
        args.append("-fa")


def build_sidecar_specs(
    *,
    models_dir: Path,
    profile: str,
    backend: str,
    device: str | None,
    embed_port: int,
    rerank_port: int,
    threads: int | None = None,
    embed_model_override: Path | str | None = None,
    rerank_model_override: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    has_gpu_devices: bool = False,
    capabilities: Mapping[str, Any] | None = None,
    host: str = "127.0.0.1",
    small_rerank_ngl: int | None = None,
) -> dict[str, dict[str, Any]]:
    """构建 Reranker/Embedder 启动参数清单（含能力矩阵适配与 CPU/balanced 防护）。"""
    if profile not in VALID_PROFILES or profile == "auto":
        if profile != "auto":
            raise ValueError(f"不支持的 profile={profile}，可选: {VALID_PROFILES}")
        profile = "cpu" if backend == "cpu" else "full"

    environ = os.environ if env is None else env
    emb_override_str = str(
        embed_model_override
        if embed_model_override is not None
        else environ.get("GFL_EMBED_MODEL", "")
    ).strip()
    if emb_override_str:
        _validate_no_06b_embedding(emb_override_str)

    if profile == "remote-sidecar" or backend == "remote":
        return {}

    caps = dict(capabilities or {})
    fa_mode = str(caps.get("flash_attn_mode", "arg"))
    sup_kvu = bool(caps.get("supports_kv_unified", False))
    sup_cram = bool(caps.get("supports_cache_ram", True))
    sup_dev = bool(caps.get("supports_device", True))

    emb_4b = (
        Path(emb_override_str)
        if emb_override_str
        else (models_dir / "Qwen3-Embedding-4B-Q4_K_M.gguf")
    )
    _validate_no_06b_embedding(str(emb_4b))
    rrk_4b = (
        Path(str(rerank_model_override))
        if rerank_model_override
        else (models_dir / "Qwen3-Reranker-4B.Q4_K_M.gguf")
    )
    rrk_06b = _pick_small_reranker(models_dir)

    on_cpu_global = backend == "cpu" or profile == "cpu"
    ngl_default = 0 if on_cpu_global else 99
    dev_flags = (
        ["--device", device] if (sup_dev and device and backend not in {"cpu", "metal"}) else []
    )
    cpu_none_flags = ["--device", "none"] if (sup_dev and has_gpu_devices) else []
    ctx_str = "1024"
    thread_flags = ["-t", str(threads)] if (threads and threads > 0) else []

    specs: dict[str, dict[str, Any]] = {}
    if profile != "embed-only":
        use_small_rrk = profile == "balanced" and rrk_06b.exists()
        rrk_model = rrk_06b if use_small_rrk else rrk_4b
        if use_small_rrk and not on_cpu_global:
            rrk_ngl = ngl_default if small_rerank_ngl is None else max(0, int(small_rerank_ngl))
            rrk_on_cpu = rrk_ngl <= 0
        else:
            rrk_on_cpu = on_cpu_global
            rrk_ngl = 0 if rrk_on_cpu else ngl_default
        rrk_dev = (
            cpu_none_flags
            if (rrk_on_cpu and has_gpu_devices)
            else ([] if rrk_on_cpu else dev_flags)
        )
        rrk_ctx = "512" if rrk_on_cpu else "1024"
        rrk_batch = "256" if rrk_on_cpu else "512"
        rrk_np = (
            "2"
            if (not rrk_on_cpu) and (profile == "full" or (use_small_rrk and rrk_ngl >= 99))
            else "1"
        )
        rrk_threads = thread_flags if thread_flags else (["-t", "8"] if rrk_on_cpu else [])

        rrk_args = [
            "-m",
            str(rrk_model),
            "--host",
            host,
            "--port",
            str(rerank_port),
            *rrk_dev,
            "-ngl",
            str(rrk_ngl),
            *rrk_threads,
            "-c",
            rrk_ctx,
            "-b",
            rrk_batch,
            "-ub",
            rrk_batch,
            "-np",
            rrk_np,
        ]
        if sup_cram:
            rrk_args.extend(["--cache-ram", "256"])
        if not rrk_on_cpu:
            _append_flash_attn(rrk_args, fa_mode, "on")
            rrk_args.extend(["-ctk", "q8_0", "-ctv", "q8_0"])
            if sup_kvu and int(rrk_np) > 1 and backend == "cuda":
                rrk_args.append("--kv-unified")
        specs["rerank"] = {
            "model": rrk_model,
            "port": rerank_port,
            "ngl": rrk_ngl,
            "args": rrk_args,
        }

    emb_on_cpu = on_cpu_global
    emb_dev = (
        cpu_none_flags if (emb_on_cpu and has_gpu_devices) else ([] if emb_on_cpu else dev_flags)
    )
    emb_threads = thread_flags if thread_flags else (["-t", "8"] if emb_on_cpu else [])
    emb_args = [
        "-m",
        str(emb_4b),
        "--host",
        host,
        "--port",
        str(embed_port),
        *emb_dev,
        "-ngl",
        "0" if emb_on_cpu else "{EMBED_NGL}",
        *emb_threads,
        "--embeddings",
        "--pooling",
        "last",
        "-c",
        ctx_str,
        "-b",
        "256",
        "-ub",
        "256",
        "-np",
        "1",
    ]
    if not emb_on_cpu:
        _append_flash_attn(emb_args, fa_mode, "on")
        emb_args.extend(["-ctk", "q8_0", "-ctv", "q8_0"])
    specs["embed"] = {
        "model": emb_4b,
        "port": embed_port,
        "ngl": 0 if emb_on_cpu else ngl_default,
        "args": emb_args,
    }
    return specs


def _wait_health(port: int, timeout_sec: float = 45.0, *, host: str = "127.0.0.1") -> bool:
    url = f"http://{host}:{port}/health"
    deadline = time.monotonic() + timeout_sec
    with httpx.Client(timeout=2.0, trust_env=False) as client:
        while time.monotonic() < deadline:
            try:
                resp = client.get(url)
                if resp.status_code == 200 and resp.json().get("status") == "ok":
                    return True
            except Exception:
                pass
            time.sleep(0.6)
    return False


def _probe_endpoint_health(
    base_url: str,
    *,
    api_key: str = "",
) -> dict[str, Any]:
    ic = _import_inference_config()
    clean = (base_url or "").strip().rstrip("/")
    root_url = clean[:-3] if clean.endswith("/v1") else clean
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    is_local = ic.is_local_url(root_url)
    probe_urls = (
        (f"{root_url}/health", f"{root_url}/v1/models")
        if is_local
        else (f"{root_url}/v1/models", f"{root_url}/health")
    )
    try:
        with httpx.Client(timeout=3.0, trust_env=not is_local) as client:
            for url in probe_urls:
                try:
                    r = client.get(url, headers=headers)
                    if 200 <= r.status_code < 400:
                        return {"url": clean, "healthy": True, "status_code": r.status_code}
                except Exception:
                    continue
        return {"url": clean, "healthy": False, "error": "unreachable"}
    except Exception as exc:
        return {"url": clean, "healthy": False, "error": type(exc).__name__}


def _inspect_pid_llama_server(pid: int) -> bool | None:
    """校验 PID 对应进程是否仍在运行且确实为 llama-server（防误杀其它进程）。"""
    sys_name = platform.system()
    if sys_name == "Windows":
        try:
            proc = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=4,
            )
            out = proc.stdout.strip()
            if not out or "no tasks" in out.lower() or "没有运行的任务" in out:
                return False
            first_col = out.splitlines()[0].split(",", 1)[0].strip().strip('"').lower()
            return "llama-server" in first_col
        except Exception:
            return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return None
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "comm="],
            capture_output=True,
            text=True,
            timeout=3,
        )
        name = proc.stdout.strip().lower()
        if not name:
            return False
        return "llama-server" in name
    except Exception:
        return True


def _wait_pid_exit(pid: int, timeout_sec: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        alive = _inspect_pid_llama_server(pid)
        if alive is False:
            return True
        time.sleep(0.25)
    return _inspect_pid_llama_server(pid) is False


def _stop_pid_file(pid_file: Path) -> bool:
    if not pid_file.exists():
        return False
    raw = pid_file.read_text(encoding="utf-8", errors="ignore").strip()
    pid_file.unlink(missing_ok=True)
    if not raw.isdigit():
        return False
    pid = int(raw)
    is_target = _inspect_pid_llama_server(pid)
    if is_target is False:
        return False

    if platform.system() == "Windows":
        subprocess.run(
            ["taskkill", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        if not _wait_pid_exit(pid, timeout_sec=3.0):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
    else:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
            if not _wait_pid_exit(pid, timeout_sec=3.0):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
    return True


def cmd_stop(log_dir: Path) -> dict[str, Any]:
    """仅基于 PID 文件校验并优雅停止由本工具管理的 llama-server 实例。"""
    stopped = {name: _stop_pid_file(log_dir / f"{name}.pid") for name in ("rerank", "embed")}
    return {"status": "stopped", "pid_files": stopped}


def _resolve_effective_free_vram_mb(
    devices_info: list[dict[str, Any]],
    backend: str,
    selected_device: str | None,
) -> tuple[int | None, int | None]:
    """返回 (保守可用显存 MiB, nvidia-smi 空闲显存 MiB)，防止 WDDM 共享内存虚报。"""
    nv_free = query_nvidia_free_mb()
    dev_free: int | None = None
    is_nvidia_dev = backend == "cuda"
    for d in devices_info:
        if selected_device and str(d.get("device_id")) == selected_device:
            dev_free = d.get("free_mb")
            if "nvidia" in str(d.get("description") or "").lower():
                is_nvidia_dev = True
            break
    if is_nvidia_dev and nv_free is not None:
        eff = min(nv_free, dev_free) if dev_free is not None else nv_free
        return eff, nv_free
    return (dev_free if dev_free is not None else nv_free), nv_free


def _probe_post_start_free_vram_mb(
    llama_bin: str,
    prev_devices_info: list[dict[str, Any]],
    backend: str,
    selected_device: str | None,
    *,
    prev_free_mb: int | None,
    est_used_mb: int,
    vram_budget_mb: int = 0,
) -> int | None:
    """启动首个模型后复探剩余可用显存，若驱动回传静态值则按保守估算扣减。"""
    devices_now = prev_devices_info
    is_nvidia = backend == "cuda" or any(
        selected_device
        and str(d.get("device_id")) == selected_device
        and "nvidia" in str(d.get("description") or "").lower()
        for d in prev_devices_info
    )
    if not is_nvidia or query_nvidia_free_mb() is None:
        with contextlib.suppress(Exception):
            dev_out = subprocess.check_output(
                [llama_bin, "--list-devices"], text=True, timeout=8
            )
            parsed = parse_devices_info(dev_out)
            if parsed:
                devices_now = parsed
    post_free, _ = _resolve_effective_free_vram_mb(devices_now, backend, selected_device)
    if post_free is None:
        if prev_free_mb is not None:
            post_free = max(0, prev_free_mb - est_used_mb)
    elif prev_free_mb is not None and post_free >= prev_free_mb:
        post_free = max(0, prev_free_mb - est_used_mb)
    if vram_budget_mb > 0:
        budget_rem = max(0, int(vram_budget_mb) - est_used_mb)
        post_free = budget_rem if post_free is None else min(post_free, budget_rem)
    return post_free


def resolve_auto_profile(
    *,
    requested_profile: str,
    backend: str,
    models_dir: Path,
    eff_free_vram_mb: int | None,
    vram_budget_mb: int = 0,
) -> tuple[str, str | None]:
    """当 profile=auto 时根据可用显存与本地权重自动挑选最佳运行档位。"""
    if requested_profile != "auto":
        return requested_profile, None
    if backend == "cpu":
        return "cpu", None

    cap = eff_free_vram_mb
    if vram_budget_mb > 0:
        cap = min(cap, vram_budget_mb) if cap is not None else vram_budget_mb

    if cap is not None and cap < 6200:
        if _pick_small_reranker(models_dir).exists():
            return (
                "balanced",
                f"当前可用显存 {cap} MiB (< 6200 MiB)，已自动启用 balanced 档"
                "（4B Embed + 0.6B Rerank）以防共享显存溢出。",
            )
        return (
            "full",
            f"当前可用显存 {cap} MiB (< 6200 MiB) 且本地未找到 0.6B Reranker，"
            "将继续以 full 档启动（Reranker 全层上卡、Embedder 保守降层）；"
            "建议关闭占显存应用，或通过 `bootstrap.py models --profile balanced` 下载 0.6B 权重。",
        )
    return "full", None


def cmd_start(
    *,
    repo_root: Path,
    profile: str | None = None,
    backend_override: str | None = None,
    device_override: str | None = None,
    embed_port: int | None = None,
    rerank_port: int | None = None,
    models_dir: Path | None = None,
    threads: int | None = None,
) -> dict[str, Any]:
    ic = _import_inference_config()
    cfg = ic.load_inference_config(repo_root)

    req_profile = (profile or cfg.runtime.profile or "auto").strip().lower()
    req_backend = (backend_override or cfg.runtime.backend or "auto").strip().lower()
    req_device = (device_override or cfg.runtime.device or "auto").strip()
    eff_emb_port = int(embed_port if embed_port is not None else cfg.embedder.port)
    eff_rrk_port = int(rerank_port if rerank_port is not None else cfg.reranker.port)
    eff_threads = threads if threads is not None else (cfg.runtime.threads or None)
    host = cfg.runtime.host or "127.0.0.1"

    if req_profile == "remote-sidecar" or req_backend == "remote" or cfg.is_remote_mode:
        emb_base = cfg.embedder.base_url
        rrk_base = cfg.reranker.base_url
        emb_model = cfg.embedder.model_id
        _validate_no_06b_embedding(emb_model)
        if not emb_base and not rrk_base:
            raise ValueError(
                "remote-sidecar 模式要求至少配置 "
                "GFL_EMBED_API_BASE / GFL_RERANK_API_BASE 或 inference.local.yaml"
            )
        return {
            "status": "remote-sidecar",
            "profile": "remote-sidecar",
            "config_source": str(cfg.source_path) if cfg.source_path else None,
            "embed_api_base": emb_base or None,
            "rerank_api_base": rrk_base or None,
            "embed_model": emb_model,
            "embed_health": _probe_endpoint_health(emb_base, api_key=cfg.embedder.api_key)
            if emb_base
            else None,
            "rerank_health": _probe_endpoint_health(rrk_base, api_key=cfg.reranker.api_key)
            if rrk_base
            else None,
        }

    llama_bin = find_llama_server(
        repo_root=repo_root, config_path_hint=cfg.runtime.llama_server_path
    )
    if not llama_bin:
        raise FileNotFoundError("未找到 llama-server 可执行文件，请运行 sidecar.py doctor 诊断")

    log_dir = repo_root / "data" / "derived" / "sidecar_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    cmd_stop(log_dir)

    dev_out = ""
    with contextlib.suppress(Exception):
        dev_out = subprocess.check_output([llama_bin, "--list-devices"], text=True, timeout=8)
    devices_info = parse_devices_info(dev_out)
    caps = probe_llama_server_capabilities(llama_bin)

    if req_backend == "auto":
        backend, auto_dev = select_backend_from_devices(
            system_name=platform.system(),
            machine=platform.machine(),
            devices_output=dev_out,
        )
        device = auto_dev if req_device == "auto" else req_device
    else:
        backend = req_backend
        device = None if req_device == "auto" else req_device

    mdir = models_dir or (repo_root / "models" / "gguf")
    eff_free_mb, nv_free_mb = _resolve_effective_free_vram_mb(devices_info, backend, device)
    eff_profile, advisory = resolve_auto_profile(
        requested_profile=req_profile,
        backend=backend,
        models_dir=mdir,
        eff_free_vram_mb=eff_free_mb,
        vram_budget_mb=cfg.runtime.vram_budget_mb,
    )

    emb_cfg_path = Path(cfg.embedder.gguf_path)
    emb_override = (
        (repo_root / emb_cfg_path) if not emb_cfg_path.is_absolute() else emb_cfg_path
    )
    rrk_cfg_path = Path(cfg.reranker.gguf_path)
    rrk_override = (
        (repo_root / rrk_cfg_path) if not rrk_cfg_path.is_absolute() else rrk_cfg_path
    )

    specs = build_sidecar_specs(
        models_dir=mdir,
        profile=eff_profile,
        backend=backend,
        device=device,
        embed_port=eff_emb_port,
        rerank_port=eff_rrk_port,
        threads=eff_threads,
        embed_model_override=str(emb_override) if emb_override.exists() else None,
        rerank_model_override=str(rrk_override) if rrk_override.exists() else None,
        has_gpu_devices=bool(devices_info),
        capabilities=caps,
        host=host,
    )

    started: dict[str, Any] = {
        "backend": backend,
        "device": device,
        "profile": eff_profile,
        "requested_profile": req_profile,
        "effective_free_vram_mb": eff_free_mb,
        "nvidia_free_mb": nv_free_mb,
        "capabilities": caps,
    }
    if advisory:
        started["advisory"] = advisory
        print(f"[advisory] {advisory}", file=sys.stderr)

    creation_flags = subprocess.CREATE_NO_WINDOW if platform.system() == "Windows" else 0

    def _launch_rerank(
        rrk_spec: dict[str, Any],
        extra_meta: dict[str, Any] | None = None,
    ) -> None:
        if not Path(rrk_spec["model"]).exists():
            raise FileNotFoundError(f"缺少 Reranker 模型: {rrk_spec['model']}")
        with (
            (log_dir / "rerank_stdout.log").open("wb") as out_f,
            (log_dir / "rerank_stderr.log").open("wb") as err_f,
        ):
            proc = subprocess.Popen(
                [llama_bin, *rrk_spec["args"]],
                stdout=out_f,
                stderr=err_f,
                creationflags=creation_flags,
            )
        (log_dir / "rerank.pid").write_text(str(proc.pid), encoding="ascii")
        if not _wait_health(eff_rrk_port, host=host):
            raise RuntimeError(
                f"Reranker 未在 45s 内就绪，详见 {log_dir / 'rerank_stderr.log'}"
            )
        info: dict[str, Any] = {
            "pid": proc.pid,
            "port": eff_rrk_port,
            "ngl": rrk_spec["ngl"],
        }
        if extra_meta:
            info.update(extra_meta)
        started["rerank"] = info

    def _launch_embed(
        emb_spec: dict[str, Any],
        *,
        probe_after_rerank: bool,
    ) -> None:
        if not Path(emb_spec["model"]).exists():
            raise FileNotFoundError(f"缺少 Embedding 模型: {emb_spec['model']}")
        if emb_spec["ngl"] == 0:
            emb_ngl = 0
        else:
            if probe_after_rerank:
                post_eff_free, _ = _resolve_effective_free_vram_mb(
                    devices_info, backend, device
                )
                rrk_on_gpu = (
                    "rerank" in specs
                    and eff_profile == "full"
                    and int(specs["rerank"].get("ngl") or 0) > 0
                )
                eff_for_embed = (
                    max(0, post_eff_free - 1000)
                    if (post_eff_free is not None and rrk_on_gpu)
                    else post_eff_free
                )
            else:
                eff_for_embed = eff_free_mb
                if cfg.runtime.vram_budget_mb > 0:
                    eff_for_embed = (
                        min(eff_for_embed, cfg.runtime.vram_budget_mb)
                        if eff_for_embed is not None
                        else cfg.runtime.vram_budget_mb
                    )
            emb_ngl = compute_embed_ngl(
                profile=eff_profile,
                backend=backend,
                free_mb_after_rerank=eff_for_embed,
                vram_reserve_mb=cfg.runtime.vram_reserve_mb,
            )
        emb_args = [str(emb_ngl) if a == "{EMBED_NGL}" else a for a in emb_spec["args"]]
        with (
            (log_dir / "embed_stdout.log").open("wb") as out_e,
            (log_dir / "embed_stderr.log").open("wb") as err_e,
        ):
            eproc = subprocess.Popen(
                [llama_bin, *emb_args],
                stdout=out_e,
                stderr=err_e,
                creationflags=creation_flags,
            )
        (log_dir / "embed.pid").write_text(str(eproc.pid), encoding="ascii")
        if not _wait_health(eff_emb_port, host=host):
            raise RuntimeError(
                f"Embedder 未在 45s 内就绪，详见 {log_dir / 'embed_stderr.log'}"
            )
        started["embed"] = {"pid": eproc.pid, "port": eff_emb_port, "ngl": emb_ngl}

    small_rrk_path = _pick_small_reranker(mdir)
    balanced_embed_first = (
        eff_profile == "balanced"
        and backend != "cpu"
        and "embed" in specs
        and "rerank" in specs
        and small_rrk_path.exists()
        and Path(specs["rerank"]["model"]) == small_rrk_path
    )

    if balanced_embed_first:
        _launch_embed(specs["embed"], probe_after_rerank=False)
        post_embed_free_mb = _probe_post_start_free_vram_mb(
            llama_bin,
            devices_info,
            backend,
            device,
            prev_free_mb=eff_free_mb,
            est_used_mb=EMBED_4B_EST_VRAM_MB,
            vram_budget_mb=cfg.runtime.vram_budget_mb,
        )
        rrk_ngl = compute_small_rerank_ngl(
            backend=backend,
            free_mb_after_embed=post_embed_free_mb,
            min_full_gpu_mb=SMALL_RERANK_MIN_GPU_FREE_MB,
            vram_reserve_mb=cfg.runtime.vram_reserve_mb,
        )
        rrk_specs = build_sidecar_specs(
            models_dir=mdir,
            profile=eff_profile,
            backend=backend,
            device=device,
            embed_port=eff_emb_port,
            rerank_port=eff_rrk_port,
            threads=eff_threads,
            embed_model_override=str(emb_override) if emb_override.exists() else None,
            rerank_model_override=str(rrk_override) if rrk_override.exists() else None,
            has_gpu_devices=bool(devices_info),
            capabilities=caps,
            host=host,
            small_rerank_ngl=rrk_ngl,
        )
        _launch_rerank(
            rrk_specs["rerank"],
            extra_meta={"post_embed_free_vram_mb": post_embed_free_mb},
        )
    else:
        if "rerank" in specs:
            _launch_rerank(specs["rerank"])
        if "embed" in specs:
            _launch_embed(specs["embed"], probe_after_rerank=True)
    return started


def cmd_status(
    embed_port: int | None = None,
    rerank_port: int | None = None,
    *,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    ic = _import_inference_config()
    cfg = ic.load_inference_config(repo_root or resolve_repo_root())
    emb_base = (
        f"http://{cfg.runtime.host}:{embed_port}"
        if embed_port is not None
        else cfg.embedder.base_url
    )
    rrk_base = (
        f"http://{cfg.runtime.host}:{rerank_port}"
        if rerank_port is not None
        else cfg.reranker.base_url
    )
    return {
        "embed": _probe_endpoint_health(emb_base, api_key=cfg.embedder.api_key),
        "rerank": _probe_endpoint_health(rrk_base, api_key=cfg.reranker.api_key),
    }


def cmd_doctor(repo_root: Path) -> dict[str, Any]:
    ic = _import_inference_config()
    cfg = ic.load_inference_config(repo_root)
    llama_bin = find_llama_server(
        repo_root=repo_root, config_path_hint=cfg.runtime.llama_server_path
    )
    dev_out = ""
    caps: dict[str, Any] = {}
    if llama_bin:
        with contextlib.suppress(Exception):
            dev_out = subprocess.check_output([llama_bin, "--list-devices"], text=True, timeout=8)
        caps = probe_llama_server_capabilities(llama_bin)
    devices_info = parse_devices_info(dev_out)
    backend, dev = select_backend_from_devices(
        system_name=platform.system(),
        machine=platform.machine(),
        devices_output=dev_out,
    )
    eff_free, nv_free = _resolve_effective_free_vram_mb(devices_info, backend, dev)
    runtime_env = detect_runtime_environment(vram_free_mb=eff_free)
    mdir = repo_root / "models" / "gguf"
    auto_prof, advisory = resolve_auto_profile(
        requested_profile="auto",
        backend=backend,
        models_dir=mdir,
        eff_free_vram_mb=eff_free,
        vram_budget_mb=cfg.runtime.vram_budget_mb,
    )
    return {
        "os": runtime_env["os"],
        "machine": runtime_env["machine"],
        "repo_root": str(repo_root),
        "config_source": str(cfg.source_path) if cfg.source_path else None,
        "is_remote_mode": cfg.is_remote_mode,
        "runtime_env": runtime_env,
        "recommended_profile": auto_prof,
        "advisory": advisory,
        "recommended_threads": runtime_env["recommended_threads"],
        "llama_server": llama_bin,
        "capabilities": caps,
        "recommended_backend": backend,
        "recommended_device": dev,
        "effective_free_vram_mb": eff_free,
        "nvidia_free_mb": nv_free,
        "models_present": {
            f: (mdir / f).exists()
            for f in (
                "Qwen3-Embedding-4B-Q4_K_M.gguf",
                "Qwen3-Reranker-4B.Q4_K_M.gguf",
                "Qwen3-Reranker-0.6B-Q4_K_M.gguf",
                "Qwen3-Reranker-0.6B-Q8_0.gguf",
            )
        },
        "devices_parsed": devices_info,
        "devices_raw": [ln.strip() for ln in dev_out.splitlines() if ln.strip()],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="跨平台 llama-server 边车管理器")
    sub = parser.add_subparsers(dest="action", required=True)

    p_start = sub.add_parser("start", help="启动边车服务")
    p_start.add_argument("--profile", default=None, choices=list(VALID_PROFILES))
    p_start.add_argument("--backend", default=None)
    p_start.add_argument("--device", default=None)
    p_start.add_argument("--embed-port", type=int, default=None)
    p_start.add_argument("--rerank-port", type=int, default=None)
    p_start.add_argument("--threads", type=int, default=None)
    p_start.add_argument("--models-dir", type=Path, default=None)

    sub.add_parser("stop", help="停止边车服务并释放显存")

    p_stat = sub.add_parser("status", help="探测边车健康状态")
    p_stat.add_argument("--embed-port", type=int, default=None)
    p_stat.add_argument("--rerank-port", type=int, default=None)

    sub.add_parser("doctor", help="诊断系统环境、GPU/ARM64后端与GGUF模型文件")

    args = parser.parse_args()
    repo_root = resolve_repo_root()
    log_dir = repo_root / "data" / "derived" / "sidecar_logs"

    if args.action == "start":
        res = cmd_start(
            repo_root=repo_root,
            profile=args.profile,
            backend_override=args.backend,
            device_override=args.device,
            embed_port=args.embed_port,
            rerank_port=args.rerank_port,
            models_dir=args.models_dir,
            threads=args.threads,
        )
    elif args.action == "stop":
        res = cmd_stop(log_dir)
    elif args.action == "status":
        res = cmd_status(args.embed_port, args.rerank_port, repo_root=repo_root)
    else:
        res = cmd_doctor(repo_root)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
