"""WO-13 Phase B：ElmoLibrary 审签媒体解耦入库、完整性校验与独立打包 CLI。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from gfl_compiler.media_packager import (
    export_media_pack,
    ingest_elmo_media,
    verify_media_pack,
)

DEFAULT_CARTRIDGE_DIR = Path(__file__).resolve().parents[2] / "cartridges" / "official_canon"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ElmoLibrary 媒体解耦入库与包管理工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ing = sub.add_parser("ingest", help="按审签清单执行去重、内容寻址落盘与双轨锚点写库")
    p_ing.add_argument(
        "--elmo-root",
        type=Path,
        required=True,
        help="本地只读 ElmoLibrary 根目录路径",
    )
    p_ing.add_argument("--cartridge-dir", type=Path, default=DEFAULT_CARTRIDGE_DIR)
    p_ing.add_argument(
        "--index-p1",
        type=Path,
        default=None,
        help="显式指定 index_p1.db 路径（默认自动识别 index_p1.db 或 derived/index_p1.db）",
    )
    p_ing.add_argument("--skip-p1-facets", action="store_true")
    p_ing.add_argument("--no-copy", action="store_true", help="仅写库与生成清单，不复制媒体文件")

    p_ver = sub.add_parser("verify-media", help="校验可选媒体包文件完整性与缺失统计")
    p_ver.add_argument("--cartridge-dir", type=Path, default=DEFAULT_CARTRIDGE_DIR)
    p_ver.add_argument("--quick", action="store_true", help="仅核对存在性与字节大小，跳过 SHA-256")

    p_exp = sub.add_parser("export-media-pack", help="打包可独立分发的媒体包 (.tar.zst / .zip)")
    p_exp.add_argument("--cartridge-dir", type=Path, default=DEFAULT_CARTRIDGE_DIR)
    p_exp.add_argument("--output", type=Path, required=True)
    p_exp.add_argument("--format", choices=["tar.zst", "zip"], default="tar.zst")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.command == "ingest":
        res = ingest_elmo_media(
            elmo_root=args.elmo_root,
            cartridge_dir=args.cartridge_dir,
            update_p1_facets=not args.skip_p1_facets,
            copy_files=not args.no_copy,
            index_p1_path=args.index_p1,
        )
    elif args.command == "verify-media":
        res = verify_media_pack(args.cartridge_dir, check_hash=not args.quick)
    elif args.command == "export-media-pack":
        res = export_media_pack(args.cartridge_dir, args.output, fmt=args.format)
    else:
        raise ValueError(f"Unknown command: {args.command}")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
