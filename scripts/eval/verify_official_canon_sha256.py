"""校验卡带文件 SHA-256（支持动态基线读写、manifest.json 校验与 SHA256SUMS.txt 校验）。"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASELINE_PATH = (
    REPO_ROOT / "data" / "derived" / "official_canon_sha256_baseline.json"
)
LEGACY_BASELINE_PATH = (
    REPO_ROOT / "data" / "derived" / "wo08_official_canon_sha256_baseline.json"
)
CANON_DIR = REPO_ROOT / "cartridges" / "official_canon"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def compute_tree_sha256(root: Path) -> dict[str, str]:
    digests: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.name.endswith(("-wal", "-shm")):
            digests[p.relative_to(root).as_posix()] = sha256_file(p)
    return digests


def verify_against_manifest(cartridge_dir: Path) -> dict[str, Any]:
    """依据卡带内 manifest.json 的 files 表逐一校验核心文件 SHA-256。"""
    mf_path = cartridge_dir / "manifest.json"
    if not mf_path.is_file():
        return {"intact": False, "error": f"缺少 manifest.json: {mf_path}", "changed_files": []}
    mf = json.loads(mf_path.read_text(encoding="utf-8"))
    files_meta = mf.get("files") or {}
    changed: list[str] = []
    checked = 0
    for rel, meta in files_meta.items():
        fp = cartridge_dir / rel
        exp = meta.get("sha256") if isinstance(meta, dict) else str(meta)
        if not fp.is_file():
            changed.append(f"missing:{rel}")
            continue
        checked += 1
        if exp and sha256_file(fp) != exp:
            changed.append(rel)
    return {
        "mode": "manifest",
        "cartridge_dir": str(cartridge_dir.resolve()),
        "checked_files": checked,
        "intact": len(changed) == 0,
        "changed_files": changed,
    }


def verify_sha256sums_file(sums_path: Path) -> dict[str, Any]:
    """校验 release_out/SHA256SUMS.txt 中的全部资产文件。"""
    if not sums_path.is_file():
        return {"intact": False, "error": f"缺少 SHA256SUMS.txt: {sums_path}", "changed_files": []}
    changed: list[str] = []
    checked = 0
    for raw in sums_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        exp_sha, fname = parts[0].strip().lower(), parts[1].strip().lstrip("*")
        fp = sums_path.parent / fname
        if not fp.is_file():
            changed.append(f"missing:{fname}")
            continue
        checked += 1
        if sha256_file(fp).lower() != exp_sha:
            changed.append(fname)
    return {
        "mode": "sha256sums",
        "sums_path": str(sums_path.resolve()),
        "checked_files": checked,
        "intact": len(changed) == 0,
        "changed_files": changed,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="卡带与发版包动态 SHA-256 校验器")
    parser.add_argument("--cartridge-dir", type=Path, default=CANON_DIR)
    parser.add_argument("--baseline", type=Path, default=None, help="动态基线 JSON 路径")
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="将当前卡带 SHA-256 快照写入 --baseline（不锁死历史哈希）",
    )
    parser.add_argument(
        "--verify-manifest",
        action="store_true",
        help="按 manifest.json files 清单校验当前卡带完整性",
    )
    parser.add_argument(
        "--sha256sums",
        type=Path,
        default=None,
        help="校验指定 SHA256SUMS.txt（如 release_out/SHA256SUMS.txt）",
    )
    args = parser.parse_args(argv)

    if args.sha256sums is not None:
        res = verify_sha256sums_file(args.sha256sums)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("intact") else 1

    cart_dir = args.cartridge_dir.resolve()
    if args.write_baseline:
        out_b = (args.baseline or DEFAULT_BASELINE_PATH).resolve()
        out_b.parent.mkdir(parents=True, exist_ok=True)
        digests = compute_tree_sha256(cart_dir)
        out_b.write_text(json.dumps(digests, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            json.dumps(
                {"written_baseline": str(out_b), "file_count": len(digests)},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.verify_manifest:
        res = verify_against_manifest(cart_dir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("intact") else 1

    # 默认优先校验动态基线；若动态基线与旧基线均不存在，自动回退校验 manifest.json
    baseline_p = args.baseline
    if baseline_p is None:
        if DEFAULT_BASELINE_PATH.exists():
            baseline_p = DEFAULT_BASELINE_PATH
        elif LEGACY_BASELINE_PATH.exists():
            baseline_p = LEGACY_BASELINE_PATH

    if baseline_p is None or not baseline_p.exists():
        res = verify_against_manifest(cart_dir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("intact") else 1

    baseline = {
        k: v
        for k, v in json.loads(baseline_p.read_text(encoding="utf-8")).items()
        if not k.endswith(("-wal", "-shm"))
    }
    current = compute_tree_sha256(cart_dir)
    changed = sorted(k for k in set(baseline) | set(current) if baseline.get(k) != current.get(k))
    result = {
        "mode": "baseline",
        "baseline_path": str(baseline_p.resolve()),
        "file_count": len(current),
        "intact": len(changed) == 0,
        "changed_files": changed,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not changed else 1


if __name__ == "__main__":
    sys.exit(main())
