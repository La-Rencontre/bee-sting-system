"""阶段 2B-2 官方卡带一键双包发布入口：质检门禁 -> 双 .tar.zst -> SHA256SUMS -> 解压自检。"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from gfl_compiler.packager import package_official_canon_release

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="release_cartridge.py",
        description="官方静态卡带质检门禁与一键双包 (.tar.zst) 发布工具",
    )
    p.add_argument(
        "--cartridge-dir",
        type=Path,
        default=PROJECT_ROOT / "cartridges" / "official_canon",
        help="待打包卡带目录（可指向工作态组装目录或只读 official_canon）",
    )
    p.add_argument(
        "--out-dir",
        type=Path,
        default=PROJECT_ROOT / "release_out",
        help="Release 资产输出目录",
    )
    p.add_argument("--release-tag", default="latest")
    p.add_argument("--repo-slug", default="La-Rencontre/bee-sting-system")
    p.add_argument("--zstd-level", type=int, default=3)
    p.add_argument("--embed-url", type=str, default=None, help="可选：开启跨端向量对齐门禁")
    p.add_argument("--skip-preflight", action="store_true")
    p.add_argument("--check-skeleton", action="store_true", help="发版前校验 AGENTS.md 零漂移")
    p.add_argument(
        "--update-skeleton",
        action="store_true",
        help="发版前先依据 --cartridge-dir 重编 AGENTS.md",
    )
    p.add_argument("--no-verify-extract", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.update_skeleton:
        s_script = PROJECT_ROOT / "scripts" / "build_agents_skeleton.py"
        rc = subprocess.run(
            [sys.executable, str(s_script), "--cartridge-dir", str(args.cartridge_dir)],
            check=False,
        ).returncode
        if rc != 0:
            raise SystemExit(f"更新 AGENTS.md 失败 (rc={rc})")

    res = package_official_canon_release(
        cartridge_dir=args.cartridge_dir,
        out_dir=args.out_dir,
        repo_root=PROJECT_ROOT,
        release_tag=args.release_tag,
        repo_slug=args.repo_slug,
        zstd_level=args.zstd_level,
        run_preflight=not args.skip_preflight,
        embed_url=args.embed_url,
        check_skeleton=args.check_skeleton,
        verify_extract=not args.no_verify_extract,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
