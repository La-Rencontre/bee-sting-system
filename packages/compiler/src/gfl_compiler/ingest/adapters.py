"""WO-13 本地多格式投递适配器：JSON / JSONL / 带 YAML Frontmatter 的 Markdown -> IngestBatch。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

import yaml

from gfl_compiler.ingest.schema import (
    IngestBatch,
    IngestMutation,
    IngestSection,
    IngestUnit,
    MediaAttachment,
)
from gfl_compiler.text_hygiene import normalize_cjk_ocr_spaces

_SUPPORTED_SUFFIXES = (".json", ".jsonl", ".md")
_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_FM_RE = re.compile(r"\A\ufeff?---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|\Z)", re.DOTALL)
_MUTATION_KEYS = {"op", "doc_id"}


def _is_hidden(path: Path, root: Path) -> bool:
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        parts = (path.name,)
    return any(p.startswith(".") for p in parts)


def _scan_files(path: Path) -> list[tuple[Path, Path]]:
    """返回 (文件, 根目录) 列表，按相对路径排序。"""
    if path.is_file():
        return [(path, path.parent)] if path.suffix.lower() in _SUPPORTED_SUFFIXES else []
    if not path.is_dir():
        raise FileNotFoundError(f"投递路径不存在: {path}")
    files = [
        p
        for p in path.rglob("*")
        if p.is_file() and p.suffix.lower() in _SUPPORTED_SUFFIXES and not _is_hidden(p, path)
    ]
    files.sort(key=lambda p: p.relative_to(path).as_posix())
    return [(p, path) for p in files]


def _slug(rel: Path) -> str:
    stem = rel.with_suffix("").as_posix().lower()
    slug = re.sub(r"[^\w]+", "_", stem, flags=re.UNICODE).strip("_")
    return slug or "doc"


def _resolve_att_path(raw: str, base_dir: Path) -> str:
    p = Path(raw)
    if not p.is_absolute():
        p = base_dir / p
    return str(p.resolve())


def _normalize_attachment(item: Any, base_dir: Path) -> MediaAttachment:
    if isinstance(item, str):
        return MediaAttachment(source_path=_resolve_att_path(item, base_dir))
    if isinstance(item, dict):
        data = dict(item)
        data["source_path"] = _resolve_att_path(str(data["source_path"]), base_dir)
        return MediaAttachment.model_validate(data)
    if isinstance(item, MediaAttachment):
        return item
    raise ValueError(f"无法解析附件项: {item!r}")


# ---------------------------------------------------------------------------
# JSON / JSONL
# ---------------------------------------------------------------------------


def _iter_json_items(obj: Any) -> list[dict[str, Any]]:
    """把单对象 / 列表 / IngestBatch 形态展开为 mutation dict 列表。"""
    if isinstance(obj, list):
        out: list[dict[str, Any]] = []
        for it in obj:
            out.extend(_iter_json_items(it))
        return out
    if isinstance(obj, dict):
        if isinstance(obj.get("mutations"), list):
            b_space = obj.get("space_id")
            b_mode = obj.get("validation_mode")
            items: list[dict[str, Any]] = []
            for it in obj["mutations"]:
                if isinstance(it, dict):
                    cp = dict(it)
                    if b_space is not None:
                        cp.setdefault("space_id", b_space)
                    if b_mode is not None:
                        cp.setdefault("validation_mode", b_mode)
                    items.append(cp)
            return items
        return [obj]
    return []


def _load_json_file(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".jsonl":
        items: list[dict[str, Any]] = []
        for ln in text.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            items.extend(_iter_json_items(json.loads(ln)))
        return items
    if not text.strip():
        return []
    return _iter_json_items(json.loads(text))


def _finalize_json_item(
    item: dict[str, Any],
    *,
    file_path: Path,
    space_id: str,
    validation_mode: Literal["strict", "flexible"] | None,
) -> IngestMutation:
    data = dict(item)
    data.setdefault("space_id", space_id)
    if validation_mode is not None:
        data.setdefault("validation_mode", validation_mode)
    if not data.get("source_path") or data.get("source_path") == "ingest://manual":
        data["source_path"] = str(file_path.resolve())
    atts = data.get("attachments")
    if isinstance(atts, list):
        data["attachments"] = [
            _normalize_attachment(a, file_path.parent).model_dump() for a in atts
        ]
    return IngestMutation.model_validate(data)


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------


def _split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    m = _FM_RE.match(text)
    if not m:
        return {}, text
    meta = yaml.safe_load(m.group(1)) or {}
    if not isinstance(meta, dict):
        meta = {}
    return meta, text[m.end() :]


def _clean_line(line: str) -> str:
    return normalize_cjk_ocr_spaces(line.strip())


def _parse_markdown(
    path: Path,
    root: Path,
    *,
    space_id: str,
    validation_mode: Literal["strict", "flexible"] | None,
) -> IngestMutation:
    raw = path.read_text(encoding="utf-8-sig")
    meta, body = _split_frontmatter(raw)

    h1_title: str | None = None
    attachments: list[MediaAttachment] = []
    seen_att: set[str] = set()
    sections_raw: list[tuple[str | None, list[str]]] = [(None, [])]

    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("# ") and not stripped.startswith("## "):
            if h1_title is None:
                h1_title = _clean_line(stripped[2:])
            continue
        if stripped.startswith("## "):
            sections_raw.append((_clean_line(stripped[3:]), []))
            continue
        for m in _IMG_RE.finditer(line):
            caption = _clean_line(m.group(1))
            src = _resolve_att_path(m.group(2), path.parent)
            key = f"{src}|{caption}"
            if key not in seen_att:
                seen_att.add(key)
                attachments.append(MediaAttachment(source_path=src, caption_cn=caption))
        remain = _clean_line(_IMG_RE.sub("", line))
        if remain:
            sections_raw[-1][1].append(remain)

    title_cn = str(meta.get("title_cn") or "").strip() or h1_title or path.stem
    intro_title = str(meta.get("section_title_cn") or "").strip() or title_cn

    sections: list[IngestSection] = []
    for title, lines in sections_raw:
        if not lines:
            continue
        sec_title = title if title is not None else intro_title
        order = len(sections) + 1
        sections.append(
            IngestSection(
                section_order=order,
                section_title_cn=sec_title,
                units=[IngestUnit(unit_order=i, text_primary=ln) for i, ln in enumerate(lines, 1)],
            )
        )

    for extra in meta.get("attachments") or []:
        att = _normalize_attachment(extra, path.parent)
        key = f"{att.source_path}|{att.caption_cn}"
        if key not in seen_att:
            seen_att.add(key)
            attachments.append(att)

    rel = path.relative_to(root)
    data: dict[str, Any] = {
        "op": str(meta.get("op") or "upsert_doc"),
        "doc_id": str(meta.get("doc_id") or _slug(rel)),
        "space_id": str(meta.get("space_id") or space_id),
        "title_cn": title_cn,
        "sections": [s.model_dump() for s in sections],
        "attachments": [a.model_dump() for a in attachments],
        "source_path": str(path.resolve()),
    }
    mode = meta.get("validation_mode") or validation_mode
    if mode:
        data["validation_mode"] = mode
    for key in (
        "work",
        "doc_type",
        "section_title_cn",
        "summary_cn",
        "canon_tier",
        "lang_primary",
        "story_year_min",
        "story_year_max",
        "delete_mode",
    ):
        if meta.get(key) is not None:
            data[key] = meta[key]
    related = meta.get("related_entities")
    if related:
        data["related_entities"] = [str(r) for r in related]
    if isinstance(meta.get("meta"), dict):
        data["meta"] = meta["meta"]
    return IngestMutation.model_validate(data)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def load_inbox_mutations(
    path: Path,
    *,
    space_id: str = "private_notes",
    validation_mode: Literal["strict", "flexible"] | None = None,
) -> IngestBatch:
    """加载文件或目录（递归、按相对路径排序、跳过隐藏与非清单文件）为 IngestBatch。"""
    path = Path(path)
    mutations: list[IngestMutation] = []
    for fpath, root in _scan_files(path):
        suffix = fpath.suffix.lower()
        if suffix == ".md":
            mutations.append(
                _parse_markdown(fpath, root, space_id=space_id, validation_mode=validation_mode)
            )
        else:
            for item in _load_json_file(fpath):
                mutations.append(
                    _finalize_json_item(
                        item, file_path=fpath, space_id=space_id, validation_mode=validation_mode
                    )
                )
    return IngestBatch(space_id=space_id, validation_mode=validation_mode, mutations=mutations)


def mutation_from_proposal_payload(
    payload: str | dict[str, Any],
    *,
    default_space_id: str = "private_notes",
) -> IngestMutation:
    """把 staging.db `payload_json`（字符串或 dict）还原为 IngestMutation。

    兼容两种形态：直接的 mutation 对象，或 ``{"mutation": {...}}`` 包装。
    """
    data: Any = json.loads(payload) if isinstance(payload, str) else payload
    if not isinstance(data, dict):
        raise ValueError("提案负载必须是 JSON 对象")
    inner = data.get("mutation")
    if isinstance(inner, dict):
        data = inner
    data = dict(data)
    if not _MUTATION_KEYS.issubset(data):
        raise ValueError("提案负载缺少 op / doc_id，无法还原 IngestMutation")
    data.setdefault("space_id", default_space_id)
    return IngestMutation.model_validate(data)
