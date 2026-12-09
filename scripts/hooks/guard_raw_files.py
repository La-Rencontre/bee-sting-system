"""PreToolUse 物理守卫 Hook：拦截对千万字原件与底层持久化/派生库的直接裸读或文本扫描。

受保护路径：
- Downloads/ElmoLibrary（及任意含 ElmoLibrary 的路径）
- raw_data/
- data/ledger.db
- data/derived/
- cartridges/ 下底层库与索引文件（.db / .parquet / .lance 等）

允许路径：
- packages/、scripts/、tests/、docs/、config/、.agents/、AGENTS.md 及授权工程命令。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT_POSIX = REPO_ROOT.as_posix().lower()

PROTECTED_RULES: tuple[tuple[str, str], ...] = (
    (r"(?:^|[\s\"'=/\\])elmolibrary(?:$|[\s\"'/\\])", "原始解包语料目录 Downloads/ElmoLibrary"),
    (r"(?:^|[\s\"'=/\\])raw_data(?:$|[\s\"'/\\])", "只读原始语料目录 raw_data/"),
    (r"(?:^|[\s\"'=/\\])data(?:/|\\)ledger\.db", "数据库持久化底账 data/ledger.db"),
    (
        r"(?:^|[\s\"'=/\\])data(?:/|\\)derived(?:$|[\s\"'/\\])",
        "派生索引与中间产物目录 data/derived/",
    ),
    (
        r"(?:^|[\s\"'=/\\])cartridges(?:$|[\s\"'/\\])[^\n]*?\.(?:db|sqlite|sqlite3|parquet|lance|wal|shm)(?:$|[\s\"'])",  # noqa: E501
        "卡带底层数据库/向量/图谱制品 cartridges/",
    ),
    (
        r"(?:^|[\s\"'=/\\])cartridges(?:/|\\)(?:official_canon|private_notes|my_private_dynamic)(?:$|[\s\"'/\\])",  # noqa: E501
        "卡带空间底层目录 cartridges/",
    ),
)

SAFE_PATH_PREFIXES: tuple[str, ...] = (
    "packages/",
    "scripts/",
    "tests/",
    "docs/",
    "config/",
    ".agents/",
    "agents.md",
    "pyproject.toml",
)

SANCTIONED_CLI_PREFIXES: tuple[str, ...] = (
    "uv run pytest",
    "uv run ruff",
    "uv run gfl-admin",
    "uv run python scripts/",
    "uv run python -m pytest",
    "powershell -file scripts/local_inference/",
)

RAW_INSPECT_CMD_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:cat|type|more|less|head|tail|get-content|gc|select-string|sls|rg|grep|ag|findstr|sqlite3|dir|ls|get-childitem|gci)\b",  # noqa: E501
    re.IGNORECASE,
)


def _normalize_text(val: str) -> str:
    raw = val.strip().replace("\\", "/")
    low = raw.lower()
    if low.startswith(REPO_ROOT_POSIX + "/"):
        return low[len(REPO_ROOT_POSIX) + 1 :]
    if "/" in raw or "\\" in val:
        with __import__("contextlib").suppress(Exception):
            p = Path(val.strip())
            if p.is_absolute():
                res = p.resolve().as_posix().lower()
                if res.startswith(REPO_ROOT_POSIX + "/"):
                    return res[len(REPO_ROOT_POSIX) + 1 :]
                return res
    return low


def _extract_candidate_strings(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, list):
        for item in obj:
            out.extend(_extract_candidate_strings(item))
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(_extract_candidate_strings(v))
    return out


def check_tool_payload(
    *,
    tool_name: str = "",
    tool_input: dict[str, Any] | None = None,
    raw_path: str | None = None,
    raw_command: str | None = None,
) -> tuple[bool, str]:
    """检查工具调用是否试图裸读受保护底层路径。返回 (allowed, reason)。"""
    candidates: list[str] = []
    if raw_path:
        candidates.append(raw_path)

    ti = tool_input or {}
    path_keys = (
        "path",
        "Path",
        "file_path",
        "FilePath",
        "directory",
        "dir_path",
        "target_file",
        "TargetFile",
        "SearchPath",
        "SearchDirectory",
    )
    cmd_keys = ("command", "CommandLine", "cmd")

    for k in path_keys:
        if k in ti and ti[k]:
            candidates.extend(_extract_candidate_strings(ti[k]))
    if "paths" in ti:
        candidates.extend(_extract_candidate_strings(ti["paths"]))
    if "lineRanges" in ti:
        candidates.extend(_extract_candidate_strings(ti["lineRanges"]))
    if "queries" in ti:
        candidates.extend(_extract_candidate_strings(ti["queries"]))

    commands: list[str] = [raw_command] if raw_command else []
    for k in cmd_keys:
        if k in ti and ti[k]:
            commands.extend(_extract_candidate_strings(ti[k]))

    # 1) 检查显式路径类参数
    for cand in candidates:
        norm = _normalize_text(cand)
        if not norm:
            continue
        # 若去掉盘符/仓库根前缀后明确处于安全代码或文档目录下，直接放行
        stripped = re.sub(r"^(?:[a-z]:)?/(?:bee-sting/)?", "", norm)
        if any(
            stripped.startswith(pref) or stripped == pref.rstrip("/") for pref in SAFE_PATH_PREFIXES
        ):
            continue
        for pat, desc in PROTECTED_RULES:
            if re.search(pat, norm, re.IGNORECASE):
                return (
                    False,
                    f"[物理守卫拦截] 禁止工具 '{tool_name or 'file_tool'}' "
                    f"直接访问受保护底层资源 ({desc}): {cand}。\n"
                    "请改用 FastMCP 原语：resolve_entities / browse_catalog / search_lore。",
                )

    # 2) 检查终端命令是否裸读或文本扫描受保护路径
    for cmd in commands:
        norm_cmd = _normalize_text(cmd)
        if not norm_cmd:
            continue
        if any(norm_cmd.startswith(pref) for pref in SANCTIONED_CLI_PREFIXES):
            continue
        for pat, desc in PROTECTED_RULES:
            if re.search(pat, norm_cmd, re.IGNORECASE):
                if (
                    RAW_INSPECT_CMD_RE.search(norm_cmd)
                    or "python" in norm_cmd
                    or "sqlite" in norm_cmd
                ):
                    return (
                        False,
                        f"[物理守卫拦截] 禁止终端命令直接读取或检索受保护底层资源 ({desc})。\n"
                        "严禁绕过 FastMCP 裸读千万字原件或底层库，请通过 MCP 原语取证。",
                    )
                return (
                    False,
                    f"[物理守卫拦截] 禁止命令引用受保护底层资源 ({desc})。",
                )

    return (True, "")


def main() -> None:
    parser = argparse.ArgumentParser(description="PreToolUse 防裸读物理守卫 Hook")
    parser.add_argument("--tool", type=str, default="", help="工具名称（测试用）")
    parser.add_argument("--path", type=str, default=None, help="待检查路径（测试用）")
    parser.add_argument("--command", type=str, default=None, help="待检查命令（测试用）")
    args = parser.parse_args()

    tool_name = args.tool
    tool_input: dict[str, Any] = {}

    if args.path is None and args.command is None and not sys.stdin.isatty():
        raw_stdin = sys.stdin.read().strip()
        if raw_stdin:
            try:
                payload = json.loads(raw_stdin)
                if isinstance(payload, dict):
                    tool_name = str(payload.get("tool_name") or payload.get("tool") or tool_name)
                    ti = (
                        payload.get("tool_input")
                        or payload.get("input")
                        or payload.get("arguments")
                        or {}
                    )
                    if isinstance(ti, dict):
                        tool_input = ti
            except json.JSONDecodeError:
                tool_input = {"raw": raw_stdin}

    allowed, reason = check_tool_payload(
        tool_name=tool_name,
        tool_input=tool_input,
        raw_path=args.path,
        raw_command=args.command,
    )
    if not allowed:
        print(reason, file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
