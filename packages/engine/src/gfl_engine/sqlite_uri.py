"""跨平台只读 SQLite URI 生成与句柄安全管理（支持 Windows / macOS / Linux 及中文空格路径）。"""

from __future__ import annotations

import contextlib
import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path


def is_low_memory_mode() -> bool:
    """判断是否启用低内存只读策略（通过环境变量 GFL_LOW_MEMORY_MODE 控制）。"""
    return os.environ.get("GFL_LOW_MEMORY_MODE", "").strip().lower() in {"1", "true", "yes"}


def to_readonly_sqlite_uri(db_path: Path) -> str:
    """将任意路径（含 Windows 盘符、POSIX 路径、中文与空格）转为标准 SQLite 只读 URI。"""
    resolved = Path(db_path).resolve()
    return f"{resolved.as_uri()}?mode=ro"


def apply_readonly_pragmas(conn: sqlite3.Connection, *, low_memory: bool | None = None) -> None:
    """为只读 SQLite 连接启用桌面三端安全性能 PRAGMA（低内存模式自动收紧缓存与 mmap 上限）。"""
    low_mem = is_low_memory_mode() if low_memory is None else low_memory
    cache_kb = -4096 if low_mem else -16384
    mmap_bytes = 16 * 1024 * 1024 if low_mem else 128 * 1024 * 1024
    for sql in (
        "PRAGMA query_only = ON",
        "PRAGMA temp_store = MEMORY",
        f"PRAGMA cache_size = {cache_kb}",
        f"PRAGMA mmap_size = {mmap_bytes}",
    ):
        with contextlib.suppress(sqlite3.Error):
            conn.execute(sql)


@contextlib.contextmanager
def open_sqlite_readonly(db_path: Path) -> Iterator[sqlite3.Connection]:
    """跨平台只读（?mode=ro）打开 SQLite 数据库，启用安全只读 PRAGMA 并确保关闭连接。"""
    conn = sqlite3.connect(to_readonly_sqlite_uri(db_path), uri=True, check_same_thread=False)
    try:
        apply_readonly_pragmas(conn)
        yield conn
    finally:
        conn.close()
