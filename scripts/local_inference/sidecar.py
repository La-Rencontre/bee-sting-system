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
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

VALID_PROFILES = (
    "full",
    "balanced",
    "remote-sidecar",
    "embed-only",
    "cpu",
)


def resolve_repo_root() -> Path:
    env_root = os.environ.get("GFL_PROJECT_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


def _detect_mem_total_mb() -> int | None:
    """尽最大努力探测系统物理总内存（MiB），不依赖第三方库。"""
    try:
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    return kb // 1024
    except Exception:
        pass
    if platform.system() == "Windows":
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

    return {
        "os": sys_name,
        "machine": mach,
        "is_arm64": is_arm64,
        "cpu_count": cores,
        "mem_total_mb": mem_mb,
        "recommended_threads": rec_threads,
        "recommended_profile": rec_profile,
    }


def find_llama_server(env: Mapping[str, str] | None = None) -> str | None:
    """桌面三端自动定位 llama-server 可执行文件。"""
    environ = os.environ if env is None else env
    env_bin = str(environ.get("GFL_LLAMA_SERVER") or "").strip()
    if env_bin and Path(env_bin).exists():
        return str(Path(env_bin).resolve())

    which_bin = shutil.which("llama-server")
    if which_bin:
        return which_bin

    sys_name = platform.system()
    if sys_name == "Windows":
        local_app = str(environ.get("LOCALAPPDATA") or "")
        if local_app:
            winget_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
            if winget_root.exists():
                for cand in winget_root.rglob("llama-server.exe"):
                    return str(cand)
        for p in (Path("tools/llama-cpp-cuda/llama-server.exe"),):
            if p.exists():
                return str(p.resolve())
    elif sys_name == "Darwin":
        for p in (
            Path("/opt/homebrew/bin/llama-server"),
            Path("/usr/local/bin/llama-server"),
        ):
            if p.exists():
                return str(p)
    else:
        for p in (
            Path("/usr/local/bin/llama-server"),
            Path("/usr/bin/llama-server"),
            Path.home() / ".local" / "bin" / "llama-server",
        ):
            if p.exists():
                return str(p)
    return None


def select_backend_from_devices(
    *,
    system_name: str,
    machine: str,
    devices_output: str,
) -> tuple[str, str | None]:
    """根据平台与 `llama-server --list-devices` 输出纯函数确定最优推理后端与设备名。"""
    lines = [ln.strip() for ln in devices_output.splitlines() if ln.strip()]

    if system_name == "Darwin":
        for ln in lines:
            if "metal" in ln.lower() or "apple" in ln.lower():
                dev_id = ln.split(":", 1)[0].strip()
                return ("metal", dev_id)
        if machine.lower() in {"arm64", "aarch64"}:
            return ("metal", None)
        return ("cpu", None)

    cuda_lines = [ln for ln in lines if re.match(r"^CUDA\d+\s*:", ln, re.IGNORECASE)]
    if cuda_lines:
        return ("cuda", cuda_lines[0].split(":", 1)[0].strip())

    rocm_lines = [ln for ln in lines if re.match(r"^(?:ROCm|HIP)\d+\s*:", ln, re.IGNORECASE)]
    if rocm_lines:
        return ("rocm", rocm_lines[0].split(":", 1)[0].strip())

    vk_lines = [ln for ln in lines if re.match(r"^Vulkan\d+\s*:", ln, re.IGNORECASE)]
    if vk_lines:
        discrete = [
            ln
            for ln in vk_lines
            if any(k in ln.lower() for k in ("nvidia", "rtx", "geforce", "radeon rx", "arc "))
        ]
        chosen = discrete[0] if discrete else vk_lines[0]
        return ("vulkan", chosen.split(":", 1)[0].strip())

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


def compute_embed_ngl(
    *,
    profile: str,
    backend: str,
    free_mb_after_rerank: int | None,
) -> int:
    """计算 Embedder GPU 层数：双 4B 全层优先 -ngl 99，CPU/remote 模式为 0 层。"""
    if backend == "cpu" or profile in {"cpu", "remote-sidecar"}:
        return 0
    if profile == "embed-only":
        return 99
    if free_mb_after_rerank is None:
        return 99
    if free_mb_after_rerank >= 2200:
        return 99
    return max(8, min(36, int((free_mb_after_rerank - 320) / 62)))


def _pick_small_reranker(models_dir: Path) -> Path:
    q4 = models_dir / "Qwen3-Reranker-0.6B-Q4_K_M.gguf"
    q8 = models_dir / "Qwen3-Reranker-0.6B-Q8_0.gguf"
    if q4.exists():
        return q4
    if q8.exists():
        return q8
    return q4


def _validate_no_06b_embedding(embed_model_hint: str) -> None:
    low = embed_model_hint.lower()
    if "0.6b" in low or "0_6b" in low or "0.6-b" in low:
        raise ValueError(
            "绝对红线拦截：严禁使用 Qwen3-Embedding-0.6B 查询由 Qwen3-Embedding-4B 构建的 "
            "vectors.lance 向量库！0.6B 模型仅限用于纯文本 Reranker。"
        )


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
    env: Mapping[str, str] | None = None,
    has_gpu_devices: bool = False,
) -> dict[str, dict[str, Any]]:
    """构建 Reranker/Embedder 启动参数清单（含 balanced 低显存与 0.6B 防护）。"""
    if profile not in VALID_PROFILES:
        raise ValueError(f"不支持的 profile={profile}，可选: {VALID_PROFILES}")

    environ = os.environ if env is None else env
    emb_override_str = str(
        embed_model_override
        if embed_model_override is not None
        else environ.get("GFL_EMBED_MODEL", "")
    ).strip()
    if emb_override_str:
        _validate_no_06b_embedding(emb_override_str)

    if profile == "remote-sidecar":
        return {}

    emb_4b = (
        Path(emb_override_str)
        if emb_override_str
        else (models_dir / "Qwen3-Embedding-4B-Q4_K_M.gguf")
    )
    _validate_no_06b_embedding(str(emb_4b))
    rrk_4b = models_dir / "Qwen3-Reranker-4B.Q4_K_M.gguf"
    rrk_06b = _pick_small_reranker(models_dir)

    ngl_default = 0 if (backend == "cpu" or profile == "cpu") else 99
    dev_flags = ["--device", device] if (device and backend not in {"cpu", "metal"}) else []
    cpu_none_flags = ["--device", "none"] if has_gpu_devices else []
    ctx_str = "1024"
    thread_flags = ["-t", str(threads)] if (threads and threads > 0) else []

    specs: dict[str, dict[str, Any]] = {}
    if profile != "embed-only":
        use_small_rrk = profile == "balanced" and rrk_06b.exists()
        rrk_model = rrk_06b if use_small_rrk else rrk_4b
        # 0.6B Reranker 在 CPU 上零显存占用，让 balanced 档位守住 <=3.0 GB 显存
        rrk_on_cpu = (profile == "balanced" and use_small_rrk) or ngl_default == 0
        rrk_ngl = 0 if rrk_on_cpu else ngl_default
        rrk_dev = (
            cpu_none_flags
            if (rrk_on_cpu and has_gpu_devices)
            else ([] if rrk_on_cpu else dev_flags)
        )
        rrk_ctx = "512" if rrk_on_cpu else ("1024" if profile == "full" else ctx_str)
        rrk_batch = "256" if rrk_on_cpu else ("512" if profile == "full" else "1024")
        rrk_np = "2" if (profile == "full" and not rrk_on_cpu) else "1"
        rrk_threads = thread_flags if thread_flags else (["-t", "8"] if rrk_on_cpu else [])

        rrk_args = [
            "-m",
            str(rrk_model),
            "--host",
            "127.0.0.1",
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
            "--cache-ram",
            "256",
        ]
        if not rrk_on_cpu:
            rrk_args.extend(["--flash-attn", "on", "-ctk", "q8_0", "-ctv", "q8_0"])
        specs["rerank"] = {
            "model": rrk_model,
            "port": rerank_port,
            "ngl": rrk_ngl,
            "args": rrk_args,
        }

    emb_args = [
        "-m",
        str(emb_4b),
        "--host",
        "127.0.0.1",
        "--port",
        str(embed_port),
        *dev_flags,
        "-ngl",
        "{EMBED_NGL}",
        *thread_flags,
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
        "--flash-attn",
        "on",
        "-ctk",
        "q8_0",
        "-ctv",
        "q8_0",
    ]
    specs["embed"] = {
        "model": emb_4b,
        "port": embed_port,
        "ngl": ngl_default,
        "args": emb_args,
    }
    return specs


