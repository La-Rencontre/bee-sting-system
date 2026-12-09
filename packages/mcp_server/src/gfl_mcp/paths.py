"""server.py 与 admin_cli.py 共用的项目根与持久化路径解析。"""

from __future__ import annotations

import os
from pathlib import Path


def resolve_project_root() -> Path:
    """解析项目根目录：GFL_PROJECT_ROOT > 源码仓根(pyproject.toml + config/) > CWD。"""
    env_root = os.environ.get("GFL_PROJECT_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()

    src_cand = Path(__file__).resolve().parents[4]
    if (src_cand / "pyproject.toml").is_file() and (src_cand / "config").is_dir():
        return src_cand

    return Path.cwd().resolve()


def resolve_staging_db_path(
    explicit: Path | None = None,
    *,
    repo_root: Path | None = None,
) -> Path:
    """解析 staging.db：显式参数 > GFL_STAGING_DB > project_root/data/staging.db。"""
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    env_val = os.environ.get("GFL_STAGING_DB", "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    root = repo_root if repo_root is not None else resolve_project_root()
    return (root / "data" / "staging.db").resolve()


def resolve_spaces_config_path(
    explicit: Path | None = None,
    *,
    repo_root: Path | None = None,
) -> Path:
    """解析 spaces.yaml：显式参数 > GFL_SPACES_CONFIG > spaces.yaml（缺失回退示例模板）。"""
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    env_val = os.environ.get("GFL_SPACES_CONFIG", "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    root = repo_root if repo_root is not None else resolve_project_root()
    cfg = root / "config" / "spaces.yaml"
    if not cfg.exists():
        ex = root / "config" / "spaces.example.yaml"
        if ex.exists():
            return ex.resolve()
    return cfg.resolve()


def resolve_ledger_db_path(
    explicit: Path | None = None,
    *,
    repo_root: Path | None = None,
) -> Path:
    """解析只读官方 ledger.db：显式参数 > GFL_LEDGER_DB > official_canon > data/ledger.db。"""
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    env_val = os.environ.get("GFL_LEDGER_DB", "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    root = repo_root if repo_root is not None else resolve_project_root()
    canon_ledger = root / "cartridges" / "official_canon" / "ledger.db"
    if canon_ledger.exists():
        return canon_ledger.resolve()
    return (root / "data" / "ledger.db").resolve()


def resolve_index_p1_db_path(
    explicit: Path | None = None,
    *,
    repo_root: Path | None = None,
) -> Path:
    """解析派生 index_p1.db：显式参数 > project_root/data/derived/index_p1.db。"""
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    root = repo_root if repo_root is not None else resolve_project_root()
    return (root / "data" / "derived" / "index_p1.db").resolve()
