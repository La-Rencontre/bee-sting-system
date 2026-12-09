"""跨平台一键部署与体检脚本（支持 uv sync 前通过 --no-project --with 独立运行）。

示例：
    uv run --no-project --with httpx --with zstandard python scripts/bootstrap.py data --repo O/R
    uv run --no-project --with huggingface-hub python scripts/bootstrap.py models --mirror
    uv run python scripts/bootstrap.py deps
    uv run python scripts/bootstrap.py doctor
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

CORE_ASSET_NAME = "official_canon_core.tar.zst"
MEDIA_ASSET_NAME = "official_canon_media.tar.zst"
SUMS_ASSET_NAME = "SHA256SUMS.txt"

MODEL_SPECS: list[dict[str, str]] = [
    {
        "name": "Qwen3-Embedding-4B (1024-dim MRL)",
        "repo_id": "Qwen/Qwen3-Embedding-4B-GGUF",
        "filename": "Qwen3-Embedding-4B-Q4_K_M.gguf",
    },
    {
        "name": "Qwen3-Reranker-4B",
        "repo_id": "mradermacher/Qwen3-Reranker-4B-GGUF",
        "filename": "Qwen3-Reranker-4B.Q4_K_M.gguf",
    },
]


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


def _download_with_progress(url: str, dest_path: Path, *, gh_proxy: str | None = None) -> None:
    import httpx

    final_url = apply_gh_proxy(url, gh_proxy)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
    print(f"[download] {final_url} -> {dest_path}")
    with (
        httpx.Client(follow_redirects=True, timeout=httpx.Timeout(60.0, connect=15.0)) as client,
        client.stream("GET", final_url) as resp,
    ):
        resp.raise_for_status()
        total = int(resp.headers.get("Content-Length") or 0)
        written = 0
        with tmp_path.open("wb") as out:
            for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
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
    """下载并校验官方卡带压缩包，安全解压至 cartridges/。"""
    import httpx

    repo = (args.repo or os.environ.get("GFL_RELEASE_REPO", "")).strip()
    if not repo or "/" not in repo:
        print(
            "[error] 请通过 --repo <owner/repo> 或环境变量 GFL_RELEASE_REPO 指定 GitHub 仓库。",
            file=sys.stderr,
        )
        return 2

    tag = args.tag.strip()
    api_url = (
        f"https://api.github.com/repos/{repo}/releases/latest"
        if tag == "latest"
        else f"https://api.github.com/repos/{repo}/releases/tags/{tag}"
    )
    print(f"[release] 查询 {api_url}")
    with httpx.Client(follow_redirects=True, timeout=30.0) as client:
        resp = client.get(api_url, headers={"Accept": "application/vnd.github+json"})
        resp.raise_for_status()
        release = resp.json()

    assets = {a["name"]: a["browser_download_url"] for a in release.get("assets") or []}
    wanted = [CORE_ASSET_NAME]
    if not args.core_only:
        wanted.append(MEDIA_ASSET_NAME)

    missing = [name for name in wanted if name not in assets]
    if missing:
        print(f"[error] Release 中缺少资产: {missing}", file=sys.stderr)
        return 1

    sums: dict[str, str] = {}
    if SUMS_ASSET_NAME in assets:
        sums_url = apply_gh_proxy(assets[SUMS_ASSET_NAME], args.gh_proxy)
        with httpx.Client(follow_redirects=True, timeout=30.0) as client:
            sresp = client.get(sums_url)
            sresp.raise_for_status()
            sums = parse_sha256sums(sresp.text)

    cartridges_dir = REPO_ROOT / "cartridges"
    dl_dir = cartridges_dir / "_downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)

    for name in wanted:
        archive_path = dl_dir / name
        expected = sums.get(name)
        if expected and verify_sha256(archive_path, expected):
            print(f"[skip] {name} 已存在且 SHA-256 校验通过。")
        else:
            _download_with_progress(assets[name], archive_path, gh_proxy=args.gh_proxy)
            if expected and not verify_sha256(archive_path, expected):
                print(f"[error] {name} SHA-256 校验失败！", file=sys.stderr)
                return 1
        print(f"[extract] 正在解压 {name} -> {cartridges_dir}")
        count = safe_extract_tar_zst(archive_path, cartridges_dir)
        print(f"[ok] {name} 解压完成（{count} 个条目）。")

    print("[done] 静态数据已部署至 cartridges/official_canon/。")
    return 0


def cmd_models(args: argparse.Namespace) -> int:
    """下载 4B Embedding + 4B Reranker GGUF 模型权重至 models/gguf/。"""
    if args.hf_endpoint:
        os.environ["HF_ENDPOINT"] = args.hf_endpoint.strip()
    elif args.mirror:
        os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"

    models_dir = (REPO_ROOT / args.models_dir).resolve()
    models_dir.mkdir(parents=True, exist_ok=True)
    endpoint = os.environ.get("HF_ENDPOINT", "https://huggingface.co")
    print(f"[models] 目标目录: {models_dir} | HF_ENDPOINT={endpoint}")

    hf_download = None
    for spec in MODEL_SPECS:
        target = models_dir / spec["filename"]
        if target.is_file() and target.stat().st_size > 0 and not args.force:
            print(f"[skip] {spec['filename']} 已存在（{target.stat().st_size / 1024**3:.2f} GB）。")
            continue
        if hf_download is None:
            try:
                from huggingface_hub import hf_hub_download

                hf_download = hf_hub_download
            except ImportError:
                print(
                    "[error] 缺少 huggingface-hub，请运行："
                    "uv run --no-project --with huggingface-hub python scripts/bootstrap.py models",
                    file=sys.stderr,
                )
                return 1
        print(f"[download] {spec['repo_id']} / {spec['filename']}")
        hf_download(
            repo_id=spec["repo_id"],
            filename=spec["filename"],
            local_dir=str(models_dir),
            force_download=args.force,
        )
        print(f"[ok] 已就绪: {target}")

    return 0


def find_llama_server_binary() -> str | None:
    """跨平台定位 llama-server 可执行文件。"""
    env_bin = os.environ.get("GFL_LLAMA_SERVER", "").strip()
    if env_bin and Path(env_bin).exists():
        return str(Path(env_bin).resolve())
    found = shutil.which("llama-server")
    if found:
        return found
    if platform.system() == "Windows":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            winget_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
            if winget_root.exists():
                for cand in winget_root.rglob("llama-server.exe"):
                    return str(cand)
    return None


def llama_install_hint() -> str:
    """返回当前操作系统的 llama.cpp 安装指引。"""
    sys_name = platform.system()
    if sys_name == "Windows":
        return "winget install ggerganov.llama.cpp  或前往 llama.cpp Releases"
    if sys_name == "Darwin":
        return "brew install llama.cpp  或前往 llama.cpp Releases"
    return "使用发行版包管理器安装或前往 https://github.com/ggml-org/llama.cpp/releases 下载"


def cmd_deps(args: argparse.Namespace) -> int:
    """安装 Python 依赖、Patchright 浏览器并检查运行态配置与 llama-server。"""
    _ = args
    steps = [
        (["uv", "sync", "--all-packages"], "同步 Workspace Python 依赖"),
        (["uv", "run", "patchright", "install", "chromium"], "安装 Patchright Chromium 内核"),
    ]
    for cmd, desc in steps:
        print(f"[deps] {desc}: {' '.join(cmd)}")
        proc = subprocess.run(cmd, cwd=str(REPO_ROOT), check=False)
        if proc.returncode != 0:
            print(f"[error] 命令失败（退出码 {proc.returncode}）: {' '.join(cmd)}", file=sys.stderr)
            return proc.returncode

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

        with httpx.Client(timeout=2.0, trust_env=False) as client:
            r = client.get(url)
            return r.status_code < 500
    except Exception:
        return False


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

    llama_bin = find_llama_server_binary()
    spaces_cfg = repo_root / "config" / "spaces.yaml"
    if not spaces_cfg.exists():
        spaces_cfg = repo_root / "config" / "spaces.example.yaml"

    patchright_ok = False
    with contextlib.suppress(Exception):
        from patchright.sync_api import sync_playwright

        with sync_playwright() as pw:
            exe = Path(pw.chromium.executable_path)
            patchright_ok = exe.is_file()

    embed_up = _probe_http_health("http://127.0.0.1:18081/health")
    rerank_up = _probe_http_health("http://127.0.0.1:18082/health")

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
        "llama_server": llama_bin,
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

    llama_info = rep["llama_server"] or llama_install_hint()
    eng_suffix = f" ({rep['engine_error']})" if rep["engine_error"] else ""
    drift_suffix = f" ({rep['skeleton_drift']})" if rep["skeleton_drift"] else ""

    print("=== GFL Lore Assistant 环境体检 (doctor) ===")
    print(f"  {_tag(rep['core_cartridge_ready'])} 核心官方卡带 (ledger.db / index_p1.db)")
    print(f"  {_tag(rep['vectors_ready'])} 向量库 (vectors.lance)")
    print(f"  {_tag(rep['hipporag_ready'])} 图谱索引 (hipporag)")
    print(f"  {_tag(rep['media_pack_ready'], warn_only=True)} 可选媒体包 (official_canon/media)")
    for fname, present in rep["models_4b"].items():
        print(f"  {_tag(present)} 模型权重 models/gguf/{fname}")
    print(f"  {_tag(bool(rep['llama_server']))} llama-server: {llama_info}")
    print(f"  {_tag(rep['patchright_chromium_ready'])} Patchright Chromium 浏览器内核")
    print(f"  {_tag(rep['sidecar_18081_up'], warn_only=True)} 18081 Embedder 边车连通性")
    print(f"  {_tag(rep['sidecar_18082_up'], warn_only=True)} 18082 Reranker 边车连通性")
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

    p_models = sub.add_parser("models", help="下载 4B Embedding + 4B Reranker GGUF 模型")
    p_models.add_argument("--mirror", action="store_true", help="启用 hf-mirror.com 国内镜像")
    p_models.add_argument("--hf-endpoint", type=str, default=None, help="自定义 HF_ENDPOINT 地址")
    p_models.add_argument(
        "--models-dir", type=Path, default=Path("models/gguf"), help="模型存放目录"
    )
    p_models.add_argument("--force", action="store_true", help="强制重新下载")

    sub.add_parser("deps", help="安装 Python 依赖、Patchright 浏览器并检查 llama-server")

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
