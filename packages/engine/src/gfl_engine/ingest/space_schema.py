"""纯轻量空间底账/P1 建表 DDL、文本清洗与局部切片辅助（零 gfl_compiler 重依赖）。"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jieba
import yaml

LEDGER_SCHEMA_SQL = """
-- 独立不可变原始底账数据库 Schema（SQLite WAL 模式）
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    work TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    title_cn TEXT NOT NULL,
    title_json TEXT NOT NULL DEFAULT '{}',
    canon_tier INTEGER NOT NULL,
    lang_primary TEXT NOT NULL,
    draft_family TEXT,
    is_primary_in_family INTEGER NOT NULL DEFAULT 1,
    release_ver TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    superseded_by TEXT,
    canonical_cluster_id TEXT,
    source_path TEXT NOT NULL,
    source_sha256 TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS sections (
    section_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    parent_section_id TEXT,
    section_order INTEGER NOT NULL,
    title_cn TEXT NOT NULL,
    title_json TEXT NOT NULL DEFAULT '{}',
    source_ref TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (doc_id) REFERENCES documents (doc_id) ON DELETE CASCADE,
    FOREIGN KEY (parent_section_id) REFERENCES sections (section_id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS db_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entities (
    entity_id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    canonical_name_cn TEXT NOT NULL,
    names_json TEXT NOT NULL DEFAULT '{}',
    attributes_json TEXT NOT NULL DEFAULT '{}',
    merged_into_entity_id TEXT REFERENCES entities (entity_id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS external_id_map (
    external_source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    internal_table TEXT NOT NULL,
    internal_id TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    PRIMARY KEY (external_source, external_id, internal_table)
);

CREATE TABLE IF NOT EXISTS tag_assertions (
    assertion_id TEXT PRIMARY KEY,
    target_table TEXT NOT NULL,
    target_id TEXT NOT NULL,
    tag_name TEXT NOT NULL,
    tag_value_json TEXT NOT NULL,
    source TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 50,
    active INTEGER NOT NULL DEFAULT 1,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tag_registry (
    tag_name TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    display_name_cn TEXT NOT NULL,
    description_cn TEXT NOT NULL DEFAULT '',
    value_type TEXT NOT NULL DEFAULT 'string',
    ui_priority INTEGER NOT NULL DEFAULT 50,
    default_value_json TEXT NOT NULL DEFAULT 'null',
    searchable INTEGER NOT NULL DEFAULT 1,
    display_mode TEXT NOT NULL DEFAULT 'inline_badge',
    deprecated_alias TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    llm_handling_rule TEXT NOT NULL DEFAULT '',
    disclosure_required INTEGER NOT NULL DEFAULT 0,
    allowed_values_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS entity_aliases (
    alias_id INTEGER PRIMARY KEY AUTOINCREMENT,
    alias_text TEXT NOT NULL,
    lang TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    source TEXT NOT NULL,
    attested_count INTEGER NOT NULL DEFAULT 1,
    FOREIGN KEY (entity_id) REFERENCES entities (entity_id) ON DELETE CASCADE,
    UNIQUE (alias_text, lang, entity_id, source)
);

CREATE TABLE IF NOT EXISTS raw_units (
    record_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    section_id TEXT NOT NULL,
    unit_order INTEGER NOT NULL,
    unit_type TEXT NOT NULL,
    speaker_raw TEXT,
    entity_id TEXT,
    choice_target_order INTEGER,
    lang_primary TEXT NOT NULL,
    text_primary TEXT NOT NULL,
    translations_json TEXT NOT NULL DEFAULT '{}',
    story_year_hint INTEGER,
    canon_tier INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    superseded_by TEXT,
    index_in_rag INTEGER NOT NULL DEFAULT 1,
    FOREIGN KEY (doc_id) REFERENCES documents (doc_id) ON DELETE CASCADE,
    FOREIGN KEY (section_id) REFERENCES sections (section_id) ON DELETE CASCADE,
    FOREIGN KEY (entity_id) REFERENCES entities (entity_id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS timeline_refs (
    ref_id TEXT PRIMARY KEY,
    ref_source TEXT NOT NULL,
    event_type TEXT NOT NULL,
    title TEXT NOT NULL,
    start_time TEXT,
    end_time TEXT,
    start_year INTEGER,
    end_year INTEGER,
    time_precision TEXT,
    precision_status TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    linked_doc_ids_json TEXT NOT NULL DEFAULT '[]',
    index_in_rag INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS retcon_links (
    retcon_id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    old_record_id TEXT NOT NULL,
    new_record_id TEXT NOT NULL,
    old_canon_tier INTEGER NOT NULL,
    new_canon_tier INTEGER NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'confirmed',
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS media_assets (
    asset_id TEXT PRIMARY KEY,
    work TEXT NOT NULL,
    source_archive TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    file_ext TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    canon_tier INTEGER NOT NULL,
    paired_caption TEXT,
    vlm_caption_json TEXT,
    vlm_summary_cn TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_media_assets_sha256
    ON media_assets (sha256);

CREATE TABLE IF NOT EXISTS entity_media_links (
    entity_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    asset_role TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 50,
    work TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'elmo_deterministic',
    PRIMARY KEY (entity_id, asset_id)
);

CREATE INDEX IF NOT EXISTS idx_entity_media_links_entity
    ON entity_media_links (entity_id, priority DESC);

CREATE TABLE IF NOT EXISTS open_cases (
    case_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    summary_cn TEXT NOT NULL,
    involved_entity_ids_json TEXT NOT NULL DEFAULT '[]',
    anchor_refs_json TEXT NOT NULL DEFAULT '[]',
    hypotheses_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'open',
    priority INTEGER NOT NULL DEFAULT 50,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_open_cases_status
    ON open_cases (status, priority DESC, updated_at DESC);

CREATE TABLE IF NOT EXISTS changelog (
    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
    table_name TEXT NOT NULL,
    record_id TEXT NOT NULL,
    op TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_documents_work_type_tier
    ON documents (work, doc_type, canon_tier);
CREATE INDEX IF NOT EXISTS idx_documents_draft_family
    ON documents (draft_family, is_primary_in_family);
CREATE INDEX IF NOT EXISTS idx_sections_doc_order
    ON sections (doc_id, section_order);
CREATE INDEX IF NOT EXISTS idx_raw_units_doc_sec_order
    ON raw_units (doc_id, section_id, unit_order);
CREATE INDEX IF NOT EXISTS idx_raw_units_tier_status_rag
    ON raw_units (canon_tier, status, index_in_rag);
CREATE INDEX IF NOT EXISTS idx_raw_units_entity
    ON raw_units (entity_id);
CREATE INDEX IF NOT EXISTS idx_entity_aliases_lookup
    ON entity_aliases (alias_text, lang);
CREATE INDEX IF NOT EXISTS idx_timeline_refs_source_year
    ON timeline_refs (ref_source, start_year, precision_status);
CREATE INDEX IF NOT EXISTS idx_entities_merged
    ON entities (merged_into_entity_id);
CREATE INDEX IF NOT EXISTS idx_external_id_map_internal
    ON external_id_map (internal_table, internal_id);
CREATE INDEX IF NOT EXISTS idx_tag_assertions_target
    ON tag_assertions (target_table, target_id, active, priority);
CREATE INDEX IF NOT EXISTS idx_tag_assertions_tag
    ON tag_assertions (tag_name, active);
"""

INDEX_P1_SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS db_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tag_registry (
    tag_name TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    display_name_cn TEXT NOT NULL,
    description_cn TEXT NOT NULL DEFAULT '',
    value_type TEXT NOT NULL DEFAULT 'string',
    ui_priority INTEGER NOT NULL DEFAULT 50,
    default_value_json TEXT NOT NULL DEFAULT 'null',
    searchable INTEGER NOT NULL DEFAULT 1,
    display_mode TEXT NOT NULL DEFAULT 'inline_badge',
    deprecated_alias TEXT,
    status TEXT NOT NULL DEFAULT 'active'
);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    section_id TEXT NOT NULL,
    chunk_order INTEGER NOT NULL,
    start_unit_order INTEGER NOT NULL,
    end_unit_order INTEGER NOT NULL,
    start_record_id TEXT NOT NULL,
    end_record_id TEXT NOT NULL,
    space_id TEXT NOT NULL DEFAULT 'official_canon',
    raw_hash TEXT NOT NULL,
    embed_hash TEXT NOT NULL,
    canon_tier INTEGER NOT NULL,
    status TEXT NOT NULL,
    index_in_rag INTEGER NOT NULL DEFAULT 1,
    raw_text TEXT NOT NULL,
    char_count INTEGER NOT NULL,
    facets_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS book_tree_nodes (
    node_id TEXT PRIMARY KEY,
    parent_node_id TEXT,
    node_level TEXT NOT NULL,
    node_order INTEGER NOT NULL,
    work TEXT,
    doc_type TEXT,
    doc_id TEXT,
    section_id TEXT,
    title_cn TEXT NOT NULL,
    canon_tier INTEGER,
    start_chunk_id TEXT,
    end_chunk_id TEXT,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    char_count INTEGER NOT NULL DEFAULT 0,
    cg_refs_json TEXT NOT NULL DEFAULT '[]',
    summary_cn TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS chunk_entities (
    chunk_id TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    role TEXT NOT NULL,
    mention_count INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (chunk_id, entity_id, role),
    FOREIGN KEY (chunk_id) REFERENCES chunks (chunk_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS doc_timeline_links (
    doc_id TEXT NOT NULL,
    ref_id TEXT NOT NULL,
    ref_source TEXT NOT NULL,
    start_year INTEGER,
    end_year INTEGER,
    time_precision TEXT,
    precision_status TEXT NOT NULL,
    match_method TEXT NOT NULL,
    PRIMARY KEY (doc_id, ref_id)
);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5 (
    chunk_id UNINDEXED,
    title_seg,
    entities_seg,
    body_seg,
    tokenize = 'unicode61'
);

CREATE INDEX IF NOT EXISTS idx_chunks_doc_sec ON chunks (doc_id, section_id, chunk_order);
CREATE INDEX IF NOT EXISTS idx_chunks_tier_rag
    ON chunks (canon_tier, status, index_in_rag, space_id);
CREATE INDEX IF NOT EXISTS idx_chunks_raw_hash ON chunks (raw_hash);
CREATE INDEX IF NOT EXISTS idx_tree_parent ON book_tree_nodes (parent_node_id, node_order);
CREATE INDEX IF NOT EXISTS idx_tree_doc_sec ON book_tree_nodes (doc_id, section_id);
CREATE INDEX IF NOT EXISTS idx_chunk_entities_eid ON chunk_entities (entity_id, role);
CREATE INDEX IF NOT EXISTS idx_doc_tl_year ON doc_timeline_links (start_year, precision_status);
"""

SCRIPT_TARGET_MIN = 450
SCRIPT_TARGET_MAX = 900
PROSE_TARGET_MAX = 900
VOICE_TARGET_MIN = 300
VOICE_TARGET_MAX = 800
HARD_CHAR_LIMIT = 1200

_CJK_OCR_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_SUBSTANTIVE_CHAR_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")


def utc_now_iso() -> str:
    """返回标准 UTC ISO-8601 时间戳。"""
    return datetime.now(UTC).isoformat(timespec="seconds")


def sha256_bytes(data: bytes) -> str:
    """计算字节串 SHA-256 十六进制摘要。"""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    """流式计算文件 SHA-256 十六进制摘要。"""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def compute_raw_hash(
    *,
    doc_id: str,
    section_id: str,
    start_unit_order: int,
    end_unit_order: int,
    raw_text: str,
) -> str:
    """计算与可变标签/状态正交的内容寻址 raw_hash。"""
    payload = "|".join(
        [
            doc_id,
            section_id,
            str(start_unit_order),
            str(end_unit_order),
            raw_text,
        ]
    )
    return sha256_bytes(payload.encode("utf-8"))


def compute_embed_hash(
    *,
    raw_hash: str,
    space_id: str = "official_canon",
    enrich_version: str = "1",
    model_tag: str = "",
    chunk_summary: str = "",
    chunk_keywords_json: str = "[]",
) -> str:
    """计算正交于原生主键的嵌入与增强缓存摘要。"""
    payload = "|".join(
        [
            raw_hash,
            space_id,
            enrich_version,
            model_tag,
            chunk_summary,
            chunk_keywords_json,
        ]
    )
    return sha256_bytes(payload.encode("utf-8"))


def normalize_cjk_ocr_spaces(text: str) -> str:
    """折叠 OCR 文本中汉字之间的伪空格。"""
    return _CJK_OCR_SPACE_RE.sub("", text or "")


def is_rag_noise_fragment(raw_text: str, *, doc_type: str = "") -> bool:
    """判断碎片是否属于 OCR 孤立页码、纯标点或有效正文不足 6 字的噪声。"""
    stripped = _HTML_COMMENT_RE.sub(" ", raw_text or "").strip()
    chars = _SUBSTANTIVE_CHAR_RE.findall(stripped)
    if not chars:
        return True
    joined = "".join(chars)
    if joined.isdigit():
        return True
    if re.fullmatch(r"p\.?\s*\d+", joined, re.IGNORECASE):
        return True
    return bool(doc_type != "codex" and len(chars) < 6)


def _remove_sqlite_bundle(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.exists():
            candidate.unlink()


def write_db_meta(
    conn: sqlite3.Connection,
    entries: dict[str, str],
    *,
    commit: bool = True,
) -> None:
    """写入或更新数据库元数据键（schema_version 等）。"""
    now = utc_now_iso()
    for key, value in entries.items():
        conn.execute(
            """
            INSERT INTO db_meta (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (str(key), str(value), now),
        )
    if commit:
        conn.commit()


def append_changelog(
    conn: sqlite3.Connection,
    table_name: str,
    record_id: str,
    op: str = "insert",
) -> None:
    """追加底账单向增量投影变更记录。"""
    conn.execute(
        "INSERT INTO changelog (table_name, record_id, op, created_at) VALUES (?, ?, ?, ?)",
        (table_name, record_id, op, utc_now_iso()),
    )


def init_ledger_db(db_path: Path, recreate: bool = False) -> sqlite3.Connection:
    """初始化 ledger.db 并启用 WAL 与外键约束（零重依赖版本）。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if recreate:
        _remove_sqlite_bundle(db_path)

    conn = sqlite3.connect(str(db_path))
    conn.executescript(LEDGER_SCHEMA_SQL)
    entity_cols = {row[1] for row in conn.execute("PRAGMA table_info(entities)").fetchall()}
    if "merged_into_entity_id" not in entity_cols:
        conn.execute(
            "ALTER TABLE entities ADD COLUMN merged_into_entity_id TEXT "
            "REFERENCES entities (entity_id) ON DELETE SET NULL"
        )
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    write_db_meta(conn, {"schema_version": "2.0", "db_role": "ledger"}, commit=False)
    conn.commit()
    return conn


def init_index_p1_db(db_path: Path, recreate: bool = False) -> sqlite3.Connection:
    """初始化 index_p1.db（零重依赖版本）。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if recreate:
        _remove_sqlite_bundle(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(INDEX_P1_SCHEMA_SQL)
    conn.commit()
    return conn


def ensure_space_initialized(space_dir: Path, *, space_id: str = "private_notes") -> None:
    """在审批写入前按需懒初始化空的动态空间（ledger.db + index_p1.db + manifest.json）。"""
    space_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = space_dir / "ledger.db"
    index_path = space_dir / "index_p1.db"
    manifest_path = space_dir / "manifest.json"
    ts = utc_now_iso()
    lconn = init_ledger_db(ledger_path)
    iconn = init_index_p1_db(index_path)
    try:
        for conn in (lconn, iconn):
            conn.execute(
                "INSERT OR REPLACE INTO db_meta (key, value, updated_at) VALUES (?, ?, ?)",
                ("schema_version", "2.0", ts),
            )
            conn.execute(
                "INSERT OR REPLACE INTO db_meta (key, value, updated_at) VALUES (?, ?, ?)",
                ("space_id", space_id, ts),
            )
        lconn.commit()
        iconn.commit()
    finally:
        lconn.close()
        iconn.close()
    if not manifest_path.exists():
        manifest_path.write_text(
            json.dumps(
                {
                    "schema_version": "2.0",
                    "space_id": space_id,
                    "access_mode": "readwrite",
                    "ledger_db": "ledger.db",
                    "index_p1_db": "index_p1.db",
                    "created_at": ts,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


def _jieba_seg(text: str) -> str:
    tokens = [tok.strip() for tok in jieba.cut_for_search(text) if tok.strip()]
    return " ".join(tokens)


def _split_oversized_text(text: str, max_len: int = 1100) -> list[str]:
    if len(text) <= max_len:
        return [text]
    pieces: list[str] = []
    cur = ""
    parts = re.split(r"(?<=[。！？.!?\n])", text)
    for part in parts:
        if not part:
            continue
        if len(cur) + len(part) <= max_len:
            cur += part
        else:
            if cur:
                pieces.append(cur.strip())
                cur = ""
            if len(part) <= max_len:
                cur = part
            else:
                for i in range(0, len(part), max_len):
                    pieces.append(part[i : i + max_len])
    if cur.strip():
        pieces.append(cur.strip())
    return pieces or [text[:max_len]]


def _format_unit_line(
    unit_type: str,
    speaker_raw: str | None,
    text_primary: str,
) -> str:
    txt = text_primary.strip()
    if unit_type == "choice":
        return f"[选项]: {txt}"
    if unit_type == "battle":
        return f"[战中][{speaker_raw}]: {txt}" if speaker_raw else f"[战中]: {txt}"
    if unit_type == "dialogue" and speaker_raw:
        return f"[{speaker_raw}]: {txt}"
    return txt


def _is_scene_transition(
    unit_type: str,
    prev_type: str,
    text: str,
    consec_narration: int,
) -> bool:
    if unit_type == "battle" and prev_type != "battle":
        return True
    if unit_type == "narration" and consec_narration >= 2:
        return True
    return bool(
        unit_type == "narration"
        and re.match(
            r"^(?:……|\.\.\.)?(?:\d{4}年|\d{1,2}月|[A-Za-z0-9\-]+区|同[一]?时间|数[日小时分]后)",
            text,
        )
    )


def _classify_voice_category(text_primary: str) -> str:
    m = re.match(r"^\[([^\]]+)\]", text_primary.strip())
    label = m.group(1) if m else ""
    if any(
        k in label
        for k in (
            "战斗",
            "攻击",
            "技能",
            "胜利",
            "撤退",
            "受击",
            "重创",
            "大破",
            "出击",
            "MVP",
            "队长",
            "支援",
            "装填",
            "阵型",
        )
    ):
        return "战斗与战术"
    if any(k in label for k in ("誓约", "婚", "好感", "心智", "契约", "告白", "信赖", "情人")):
        return "誓约与好感"
    if any(
        k in label
        for k in (
            "问候",
            "早上",
            "中午",
            "晚上",
            "夜间",
            "秘书",
            "点击",
            "闲置",
            "交谈",
            "登录",
            "登陆",
            "日常",
            "自我介绍",
            "获得",
        )
    ):
        return "日常与问候"
    if any(k in label for k in ("后勤", "自律", "修复", "强化", "扩编", "编成", "制造", "活动")):
        return "整备与勤务"
    return "角色语录"


def _chunk_voice_units(units: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    cat_order: list[str] = []
    for u in units:
        cat = _classify_voice_category(u["text_primary"])
        if cat not in grouped:
            cat_order.append(cat)
        formatted = _format_unit_line(u["unit_type"], u["speaker_raw"], u["text_primary"])
        for piece in _split_oversized_text(formatted, max_len=HARD_CHAR_LIMIT - 50):
            grouped[cat].append({**u, "formatted": piece})

    chunks: list[dict[str, Any]] = []
    for cat in cat_order:
        items = grouped[cat]
        idx = 0
        n = len(items)
        while idx < n:
            buf: list[dict[str, Any]] = []
            buf_len = 0
            while idx < n:
                line = items[idx]["formatted"]
                add_len = len(line) + (1 if buf else 0)
                if buf and buf_len + add_len > HARD_CHAR_LIMIT:
                    break
                if buf and buf_len >= VOICE_TARGET_MIN and buf_len + add_len > VOICE_TARGET_MAX:
                    break
                buf.append(items[idx])
                buf_len += add_len
                idx += 1
            if not buf:
                buf = [items[idx]]
                idx += 1
            raw_text = "\n".join(x["formatted"] for x in buf)
            chunks.append(
                {
                    "start_unit_order": buf[0]["unit_order"],
                    "end_unit_order": buf[-1]["unit_order"],
                    "start_record_id": buf[0]["record_id"],
                    "end_record_id": buf[-1]["record_id"],
                    "record_ids": [x["record_id"] for x in buf],
                    "speaker_entity_counts": Counter(
                        x["entity_id"] for x in buf if x["entity_id"] is not None
                    ),
                    "raw_text": raw_text,
                    "char_count": len(raw_text),
                    "voice_category": cat,
                }
            )
    return chunks


def _chunk_single_entry_units(units: list[dict[str, Any]]) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    for u in units:
        formatted = _format_unit_line(u["unit_type"], u["speaker_raw"], u["text_primary"])
        for piece in _split_oversized_text(formatted, max_len=HARD_CHAR_LIMIT - 50):
            if not piece.strip():
                continue
            sp_counts: Counter[str] = Counter()
            if u.get("entity_id") is not None:
                sp_counts[u["entity_id"]] += 1
            chunks.append(
                {
                    "start_unit_order": u["unit_order"],
                    "end_unit_order": u["unit_order"],
                    "start_record_id": u["record_id"],
                    "end_record_id": u["record_id"],
                    "record_ids": [u["record_id"]],
                    "speaker_entity_counts": sp_counts,
                    "raw_text": piece,
                    "char_count": len(piece),
                    "voice_category": None,
                }
            )
    return chunks


def _chunk_units_for_section(
    doc_type: str,
    units: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """按体裁确定性切分章节原子单元，保证 char_count <= 1200。"""
    if doc_type == "voice":
        return _chunk_voice_units(units)
    if doc_type == "codex":
        return _chunk_single_entry_units(units)
    if doc_type == "dossier":
        is_kv_facts = all(
            re.match(r"^\[[a-z0-9_]+\]\s+", (u.get("text_primary") or "").strip())
            and "\n" not in (u.get("text_primary") or "").strip()
            and len(u.get("text_primary") or "") < 120
            for u in units
        )
        if not is_kv_facts:
            return _chunk_single_entry_units(units)

    is_script = doc_type == "script"
    target_max = SCRIPT_TARGET_MAX if is_script else PROSE_TARGET_MAX
    overlap_lines = 2 if is_script else 1

    expanded: list[dict[str, Any]] = []
    for u in units:
        formatted = _format_unit_line(u["unit_type"], u["speaker_raw"], u["text_primary"])
        for piece in _split_oversized_text(formatted, max_len=HARD_CHAR_LIMIT - 50):
            expanded.append({**u, "formatted": piece})

    chunks: list[dict[str, Any]] = []
    idx = 0
    n = len(expanded)
    while idx < n:
        buf: list[dict[str, Any]] = []
        buf_len = 0
        consec_narration = 0
        prev_type = ""
        cursor = idx

        while cursor < n:
            item = expanded[cursor]
            line = item["formatted"]
            add_len = len(line) + (1 if buf else 0)

            if buf and buf_len + add_len > HARD_CHAR_LIMIT:
                break

            if item["unit_type"] == "narration":
                consec_narration += 1
            else:
                consec_narration = 0

            if is_script and buf and buf_len >= SCRIPT_TARGET_MIN:
                if _is_scene_transition(
                    item["unit_type"], prev_type, item["text_primary"], consec_narration
                ):
                    break
                if buf_len + add_len > target_max:
                    break
            elif not is_script and buf and buf_len + add_len > target_max:
                break

            buf.append(item)
            buf_len += add_len
            prev_type = item["unit_type"]
            cursor += 1

        if not buf:
            buf = [expanded[cursor]]
            cursor += 1

        raw_text = "\n".join(x["formatted"] for x in buf)
        chunks.append(
            {
                "start_unit_order": buf[0]["unit_order"],
                "end_unit_order": buf[-1]["unit_order"],
                "start_record_id": buf[0]["record_id"],
                "end_record_id": buf[-1]["record_id"],
                "record_ids": [x["record_id"] for x in buf],
                "speaker_entity_counts": Counter(
                    x["entity_id"] for x in buf if x["entity_id"] is not None
                ),
                "raw_text": raw_text,
                "char_count": len(raw_text),
                "voice_category": None,
            }
        )

        if cursor >= n:
            break

        step_back = min(overlap_lines, max(0, len(buf) - 1))
        overlap_start = cursor - step_back
        while overlap_start < cursor:
            ov_len = sum(len(expanded[k]["formatted"]) + 1 for k in range(overlap_start, cursor))
            if ov_len <= 260 and overlap_start > idx:
                break
            overlap_start += 1
        idx = max(idx + 1, overlap_start)

    return chunks


def _build_entity_matchers(
    ledger_conn: sqlite3.Connection,
) -> tuple[dict[str, str], dict[str, set[str]], dict[str, list[str]], dict[str, str]]:
    """从 ledger.db 加载全量实体名与无歧义高频别名，并按 merged_into_entity_id 归一化。"""
    entity_all_terms: dict[str, list[str]] = defaultdict(list)
    alias_to_eids: dict[str, set[str]] = defaultdict(set)

    ent_cols = {row[1] for row in ledger_conn.execute("PRAGMA table_info(entities)").fetchall()}
    has_merged = "merged_into_entity_id" in ent_cols
    raw_merges: dict[str, str] = {}

    query_sql = (
        "SELECT entity_id, canonical_name_cn, names_json, merged_into_entity_id FROM entities"
        if has_merged
        else "SELECT entity_id, canonical_name_cn, names_json, NULL FROM entities"
    )
    rows = ledger_conn.execute(query_sql).fetchall()
    for eid, _cname, _names_raw, merged_to in rows:
        if merged_to and str(merged_to) != str(eid):
            raw_merges[str(eid)] = str(merged_to)

    def resolve_eid(eid: str) -> str:
        cur = eid
        for _ in range(5):
            nxt = raw_merges.get(cur)
            if not nxt or nxt == cur:
                break
            cur = nxt
        return cur

    redirect_map = {str(r[0]): resolve_eid(str(r[0])) for r in rows}

    for raw_eid, cname, names_raw, _merged_to in rows:
        eid = redirect_map.get(str(raw_eid), str(raw_eid))
        terms: list[str] = [str(cname)]
        try:
            nd = json.loads(names_raw)
            terms.extend(str(v) for v in nd.values() if isinstance(v, str) and v.strip())
        except json.JSONDecodeError:
            pass
        entity_all_terms[eid].extend(terms)
        for t in terms:
            norm = t.strip().lower()
            if len(norm) >= 2 and not norm.isdigit():
                alias_to_eids[norm].add(eid)

    for alias_text, raw_eid in ledger_conn.execute(
        "SELECT alias_text, entity_id FROM entity_aliases"
    ).fetchall():
        eid = redirect_map.get(str(raw_eid), str(raw_eid))
        cleaned = str(alias_text).strip()
        if cleaned:
            entity_all_terms[eid].append(cleaned)
            norm = cleaned.lower()
            if len(norm) >= 2 and not norm.isdigit():
                alias_to_eids[norm].add(eid)

    unambiguous = {k: next(iter(v)) for k, v in alias_to_eids.items() if len(v) == 1}
    dedup_terms = {eid: sorted(set(t_list)) for eid, t_list in entity_all_terms.items()}
    return unambiguous, alias_to_eids, dedup_terms, redirect_map


def _sync_tag_registry_to_index(
    ledger_conn: sqlite3.Connection,
    idx_conn: sqlite3.Connection,
    tag_registry_path: Path | None,
) -> str:
    rows: list[tuple[Any, ...]] = []
    version = "2.0"
    has_reg = (
        ledger_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_registry'"
        ).fetchone()
        is not None
    )
    if has_reg:
        rows = ledger_conn.execute(
            """
            SELECT tag_name, namespace, display_name_cn, description_cn,
                   value_type, ui_priority, default_value_json,
                   searchable, display_mode, deprecated_alias, status
            FROM tag_registry
            """
        ).fetchall()
    if not rows and tag_registry_path and tag_registry_path.exists():
        payload = yaml.safe_load(tag_registry_path.read_text(encoding="utf-8")) or {}
        version = str(payload.get("schema_version") or "2.0")
        for item in payload.get("tags") or []:
            tname = str(item["tag_name"])
            rows.append(
                (
                    tname,
                    str(item.get("namespace") or tname.split(".", 1)[0]),
                    str(item.get("display_name_cn") or tname),
                    str(item.get("description_cn") or ""),
                    str(item.get("value_type") or "string"),
                    int(item.get("ui_priority", 50)),
                    str(item.get("default_value_json", "null")),
                    1 if item.get("searchable", True) else 0,
                    str(item.get("display_mode") or "inline_badge"),
                    item.get("deprecated_alias"),
                    str(item.get("status") or "active"),
                )
            )
    if rows:
        idx_conn.executemany(
            """
            INSERT OR REPLACE INTO tag_registry (
                tag_name, namespace, display_name_cn, description_cn,
                value_type, ui_priority, default_value_json,
                searchable, display_mode, deprecated_alias, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    now = utc_now_iso()
    for k, v in (
        ("schema_version", "2.0"),
        ("db_role", "index_p1"),
        ("tag_registry_version", version),
    ):
        idx_conn.execute(
            "INSERT OR REPLACE INTO db_meta (key, value, updated_at) VALUES (?, ?, ?)",
            (k, v, now),
        )
    return version


def _load_active_assertions(
    ledger_conn: sqlite3.Connection,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    doc_a: dict[str, dict[str, Any]] = defaultdict(dict)
    sec_a: dict[str, dict[str, Any]] = defaultdict(dict)
    unit_a: dict[str, dict[str, Any]] = defaultdict(dict)

    has_tbl = (
        ledger_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_assertions'"
        ).fetchone()
        is not None
    )
    if not has_tbl:
        return doc_a, sec_a, unit_a

    rows = ledger_conn.execute(
        """
        SELECT target_table, target_id, tag_name, tag_value_json
        FROM tag_assertions
        WHERE active = 1
        ORDER BY priority ASC, updated_at ASC, assertion_id ASC
        """
    ).fetchall()
    for tbl, tid, tname, tval_raw in rows:
        try:
            val = json.loads(tval_raw)
        except json.JSONDecodeError:
            val = tval_raw
        if tbl == "documents":
            doc_a[str(tid)][str(tname)] = val
        elif tbl == "sections":
            sec_a[str(tid)][str(tname)] = val
        elif tbl == "raw_units":
            unit_a[str(tid)][str(tname)] = val
    return doc_a, sec_a, unit_a


def _load_enrichments_cache(enrichments_path: Path | None) -> dict[str, dict[str, Any]]:
    cache: dict[str, dict[str, Any]] = {}
    if not enrichments_path or not enrichments_path.exists():
        return cache
    uri = f"file:{enrichments_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        has_tbl = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunk_enrichments'"
            ).fetchone()
            is not None
        )
        if not has_tbl:
            return cache
        for (
            r_hash,
            eids_raw,
            j_tokens,
            c_summary,
            c_kw_raw,
            m_tag,
            enr_ver,
        ) in conn.execute(
            """
            SELECT raw_hash, entity_ids_json, jieba_tokens,
                   chunk_summary, chunk_keywords_json, model_tag, enrich_version
            FROM chunk_enrichments
            """
        ).fetchall():
            cache[str(r_hash)] = {
                "entity_ids_json": str(eids_raw or "[]"),
                "jieba_tokens": str(j_tokens or ""),
                "chunk_summary": str(c_summary or ""),
                "chunk_keywords_json": str(c_kw_raw or "[]"),
                "model_tag": str(m_tag or ""),
                "enrich_version": str(enr_ver or "1"),
            }
    finally:
        conn.close()
    return cache


def _load_entity_canon_names(repo_root: Path, index_path: Path) -> dict[str, str]:
    candidates = [
        repo_root / "data" / "ledger.db",
        repo_root / "cartridges" / "official_canon" / "ledger.db",
        index_path,
    ]
    raw_names: dict[str, str] = {}
    redirects: dict[str, str] = {}
    for db_p in candidates:
        if not db_p.exists():
            continue
        conn = sqlite3.connect(f"file:{db_p.resolve().as_posix()}?mode=ro", uri=True)
        try:
            has_ent = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entities'"
                ).fetchone()
                is not None
            )
            if not has_ent:
                continue
            cols = {r[1] for r in conn.execute("PRAGMA table_info(entities)").fetchall()}
            if "merged_into_entity_id" in cols:
                rows = conn.execute(
                    "SELECT entity_id, canonical_name_cn, merged_into_entity_id FROM entities"
                ).fetchall()
            else:
                rows = [
                    (r[0], r[1], None)
                    for r in conn.execute(
                        "SELECT entity_id, canonical_name_cn FROM entities"
                    ).fetchall()
                ]
            for eid, cname, merged_to in rows:
                eid_s = str(eid)
                if cname:
                    raw_names[eid_s] = str(cname)
                if merged_to:
                    redirects[eid_s] = str(merged_to)
            if raw_names:
                break
        finally:
            conn.close()

    resolved: dict[str, str] = {}
    for eid in raw_names:
        cur = eid
        seen = {cur}
        while cur in redirects and redirects[cur] not in seen:
            cur = redirects[cur]
            seen.add(cur)
        resolved[eid] = raw_names.get(cur) or raw_names[eid]
    return resolved


def _load_doc_statuses(repo_root: Path) -> dict[str, str]:
    for db_p in (
        repo_root / "data" / "ledger.db",
        repo_root / "cartridges" / "official_canon" / "ledger.db",
    ):
        if not db_p.exists():
            continue
        conn = sqlite3.connect(f"file:{db_p.resolve().as_posix()}?mode=ro", uri=True)
        try:
            has_doc = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents'"
                ).fetchone()
                is not None
            )
            if not has_doc:
                continue
            return {
                str(did): str(st or "active")
                for did, st in conn.execute("SELECT doc_id, status FROM documents").fetchall()
            }
        finally:
            conn.close()
    return {}