def _wait_health(port: int, timeout_sec: float = 45.0) -> bool:
    url = f"http://127.0.0.1:{port}/health"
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


def _stop_pid_file(pid_file: Path) -> bool:
    if not pid_file.exists():
        return False
    raw = pid_file.read_text(encoding="utf-8", errors="ignore").strip()
    pid_file.unlink(missing_ok=True)
    if not raw.isdigit():
        return False
    pid = int(raw)
    if platform.system() == "Windows":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
            time.sleep(0.5)
            os.kill(pid, signal.SIGKILL)
    return True


def cmd_stop(log_dir: Path) -> dict[str, Any]:
    stopped = {name: _stop_pid_file(log_dir / f"{name}.pid") for name in ("rerank", "embed")}
    if platform.system() == "Windows":
        subprocess.run(
            ["taskkill", "/F", "/IM", "llama-server.exe"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    return {"status": "stopped", "pid_files": stopped}


def cmd_start(
    *,
    repo_root: Path,
    profile: str,
    backend_override: str,
    device_override: str,
    embed_port: int,
    rerank_port: int,
    models_dir: Path | None,
    threads: int | None = None,
) -> dict[str, Any]:
    if profile == "remote-sidecar":
        emb_base = os.environ.get("GFL_EMBED_API_BASE", "").strip()
        rrk_base = os.environ.get("GFL_RERANK_API_BASE", "").strip()
        emb_model = os.environ.get("GFL_EMBED_MODEL", "Qwen/Qwen3-Embedding-4B").strip()
        _validate_no_06b_embedding(emb_model)
        if not emb_base and not rrk_base:
            raise ValueError(
                "remote-sidecar 模式要求至少配置 GFL_EMBED_API_BASE 或 GFL_RERANK_API_BASE"
            )
        return {
            "status": "remote-sidecar",
            "profile": profile,
            "embed_api_base": emb_base or None,
            "rerank_api_base": rrk_base or None,
            "embed_model": emb_model,
        }

    llama_bin = find_llama_server()
    if not llama_bin:
        raise FileNotFoundError("未找到 llama-server 可执行文件，请运行 sidecar.py doctor 诊断")

    log_dir = repo_root / "data" / "derived" / "sidecar_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    cmd_stop(log_dir)

    eff_threads = threads

    dev_out = ""
    with contextlib.suppress(Exception):
        dev_out = subprocess.check_output([llama_bin, "--list-devices"], text=True, timeout=8)
    if backend_override == "auto":
        backend, auto_dev = select_backend_from_devices(
            system_name=platform.system(),
            machine=platform.machine(),
            devices_output=dev_out,
        )
        device = auto_dev if device_override == "auto" else device_override
    else:
        backend = backend_override
        device = None if device_override == "auto" else device_override

    mdir = models_dir or (repo_root / "models" / "gguf")
    specs = build_sidecar_specs(
        models_dir=mdir,
        profile=profile,
        backend=backend,
        device=device,
        embed_port=embed_port,
        rerank_port=rerank_port,
        threads=eff_threads,
        has_gpu_devices=bool(re.search(r"^\s*(?:CUDA|ROCm|HIP|Vulkan)\d+\s*:", dev_out, re.M)),
    )

    started: dict[str, Any] = {
        "backend": backend,
        "device": device,
        "profile": profile,
    }
    creation_flags = subprocess.CREATE_NO_WINDOW if platform.system() == "Windows" else 0

    if "rerank" in specs:
        rrk_spec = specs["rerank"]
        if not Path(rrk_spec["model"]).exists():
            raise FileNotFoundError(f"缺少 Reranker 模型: {rrk_spec['model']}")
        out_f = (log_dir / "rerank_stdout.log").open("wb")
        err_f = (log_dir / "rerank_stderr.log").open("wb")
        proc = subprocess.Popen(
            [llama_bin, *rrk_spec["args"]],
            stdout=out_f,
            stderr=err_f,
            creationflags=creation_flags,
        )
        (log_dir / "rerank.pid").write_text(str(proc.pid), encoding="ascii")
        if not _wait_health(rerank_port):
            raise RuntimeError(f"Reranker 未在 45s 内就绪，详见 {log_dir / 'rerank_stderr.log'}")
        started["rerank"] = {"pid": proc.pid, "port": rerank_port, "ngl": rrk_spec["ngl"]}

    if "embed" in specs:
        emb_spec = specs["embed"]
        if not Path(emb_spec["model"]).exists():
            raise FileNotFoundError(f"缺少 Embedding 模型: {emb_spec['model']}")
        free_mb = query_nvidia_free_mb()
        emb_ngl = compute_embed_ngl(profile=profile, backend=backend, free_mb_after_rerank=free_mb)
        emb_args = [str(emb_ngl) if a == "{EMBED_NGL}" else a for a in emb_spec["args"]]
        out_e = (log_dir / "embed_stdout.log").open("wb")
        err_e = (log_dir / "embed_stderr.log").open("wb")
        eproc = subprocess.Popen(
            [llama_bin, *emb_args],
            stdout=out_e,
            stderr=err_e,
            creationflags=creation_flags,
        )
        (log_dir / "embed.pid").write_text(str(eproc.pid), encoding="ascii")
        if not _wait_health(embed_port):
            raise RuntimeError(f"Embedder 未在 45s 内就绪，详见 {log_dir / 'embed_stderr.log'}")
        started["embed"] = {"pid": eproc.pid, "port": embed_port, "ngl": emb_ngl}
    return started


def cmd_status(embed_port: int, rerank_port: int) -> dict[str, Any]:
    out: dict[str, Any] = {}
    with httpx.Client(timeout=1.5, trust_env=False) as client:
        for name, port in (("embed", embed_port), ("rerank", rerank_port)):
            try:
                r = client.get(f"http://127.0.0.1:{port}/health")
                out[name] = {"port": port, "healthy": r.status_code == 200, "body": r.json()}
            except Exception as exc:
                out[name] = {"port": port, "healthy": False, "error": type(exc).__name__}
    return out


def cmd_doctor(repo_root: Path) -> dict[str, Any]:
    llama_bin = find_llama_server()
    dev_out = ""
    if llama_bin:
        with contextlib.suppress(Exception):
            dev_out = subprocess.check_output([llama_bin, "--list-devices"], text=True, timeout=8)
    runtime_env = detect_runtime_environment()
    backend, dev = select_backend_from_devices(
        system_name=runtime_env["os"],
        machine=runtime_env["machine"],
        devices_output=dev_out,
    )
    mdir = repo_root / "models" / "gguf"
    return {
        "os": runtime_env["os"],
        "machine": runtime_env["machine"],
        "repo_root": str(repo_root),
        "runtime_env": runtime_env,
        "recommended_profile": runtime_env["recommended_profile"],
        "recommended_threads": runtime_env["recommended_threads"],
        "llama_server": llama_bin,
        "recommended_backend": backend,
        "recommended_device": dev,
        "nvidia_free_mb": query_nvidia_free_mb(),
        "models_present": {
            f: (mdir / f).exists()
            for f in (
                "Qwen3-Embedding-4B-Q4_K_M.gguf",
                "Qwen3-Reranker-4B.Q4_K_M.gguf",
                "Qwen3-Reranker-0.6B-Q4_K_M.gguf",
                "Qwen3-Reranker-0.6B-Q8_0.gguf",
            )
        },
        "devices_raw": [ln.strip() for ln in dev_out.splitlines() if ln.strip()],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="跨平台 llama-server 边车管理器")
    sub = parser.add_subparsers(dest="action", required=True)

    p_start = sub.add_parser("start", help="启动边车服务")
    p_start.add_argument("--profile", default="full", choices=list(VALID_PROFILES))
    p_start.add_argument("--backend", default="auto")
    p_start.add_argument("--device", default="auto")
    p_start.add_argument("--embed-port", type=int, default=18081)
    p_start.add_argument("--rerank-port", type=int, default=18082)
    p_start.add_argument("--threads", type=int, default=None)
    p_start.add_argument("--models-dir", type=Path, default=None)

    sub.add_parser("stop", help="停止边车服务并释放显存")

    p_stat = sub.add_parser("status", help="探测边车健康状态")
    p_stat.add_argument("--embed-port", type=int, default=18081)
    p_stat.add_argument("--rerank-port", type=int, default=18082)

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
        res = cmd_status(args.embed_port, args.rerank_port)
    else:
        res = cmd_doctor(repo_root)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
