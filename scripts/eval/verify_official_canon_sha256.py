"""校验 cartridges/official_canon/ 全部文件 SHA-256 与基线完全一致（0 字节变动）。"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = REPO_ROOT / "data" / "derived" / "wo08_official_canon_sha256_baseline.json"
CANON_DIR = REPO_ROOT / "cartridges" / "official_canon"


def compute_tree_sha256(root: Path) -> dict[str, str]:
    digests: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.name.endswith(("-wal", "-shm")):
            h = hashlib.sha256()
            with p.open("rb") as fh:
                while chunk := fh.read(1024 * 1024):
                    h.update(chunk)
            digests[p.relative_to(root).as_posix()] = h.hexdigest()
    return digests


def main() -> None:
    if not BASELINE_PATH.exists():
        print(json.dumps({"error": f"缺少基线文件: {BASELINE_PATH}"}))
        raise SystemExit(1)
    baseline = {
        k: v
        for k, v in json.loads(BASELINE_PATH.read_text(encoding="utf-8")).items()
        if not k.endswith(("-wal", "-shm"))
    }
    current = compute_tree_sha256(CANON_DIR)
    changed = [k for k in set(baseline) | set(current) if baseline.get(k) != current.get(k)]
    result = {
        "file_count": len(current),
        "intact": len(changed) == 0,
        "changed_files": changed,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if changed:
        sys.exit(1)


if __name__ == "__main__":
    main()
