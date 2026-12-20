"""跨平台一键部署与体检脚本（支持 uv sync 前通过 --no-project --with 独立运行）。

示例：
    uv run --no-project --with zstandard python scripts/bootstrap.py data
    uv run --no-project --with huggingface_hub python scripts/bootstrap.py models --mirror
    uv run --no-project python scripts/bootstrap.py deps
    uv run python scripts/bootstrap.py doctor
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RELEASE_REPO = "La-Rencontre/bee-sting-system"
DEFAULT_USER_AGENT = "bee-sting-system-bootstrap/1.0"

CORE_ASSET_NAME = "official_canon_core.tar.zst"
MEDIA_ASSET_NAME = "official_canon_media.tar.zst"
SUMS_ASSET_NAME = "SHA256SUMS.txt"

MODEL_SPECS: list[dict[str, str]] = [
    {
        "name": "Qwen3-Embedding-4B (1024-dim MRL)",
        "repo_id": "Qwen/Qwen3-Embedding-4B-GGUF",
        "hf_filename": "Qwen3-Embedding-4B-Q4_K_M.gguf",
        "filename": "Qwen3-Embedding-4B-Q4_K_M.gguf",
    },
    {
        "name": "Qwen3-Reranker-4B",
        "repo_id": "mradermacher/Qwen3-Reranker-4B-GGUF",
        "hf_filename": "Qwen3-Reranker-4B.Q4_K_M.gguf",
        "filename": "Qwen3-Reranker-4B.Q4_K_M.gguf",
    },
]

BALANCED_MODEL_SPECS: list[dict[str, str]] = [
    {
        "name": "Qwen3-Embedding-4B (1024-dim MRL)",
        "repo_id": "Qwen/Qwen3-Embedding-4B-GGUF",
        "hf_filename": "Qwen3-Embedding-4B-Q4_K_M.gguf",
        "filename": "Qwen3-Embedding-4B-Q4_K_M.gguf",
    },
    {
        "name": "Qwen3-Reranker-0.6B (balanced / low-VRAM)",
        "repo_id": "mradermacher/Qwen3-Reranker-0.6B-GGUF",
        "hf_filename": "Qwen3-Reranker-0.6B.Q4_K_M.gguf",
        "filename": "Qwen3-Reranker-0.6B-Q4_K_M.gguf",
    },
]


def _load_inference_config_mod() -> Any | None:
    try:
        from gfl_engine import inference_config

        return inference_config
    except ImportError:
        eng_src = REPO_ROOT / "packages" / "engine" / "src"
        if eng_src.is_dir():
            if str(eng_src) not in sys.path:
                sys.path.insert(0, str(eng_src))
            try:
                from gfl_engine import inference_config

                return inference_config
            except ImportError:
                return None
    return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_sha256sums(text: str) -> dict[str, str]:
    """解析标准 SHA256SUMS.txt 文本为 {filename: sha256_hex}。"""
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            digest = parts[0].strip().lower()
            fname = parts[-1].lstrip("*").strip()
            if len(digest) == 64:
                result[fname] = digest
    return result


def verify_sha256(path: Path, expected_hex: str) -> bool:
    """校验文件 SHA-256 是否与预期一致。"""
    if not path.is_file():
        return False
    return _sha256_file(path).lower() == expected_hex.strip().lower()


def _validate_tar_member_safe(member: tarfile.TarInfo, dest_dir: Path) -> None:
    """校验 tar 条目路径与链接目标，严防路径穿越。"""
    if member.name.startswith(("/", "\\")) or ".." in Path(member.name).parts:
        raise ValueError(f"检测到不安全归档路径: {member.name}")
    dest_resolved = dest_dir.resolve()
    target_resolved = (dest_resolved / member.name).resolve()
    if target_resolved != dest_resolved and dest_resolved not in target_resolved.parents:
        raise ValueError(f"归档条目越界目标目录: {member.name}")
    if member.issym() or member.islnk():
        link_target = (target_resolved.parent / member.linkname).resolve()
        if link_target != dest_resolved and dest_resolved not in link_target.parents:
            raise ValueError(f"检测到越界符号/硬链接: {member.name} -> {member.linkname}")


def safe_extract_tar_zst(archive_path: Path, dest_dir: Path) -> int:
    """流式解压 .tar.zst 至 dest_dir，逐条校验防路径穿越。"""
    import zstandard as zstd

    dest_dir.mkdir(parents=True, exist_ok=True)
    dctx = zstd.ZstdDecompressor()
    extracted = 0
    with (
        archive_path.open("rb") as raw_f,
        dctx.stream_reader(raw_f) as zf,
        tarfile.open(fileobj=zf, mode="r|") as tf,
    ):
        for member in tf:
            _validate_tar_member_safe(member, dest_dir)
            if hasattr(tarfile, "data_filter"):
                tf.extract(member, dest_dir, filter="data")
            else:
                tf.extract(member, dest_dir)
            extracted += 1
    return extracted


def apply_gh_proxy(url: str, gh_proxy: str | None) -> str:
    """按需拼接国内 GitHub 下载加速前缀。"""
    prefix = (gh_proxy or "").strip()
    if not prefix:
        return url
    return f"{prefix.rstrip('/')}/{url.lstrip('/')}"


def build_release_download_url(repo: str, tag: str, filename: str) -> str:
    """构造 GitHub Release 资产直链（不经过 api.github.com，规避未认证限流）。"""
    clean_repo = repo.strip().strip("/")
    clean_tag = tag.strip()
    clean_file = filename.strip().lstrip("/")
    if not clean_tag or clean_tag == "latest":
        return f"https://github.com/{clean_repo}/releases/latest/download/{clean_file}"
    return f"https://github.com/{clean_repo}/releases/download/{clean_tag}/{clean_file}"


def _build_http_request(url: str) -> urllib.request.Request:
    headers = {"User-Agent": DEFAULT_USER_AGENT}
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return urllib.request.Request(url, headers=headers)


def _fetch_text_stdlib(url: str, *, gh_proxy: str | None = None) -> str:
    final_url = apply_gh_proxy(url, gh_proxy)
    req = _build_http_request(final_url)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8")


def _download_with_progress(url: str, dest_path: Path, *, gh_proxy: str | None = None) -> None:
    final_url = apply_gh_proxy(url, gh_proxy)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
    print(f"[download] {final_url} -> {dest_path}")
    req = _build_http_request(final_url)
    with urllib.request.urlopen(req, timeout=60) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        written = 0
        with tmp_path.open("wb") as out:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                written += len(chunk)
                if total > 0:
                    pct = written * 100.0 / total
                    print(
                        f"\r  {written / 1024**2:.1f} / {total / 1024**2:.1f} MB ({pct:.1f}%)",
                        end="",
                        flush=True,
                    )
    if total > 0:
        print()
    tmp_path.replace(dest_path)


def cmd_data(args: argparse.Namespace) -> int:
    """通过 GitHub Release 直链下载并校验官方卡带压缩包，安全解压至 cartridges/。"""
    repo = (
        args.repo or os.environ.get("GFL_RELEASE_REPO", "") or DEFAULT_RELEASE_REPO
    ).strip()
    if not repo or "/" not in repo:
        print(
            "[error] 请通过 --repo <owner/repo> 或环境变量 GFL_RELEASE_REPO 指定 GitHub 仓库。",
            file=sys.stderr,
        )
        return 2

    tag = args.tag.strip()
    wanted = [CORE_ASSET_NAME]
    if not args.core_only:
        wanted.append(MEDIA_ASSET_NAME)

    sums_url = build_release_download_url(repo, tag, SUMS_ASSET_NAME)
    print(f"[release] 拉取校验清单: {apply_gh_proxy(sums_url, args.gh_proxy)}")
    sums: dict[str, str] = {}
    try:
        sums = parse_sha256sums(_fetch_text_stdlib(sums_url, gh_proxy=args.gh_proxy))
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            print(f"[error] 拉取 {SUMS_ASSET_NAME} 失败: HTTP {exc.code}", file=sys.stderr)
            return 1
        print(f"[warn] 未找到 {SUMS_ASSET_NAME} (HTTP 404)，将跳过 SHA-256 校验。")

    cartridges_dir = REPO_ROOT / "cartridges"
    dl_dir = cartridges_dir / "_downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)

    for name in wanted:
        archive_path = dl_dir / name
        expected = sums.get(name)
        if expected and verify_sha256(archive_path, expected):
            print(f"[skip] {name} 已存在且 SHA-256 校验通过。")
        else:
            asset_url = build_release_download_url(repo, tag, name)
            _download_with_progress(asset_url, archive_path, gh_proxy=args.gh_proxy)
            if expected and not verify_sha256(archive_path, expected):
                print(f"[error] {name} SHA-256 校验失败！", file=sys.stderr)
                return 1
        print(f"[extract] 正在解压 {name} -> {cartridges_dir}")
        count = safe_extract_tar_zst(archive_path, cartridges_dir)
        print(f"[ok] {name} 解压完成（{count} 个条目）。")

    print("[done] 静态数据已部署至 cartridges/official_canon/。")
    return 0


def get_model_specs_for_profile(profile: str) -> list[dict[str, str]]:
    if (profile or "full").strip().lower() == "balanced":
        return list(BALANCED_MODEL_SPECS)
    return list(MODEL_SPECS)


def cmd_models(args: argparse.Namespace) -> int:
    """下载 4B Embedding + Reranker (full 4B / balanced 0.6B) GGUF 模型权重至 models/gguf/。"""
    if args.hf_endpoint:
        os.environ["HF_ENDPOINT"] = args.hf_endpoint.strip()
    elif args.mirror:
        os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"

    profile = getattr(args, "profile", "full") or "full"
    specs = get_model_specs_for_profile(profile)
    models_dir = (REPO_ROOT / args.models_dir).resolve()
    models_dir.mkdir(parents=True, exist_ok=True)
    endpoint = os.environ.get("HF_ENDPOINT", "https://huggingface.co")
    print(f"[models] 档位={profile} | 目标目录: {models_dir} | HF_ENDPOINT={endpoint}")

    hf_download = None
    for spec in specs:
        target = models_dir / spec["filename"]
        hf_fname = spec.get("hf_filename") or spec["filename"]
        alt_target = models_dir / hf_fname
        if not args.force:
            if target.is_file() and target.stat().st_size > 0:
                size_gb = target.stat().st_size / 1024**3
                print(f"[skip] {spec['filename']} 已存在（{size_gb:.2f} GB）。")
                continue
            if alt_target.is_file() and alt_target.stat().st_size > 0:
                print(f"[skip] {hf_fname} 已存在，直接使用。")
                continue
        if hf_download is None:
            try:
                from huggingface_hub import hf_hub_download

                hf_download = hf_hub_download
            except ImportError:
                print(
                    "[error] 缺少 huggingface-hub，请运行："
                    "uv run --no-project --with huggingface_hub python scripts/bootstrap.py models",
                    file=sys.stderr,
                )
                return 1
        print(f"[download] {spec['repo_id']} / {hf_fname}")
        downloaded = Path(
            hf_download(
                repo_id=spec["repo_id"],
                filename=hf_fname,
                local_dir=str(models_dir),
                force_download=args.force,
            )
        )
        if hf_fname != spec["filename"] and downloaded.is_file() and not target.exists():
            shutil.copy2(downloaded, target)
        print(f"[ok] 已就绪: {target}")

    return 0


def find_llama_server_binary(repo_root: Path | None = None) -> str | None:
    """跨平台定位 llama-server 可执行文件（复用 gfl_engine.inference_config）。"""
    root = repo_root or REPO_ROOT
    ic = _load_inference_config_mod()
    if ic is not None:
        hint = None
        with contextlib.suppress(Exception):
            hint = ic.load_inference_config(root).runtime.llama_server_path
        return ic.find_llama_server(repo_root=root, config_path_hint=hint)

    env_bin = os.environ.get("GFL_LLAMA_SERVER", "").strip()
    if env_bin and Path(env_bin).exists():
        return str(Path(env_bin).resolve())
    found = shutil.which("llama-server")
    if found:
        return found
    sys_name = platform.system()
    if sys_name == "Windows":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            winget_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
            if winget_root.exists():
                for cand in winget_root.rglob("llama-server.exe"):
                    return str(cand)
    elif sys_name == "Darwin":
        for cand in (
            Path("/opt/homebrew/bin/llama-server"),
            Path("/usr/local/bin/llama-server"),
        ):
            if cand.is_file():
                return str(cand)
    else:
        for cand in (
            Path("/usr/local/bin/llama-server"),
            Path("/usr/bin/llama-server"),
            Path.home() / ".local" / "bin" / "llama-server",
        ):
            if cand.is_file():
                return str(cand)
    return None


def llama_install_hint() -> str:
    """返回当前操作系统的 llama.cpp 安装指引（含 NVIDIA CUDA 说明）。"""
    sys_name = platform.system()
    if sys_name == "Windows":
        return (
            "winget install ggml.llamacpp（NVIDIA GPU 请从 "
            "https://github.com/ggml-org/llama.cpp/releases 下载官方 CUDA 12.x 发行版，"
            "RTX 50 / Blackwell 请选 CUDA 12.8+）"
        )
    if sys_name == "Darwin":
        return "brew install llama.cpp  或前往 https://github.com/ggml-org/llama.cpp/releases"
    return (
        "使用发行版包管理器安装或前往 https://github.com/ggml-org/llama.cpp/releases 下载"
        "（NVIDIA GPU 请选 CUDA 12.x 发行版）"
    )


def cmd_deps(args: argparse.Namespace) -> int:
    """安装运行态 Python 依赖、Patchright 浏览器并检查运行态配置与 llama-server。"""
    with_compiler = bool(getattr(args, "with_compiler", False))
    sync_cmd = (
        ["uv", "sync", "--all-packages"]
        if with_compiler
        else ["uv", "sync", "--package", "gfl-mcp", "--extra", "full", "--extra", "browser"]
    )
    steps = [
        (sync_cmd, "同步 Workspace Python 依赖"),
        (
            ["uv", "run", "--no-sync", "patchright", "install", "chromium"],
            "安装 Patchright Chromium 内核",
        ),
    ]
    for cmd, desc in steps:
        print(f"[deps] {desc}: {' '.join(cmd)}")
        proc = subprocess.run(cmd, cwd=str(REPO_ROOT), check=False)
        if proc.returncode != 0:
            print(f"[error] 命令失败（退出码 {proc.returncode}）: {' '.join(cmd)}", file=sys.stderr)
            return proc.returncode

    if platform.system() == "Linux":
        print(
            "[info] 若在纯净 Linux / Docker 下启动 Chromium 缺少系统共享库，"
            "请运行: uv run --no-sync patchright install-deps chromium"
        )

    spaces_yaml = REPO_ROOT / "config" / "spaces.yaml"
    spaces_ex = REPO_ROOT / "config" / "spaces.example.yaml"
    if spaces_yaml.exists():
        print(f"[ok] 已配置 {spaces_yaml}")
    elif spaces_ex.exists():
        print("[info] 未检测到 config/spaces.yaml，引擎将自动回退使用 config/spaces.example.yaml。")
    else:
        print("[warn] 缺少 config/spaces.yaml 与 config/spaces.example.yaml！", file=sys.stderr)

    llama_bin = find_llama_server_binary()
    if llama_bin:
        print(f"[ok] 检测到 llama-server: {llama_bin}")
    else:
        print("[warn] 未检测到 llama-server，本地 4B 推理边车将无法启动。")
        print(f"       安装建议: {llama_install_hint()}")
    return 0


def _probe_http_health(url: str) -> bool:
    try:
        import httpx

        is_local = any(h in url for h in ("127.0.0.1", "localhost", "::1"))
        with httpx.Client(timeout=2.5, trust_env=not is_local) as client:
            r = client.get(url)
            return 200 <= r.status_code < 400
    except Exception:
        return False


def _probe_endpoint_status(base_url: str, *, api_key: str = "") -> bool:
    clean = (base_url or "").strip().rstrip("/")
    if not clean:
        return False
    root_url = clean[:-3] if clean.endswith("/v1") else clean
    if not api_key and any(h in root_url for h in ("127.0.0.1", "localhost", "::1")):
        return _probe_http_health(f"{root_url}/health")
    try:
        import httpx

        ic = _load_inference_config_mod()
        is_local = ic.is_local_url(root_url) if ic is not None else ("127.0.0.1" in root_url)
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        with httpx.Client(timeout=3.0, trust_env=not is_local) as client:
            for probe_url in (f"{root_url}/v1/models", f"{root_url}/health"):
                try:
                    r = client.get(probe_url, headers=headers)
                    if 200 <= r.status_code < 400:
                        return True
                except Exception:
                    continue
    except Exception:
        return False
    return False


def detect_cuda_mismatch(llama_bin: str | None) -> str:
    """检测 NVIDIA GPU 存在但当前 llama-server 无 CUDA 设备（例如 WinGet Vulkan 版）。"""
    if not llama_bin or not shutil.which("nvidia-smi"):
        return ""
    try:
        nv = subprocess.run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if nv.returncode != 0 or not nv.stdout.strip():
            return ""
        gpu_name = nv.stdout.strip().splitlines()[0].strip()
    except Exception:
        return ""

    try:
        dev = subprocess.run(
            [llama_bin, "--list-devices"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        dev_out = f"{dev.stdout}\n{dev.stderr}"
    except Exception:
        return ""

    if not re.search(r"^\s*CUDA\d+\s*:", dev_out, re.MULTILINE | re.IGNORECASE):
        return (
            f"检测到 NVIDIA GPU ({gpu_name})，但当前 llama-server 未启用 CUDA 后端"
            "（如 WinGet 默认安装了 Vulkan 版）。建议前往 "
            "https://github.com/ggml-org/llama.cpp/releases 下载官方 CUDA 12.x 发行版"
            "（RTX 50 / Blackwell 请选 CUDA 12.8+），并在 config/inference.local.yaml "
            "设置 runtime.llama_server_path 指向 CUDA 版可执行文件。"
        )
    return ""


def collect_doctor_report(repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    """收集启动前/启动后全量自检状态（供 CLI 与单测调用）。"""
    canon = repo_root / "cartridges" / "official_canon"
    core_ready = (canon / "ledger.db").is_file() and (canon / "index_p1.db").is_file()
    vectors_ready = (canon / "vectors.lance").is_dir()
    hippo_ready = (canon / "hipporag").is_dir()
    media_dir = canon / "media"
    media_ready = media_dir.is_dir() and any(media_dir.iterdir())

    mdir = repo_root / "models" / "gguf"
    models_status = {
        spec["filename"]: (mdir / spec["filename"]).is_file() for spec in MODEL_SPECS
    }
    models_06b = {
        fname: (mdir / fname).is_file()
        for fname in (
            "Qwen3-Reranker-0.6B-Q4_K_M.gguf",
            "Qwen3-Reranker-0.6B.Q4_K_M.gguf",
            "Qwen3-Reranker-0.6B-Q8_0.gguf",
        )
    }

    ic = _load_inference_config_mod()
    cfg = ic.load_inference_config(repo_root) if ic is not None else None
    llama_bin = find_llama_server_binary(repo_root)

    spaces_cfg = repo_root / "config" / "spaces.yaml"
    if not spaces_cfg.exists():
        spaces_cfg = repo_root / "config" / "spaces.example.yaml"

    patchright_ok = False
    with contextlib.suppress(Exception):
        from patchright.sync_api import sync_playwright

        with sync_playwright() as pw:
            exe = Path(pw.chromium.executable_path)
            patchright_ok = exe.is_file()

    emb_base = cfg.embedder.base_url if cfg else "http://127.0.0.1:18081/v1"
    rrk_base = cfg.reranker.base_url if cfg else "http://127.0.0.1:18082"
    emb_key = cfg.embedder.api_key if cfg else ""
    rrk_key = cfg.reranker.api_key if cfg else ""
    is_remote = bool(cfg and cfg.is_remote_mode)

    embed_up = _probe_endpoint_status(emb_base, api_key=emb_key)
    rerank_up = _probe_endpoint_status(rrk_base, api_key=rrk_key)
    cuda_mismatch = "" if is_remote else detect_cuda_mismatch(llama_bin)

    engine_ok = False
    drift_msg = ""
    engine_err = ""
    try:
        from gfl_engine import MultiSpaceEngine

        eng = MultiSpaceEngine(spaces_config_path=spaces_cfg, repo_root=repo_root)
        engine_ok = eng.p1 is not None
        drift_msg = eng.check_skeleton_drift()
    except Exception as exc:
        engine_err = str(exc)

    return {
        "core_cartridge_ready": core_ready,
        "vectors_ready": vectors_ready,
        "hipporag_ready": hippo_ready,
        "media_pack_ready": media_ready,
        "models_4b": models_status,
        "models_0_6b": models_06b,
        "llama_server": llama_bin,
        "cuda_mismatch_warning": cuda_mismatch,
        "inference_mode": "remote" if is_remote else "local",
        "embed_endpoint": emb_base,
        "rerank_endpoint": rrk_base,
        "embed_endpoint_up": embed_up,
        "rerank_endpoint_up": rerank_up,
        "patchright_chromium_ready": patchright_ok,
        "sidecar_18081_up": embed_up,
        "sidecar_18082_up": rerank_up,
        "engine_mounted": engine_ok,
        "skeleton_drift": drift_msg,
        "engine_error": engine_err,
    }


def cmd_doctor(args: argparse.Namespace) -> int:
    """执行运行环境、卡带、模型、浏览器、边车与引擎自检。"""
    rep = collect_doctor_report(REPO_ROOT)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        ok_all = rep["core_cartridge_ready"] and rep["engine_mounted"] and not rep["skeleton_drift"]
        return 0 if ok_all else 1

    def _tag(ok: bool, warn_only: bool = False) -> str:
        if ok:
            return "[OK]"
        return "[WARN]" if warn_only else "[MISS]"

    is_remote = rep.get("inference_mode") == "remote"
    llama_info = rep["llama_server"] or llama_install_hint()
    eng_suffix = f" ({rep['engine_error']})" if rep["engine_error"] else ""
    drift_suffix = f" ({rep['skeleton_drift']})" if rep["skeleton_drift"] else ""

    print("=== GFL Lore Assistant 环境体检 (doctor) ===")
    print(f"  {_tag(rep['core_cartridge_ready'])} 核心官方卡带 (ledger.db / index_p1.db)")
    print(f"  {_tag(rep['vectors_ready'])} 向量库 (vectors.lance)")
    print(f"  {_tag(rep['hipporag_ready'])} 图谱索引 (hipporag)")
    print(f"  {_tag(rep['media_pack_ready'], warn_only=True)} 可选媒体包 (official_canon/media)")
    if not is_remote:
        for fname, present in rep["models_4b"].items():
            warn_06b = "Reranker-4B" in fname and any(rep.get("models_0_6b", {}).values())
            print(f"  {_tag(present, warn_only=warn_06b)} 模型权重 models/gguf/{fname}")
        if any(rep.get("models_0_6b", {}).values()):
            print("  [OK] 已检测到轻量 0.6B Reranker 权重（支持 balanced 档）")
        print(f"  {_tag(bool(rep['llama_server']))} llama-server: {llama_info}")
        if rep.get("cuda_mismatch_warning"):
            print(f"  [WARN] {rep['cuda_mismatch_warning']}")
    else:
        print("  [OK] 当前为远程兼容 API 模式（跳过本地 llama-server 与 GGUF 检查）")
    print(f"  {_tag(rep['patchright_chromium_ready'])} Patchright Chromium 浏览器内核")
    print(
        f"  {_tag(rep['embed_endpoint_up'], warn_only=not is_remote)} "
        f"Embedder 端点连通性 ({rep['embed_endpoint']})"
    )
    print(
        f"  {_tag(rep['rerank_endpoint_up'], warn_only=not is_remote)} "
        f"Reranker 端点连通性 ({rep['rerank_endpoint']})"
    )
    print(f"  {_tag(rep['engine_mounted'])} MultiSpaceEngine 挂载{eng_suffix}")
    print(f"  {_tag(not rep['skeleton_drift'])} AGENTS.md 零漂移{drift_suffix}")
    ok_all = rep["core_cartridge_ready"] and rep["engine_mounted"] and not rep["skeleton_drift"]
    return 0 if ok_all else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="GFL Lore Assistant 跨平台一键部署与自检工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_data = sub.add_parser("data", help="从 GitHub Release 下载并解压官方卡带")
    p_data.add_argument("--repo", type=str, default=None, help="GitHub 仓库 <owner/repo>")
    p_data.add_argument("--tag", type=str, default="latest", help="Release Tag（默认 latest）")
    p_data.add_argument("--core-only", action="store_true", help="仅下载核心卡带，跳过媒体图片包")
    p_data.add_argument("--gh-proxy", type=str, default=None, help="可选 GitHub 下载加速前缀")

    p_models = sub.add_parser("models", help="下载 Embedding + Reranker GGUF 模型")
    p_models.add_argument(
        "--profile",
        type=str,
        default="full",
        choices=["full", "balanced"],
        help="模型档位：full（双 4B）或 balanced（4B Embed + 0.6B Rerank）",
    )
    p_models.add_argument("--mirror", action="store_true", help="启用 hf-mirror.com 国内镜像")
    p_models.add_argument("--hf-endpoint", type=str, default=None, help="自定义 HF_ENDPOINT 地址")
    p_models.add_argument(
        "--models-dir", type=Path, default=Path("models/gguf"), help="模型存放目录"
    )
    p_models.add_argument("--force", action="store_true", help="强制重新下载")

    p_deps = sub.add_parser("deps", help="安装 Python 依赖、Patchright 浏览器并检查 llama-server")
    p_deps.add_argument(
        "--with-compiler",
        action="store_true",
        help="同时同步离线编译包 gfl-compiler 重依赖（仅建库开发者需要）",
    )

    p_doc = sub.add_parser("doctor", help="检查卡带、模型、浏览器、边车与引擎就绪状态")
    p_doc.add_argument("--json", action="store_true", help="以 JSON 格式输出体检结果")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "data":
        return cmd_data(args)
    if args.command == "models":
        return cmd_models(args)
    if args.command == "deps":
        return cmd_deps(args)
    if args.command == "doctor":
        return cmd_doctor(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
