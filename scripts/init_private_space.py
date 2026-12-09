"""初始化或写入路线 A 私有动态空间（cartridges/private_notes/）。

严格红线：
- 任何对官方正史的引用或热覆写断言，严禁锚定派生层 chunk_id；
  仅允许锚定不可变底账锚点（documents / sections / raw_units）。
- 默认 canon_tier=50（社区/私人推论层级），物理隔离于 official_canon。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jieba

from gfl_compiler.db.sqlite_store import init_ledger_db
from gfl_compiler.ingest import resolve_space_ledger_path
from gfl_compiler.projector.projector_p1 import INDEX_P1_SCHEMA

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SPACE_DIR = REPO_ROOT / "cartridges" / "private_notes"
ALLOWED_ANCHOR_TABLES = frozenset({"documents", "sections", "raw_units"})

PRIVATE_LEDGER_SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS db_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    work TEXT NOT NULL DEFAULT 'private_note',
    doc_type TEXT NOT NULL DEFAULT 'private_note',
    title_cn TEXT NOT NULL,
    canon_tier INTEGER NOT NULL DEFAULT 50,
    lang_primary TEXT NOT NULL DEFAULT 'zh-CN',
    status TEXT NOT NULL DEFAULT 'active',
    source_path TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS sections (
    section_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    section_order INTEGER NOT NULL,
    title_cn TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (doc_id) REFERENCES documents (doc_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS raw_units (
    record_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    section_id TEXT NOT NULL,
    unit_order INTEGER NOT NULL,
    unit_type TEXT NOT NULL DEFAULT 'note',
    speaker_raw TEXT,
    entity_id TEXT,
    choice_target_order INTEGER,
    lang_primary TEXT NOT NULL DEFAULT 'zh-CN',
    text_primary TEXT NOT NULL,
    translations_json TEXT NOT NULL DEFAULT '{}',
    story_year_hint INTEGER,
    canon_tier INTEGER NOT NULL DEFAULT 50,
    status TEXT NOT NULL DEFAULT 'active',
    index_in_rag INTEGER NOT NULL DEFAULT 1,
    FOREIGN KEY (doc_id) REFERENCES documents (doc_id) ON DELETE CASCADE,
    FOREIGN KEY (section_id) REFERENCES sections (section_id) ON DELETE CASCADE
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

CREATE TABLE IF NOT EXISTS tag_assertions (
    assertion_id TEXT PRIMARY KEY,
    target_table TEXT NOT NULL,
    target_id TEXT NOT NULL,
    tag_name TEXT NOT NULL,
    tag_value_json TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'user_note',
    priority INTEGER NOT NULL DEFAULT 90,
    active INTEGER NOT NULL DEFAULT 1,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_priv_tag_target
    ON tag_assertions (target_table, target_id, active);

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

CREATE INDEX IF NOT EXISTS idx_priv_open_cases_status
    ON open_cases (status, priority DESC, updated_at DESC);
"""

PRIVATE_INDEX_SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS db_meta (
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
    status TEXT NOT NULL DEFAULT 'active',
    llm_handling_rule TEXT NOT NULL DEFAULT '',
    disclosure_required INTEGER NOT NULL DEFAULT 0,
    allowed_values_json TEXT NOT NULL DEFAULT '[]'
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
    space_id TEXT NOT NULL DEFAULT 'private_notes',
    raw_hash TEXT NOT NULL,
    embed_hash TEXT NOT NULL,
    canon_tier INTEGER NOT NULL DEFAULT 50,
    status TEXT NOT NULL DEFAULT 'active',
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
    PRIMARY KEY (chunk_id, entity_id, role)
);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5 (
    chunk_id UNINDEXED,
    title_seg,
    entities_seg,
    body_seg,
    tokenize = 'unicode61'
);
"""

PRESET_USER_TAGS: tuple[dict[str, Any], ...] = (
    {
        "tag_name": "user.theory_confidence",
        "namespace": "user",
        "display_name_cn": "考据推论置信度",
        "description_cn": "用户在私有动态空间为官史条目或个人推论标注的可信评级",
        "value_type": "string",
        "ui_priority": 95,
        "default_value_json": '"medium"',
        "searchable": 1,
        "display_mode": "inline_badge",
        "deprecated_alias": None,
        "status": "active",
        "llm_handling_rule": (
            "该标签来自私有动态空间用户热覆写断言，不代表官方正史变更；"
            "输出推论时必须如实标明其来源为 private_notes 用户自定义评级。"
        ),
        "disclosure_required": 1,
        "allowed_values_json": '["high", "medium", "low", "speculative"]',
    },
    {
        "tag_name": "user.bookmark_group",
        "namespace": "user",
        "display_name_cn": "私有收藏分组",
        "description_cn": "用户自定义的跨作剧情考据专题书签分组名称",
        "value_type": "string",
        "ui_priority": 88,
        "default_value_json": "null",
        "searchable": 1,
        "display_mode": "inline_badge",
        "deprecated_alias": None,
        "status": "active",
        "llm_handling_rule": "作为用户的个人研究书签分组展示，用于辅助梳理跨作线索关联。",
        "disclosure_required": 0,
        "allowed_values_json": "[]",
    },
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _jieba_seg(text: str) -> str:
    return " ".join(tok.strip() for tok in jieba.cut_for_search(text) if tok.strip())


def _validate_immutable_anchor_refs(anchor_refs: list[dict[str, Any]] | list[str]) -> None:
    """严禁悬案观察簿或跨空间引用持久化保存派生层 chunk_id。"""
    for ref in anchor_refs:
        if isinstance(ref, dict):
            if "chunk_id" in ref or ref.get("target_table") == "chunks":
                raise ValueError(
                    "悬案锚点严禁引用派生层 chunk_id，请改用 doc_id/section_id/record_id"
                )
            for val in ref.values():
                sval = str(val).lower()
                if ":chk:" in sval or sval.startswith("chk_"):
                    raise ValueError(f"悬案锚点检测到疑似 chunk_id ({val})，已拦截")
        elif isinstance(ref, str):
            low = ref.lower()
            if ":chk:" in low or low.startswith("chk_") or "chunk_id" in low:
                raise ValueError(f"悬案锚点严禁引用派生层 chunk_id: {ref}")


def upsert_open_case(
    space_dir: Path,
    *,
    case_id: str,
    title: str,
    summary_cn: str,
    involved_entity_ids: list[str] | None = None,
    anchor_refs: list[dict[str, Any]] | list[str] | None = None,
    hypotheses: list[dict[str, Any]] | list[str] | None = None,
    status: str = "open",
    priority: int = 50,
) -> dict[str, Any]:
    """向可写动态空间写入或更新悬案观察簿条目（严禁写入 official_canon）。"""
    if status not in {"open", "monitoring", "resolved", "archived"}:
        raise ValueError(f"非法悬案状态: {status}")
    refs = list(anchor_refs or [])
    _validate_immutable_anchor_refs(refs)
    ts = _now_iso()
    ledger_path = resolve_space_ledger_path(space_dir)
    lconn = sqlite3.connect(str(ledger_path))
    try:
        lconn.executescript(PRIVATE_LEDGER_SCHEMA)
        existing = lconn.execute(
            "SELECT created_at FROM open_cases WHERE case_id = ?", (case_id,)
        ).fetchone()
        created_at = str(existing[0]) if existing else ts
        lconn.execute(
            """
            INSERT OR REPLACE INTO open_cases (
                case_id, title, summary_cn, involved_entity_ids_json,
                anchor_refs_json, hypotheses_json, status, priority,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                case_id,
                title,
                summary_cn,
                json.dumps(list(involved_entity_ids or []), ensure_ascii=False),
                json.dumps(refs, ensure_ascii=False),
                json.dumps(list(hypotheses or []), ensure_ascii=False),
                status,
                int(priority),
                created_at,
                ts,
            ),
        )
        lconn.commit()
    finally:
        lconn.close()
    return {"case_id": case_id, "status": status, "updated_at": ts}


def init_private_space(
    space_dir: Path = DEFAULT_SPACE_DIR,
    *,
    space_id: str = "private_notes",
    display_name: str = "私有动态考据笔记空间",
    recreate: bool = False,
) -> Path:
    """初始化可写私有动态空间（manifest.json + 单一权威 ledger.db + index_p1.db）。"""
    space_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = space_dir / "ledger.db"
    legacy_path = space_dir / "private_ledger.db"
    index_path = space_dir / "index_p1.db"
    manifest_path = space_dir / "manifest.json"

    if recreate:
        for p in (
            ledger_path,
            legacy_path,
            index_path,
            manifest_path,
            Path(f"{ledger_path}-wal"),
            Path(f"{ledger_path}-shm"),
            Path(f"{legacy_path}-wal"),
            Path(f"{legacy_path}-shm"),
            Path(f"{index_path}-wal"),
            Path(f"{index_path}-shm"),
        ):
            if p.exists():
                p.unlink()

    ts = _now_iso()
    lconn = init_ledger_db(ledger_path)
    iconn = sqlite3.connect(str(index_path))
    try:
        iconn.executescript(INDEX_P1_SCHEMA)
        idx_tr_cols = {
            str(r[1]) for r in iconn.execute("PRAGMA table_info(tag_registry)").fetchall()
        }
        for col_name, col_decl in (
            ("llm_handling_rule", "TEXT NOT NULL DEFAULT ''"),
            ("disclosure_required", "INTEGER NOT NULL DEFAULT 0"),
            ("allowed_values_json", "TEXT NOT NULL DEFAULT '[]'"),
        ):
            if col_name not in idx_tr_cols:
                iconn.execute(f"ALTER TABLE tag_registry ADD COLUMN {col_name} {col_decl}")
        for conn in (lconn, iconn):
            conn.execute(
                "INSERT OR REPLACE INTO db_meta (key, value, updated_at) VALUES (?, ?, ?)",
                ("schema_version", "2.0", ts),
            )
            conn.execute(
                "INSERT OR REPLACE INTO db_meta (key, value, updated_at) VALUES (?, ?, ?)",
                ("space_id", space_id, ts),
            )
            for tag in PRESET_USER_TAGS:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO tag_registry (
                        tag_name, namespace, display_name_cn, description_cn,
                        value_type, ui_priority, default_value_json, searchable,
                        display_mode, deprecated_alias, status, llm_handling_rule,
                        disclosure_required, allowed_values_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tag["tag_name"],
                        tag["namespace"],
                        tag["display_name_cn"],
                        tag["description_cn"],
                        tag["value_type"],
                        tag["ui_priority"],
                        tag["default_value_json"],
                        tag["searchable"],
                        tag["display_mode"],
                        tag["deprecated_alias"],
                        tag["status"],
                        tag["llm_handling_rule"],
                        tag["disclosure_required"],
                        tag["allowed_values_json"],
                    ),
                )
        lconn.execute(
            """
            INSERT OR IGNORE INTO open_cases (
                case_id, title, summary_cn, involved_entity_ids_json,
                anchor_refs_json, hypotheses_json, status, priority,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'open', 80, ?, ?)
            """,
            (
                "case:m4a1_lunasia_fragmentation",
                "M4A1、露尼西亚与丹德莱之间的意识分化与回归悬案",
                (
                    "追踪《慢休克》之后 M4A1 本体、露尼西亚融合态与游离 OGAS 意识体丹德莱"
                    "在《追放》时期的各自归宿及衔接留白。"
                ),
                json.dumps(
                    ["person:person-M4A1", "person:person-丹德莱", "person:person-威廉"],
                    ensure_ascii=False,
                ),
                json.dumps(
                    [
                        {
                            "doc_id": "gfl1:main:g1-ep-14",
                            "record_id": "gfl1:main:g1-ep-14:ch000:u00000",
                        },
                    ],
                    ensure_ascii=False,
                ),
                json.dumps(
                    [
                        (
                            "假说 A：丹德莱在《追放》阶段保留部分露尼西亚观测回响，"
                            "但不再等同于完整 M4A1 人格。"
                        ),
                        (
                            "假说 B：M4A1 主体于柏林-法兰克福事件后处于坍塌高层观测量子锁定状态，"
                            "待后续正史回收。"
                        ),
                    ],
                    ensure_ascii=False,
                ),
                ts,
                ts,
            ),
        )
        lconn.commit()
        iconn.commit()
    finally:
        lconn.close()
        iconn.close()

    manifest = {
        "schema_version": "2.0",
        "min_engine_version": "0.1.0",
        "space_id": space_id,
        "display_name": display_name,
        "mode": "readwrite",
        "default_canon_tier": 50,
        "ledger_db": "ledger.db",
        "index_p1_db": "index_p1.db",
        "created_at": ts,
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return space_dir


def add_private_tag_assertion(
    space_dir: Path,
    *,
    target_table: str,
    target_id: str,
    tag_name: str,
    tag_value: Any,
    reason: str = "",
    priority: int = 90,
    source: str = "user_note",
    assertion_id: str | None = None,
) -> str:
    """向私有空间写入针对官方或私有不可变锚点（doc_id/section_id/record_id）的非破坏性热覆写断言。"""
    if target_table not in ALLOWED_ANCHOR_TABLES:
        raise ValueError(
            f"跨空间断言严禁锚定派生层 ({target_table})，仅允许 {sorted(ALLOWED_ANCHOR_TABLES)}"
        )
    ts = _now_iso()
    aid = assertion_id or f"priv_tag:{_sha256_text(f'{target_table}:{target_id}:{tag_name}')[:16]}"
    val_json = json.dumps(tag_value, ensure_ascii=False)
    lconn = sqlite3.connect(str(resolve_space_ledger_path(space_dir)))
    try:
        lconn.execute(
            """
            INSERT OR REPLACE INTO tag_assertions (
                assertion_id, target_table, target_id, tag_name, tag_value_json,
                source, priority, active, reason, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (aid, target_table, target_id, tag_name, val_json, source, priority, reason, ts, ts),
        )
        lconn.commit()
    finally:
        lconn.close()
    return aid


def add_private_note(
    space_dir: Path,
    *,
    note_id: str,
    title_cn: str,
    text: str,
    section_title_cn: str = "个人考据备忘",
    linked_ref: str = "",
    tags: dict[str, Any] | None = None,
    space_id: str = "private_notes",
) -> dict[str, str]:
    """向私有空间写入一条个人考据笔记并同步投影至私有 FTS5 索引（默认 canon_tier=50）。"""
    doc_id = f"{space_id}:doc:{note_id}"
    sec_id = f"{space_id}:sec:{note_id}"
    rec_id = f"{space_id}:rec:{note_id}:001"
    chunk_id = f"{space_id}:chk:{note_id}:001"
    raw_hash = _sha256_text(text)
    embed_hash = _sha256_text(f"{space_id}:{raw_hash}")
    facets: dict[str, Any] = {
        "core.work": "private_note",
        "core.doc_type": "private_note",
        "core.title_cn": title_cn,
        "core.section_title_cn": section_title_cn,
        "core.lang_primary": "zh-CN",
        "sys.space_id": space_id,
    }
    if linked_ref:
        facets["user.linked_anchor"] = linked_ref
    if tags:
        facets.update(tags)

    lconn = sqlite3.connect(str(resolve_space_ledger_path(space_dir)))
    iconn = sqlite3.connect(str(space_dir / "index_p1.db"))
    try:
        lconn.execute(
            """
            INSERT OR REPLACE INTO documents (
                doc_id, work, doc_type, title_cn, canon_tier, lang_primary, status, source_path
            ) VALUES (?, 'private_note', 'private_note', ?, 50, 'zh-CN', 'active', ?)
            """,
            (doc_id, title_cn, f"notes/{note_id}.md"),
        )
        lconn.execute(
            """
            INSERT OR REPLACE INTO sections (section_id, doc_id, section_order, title_cn)
            VALUES (?, ?, 1, ?)
            """,
            (sec_id, doc_id, section_title_cn),
        )
        lconn.execute(
            """
            INSERT OR REPLACE INTO raw_units (
                record_id, doc_id, section_id, unit_order, unit_type,
                lang_primary, text_primary, canon_tier, status, index_in_rag
            ) VALUES (?, ?, ?, 1, 'note', 'zh-CN', ?, 50, 'active', 1)
            """,
            (rec_id, doc_id, sec_id, text),
        )
        lconn.commit()

        facets_json = json.dumps(facets, ensure_ascii=False)
        iconn.execute(
            """
            INSERT OR REPLACE INTO chunks (
                chunk_id, doc_id, section_id, chunk_order, start_unit_order, end_unit_order,
                start_record_id, end_record_id, space_id, raw_hash, embed_hash,
                canon_tier, status, index_in_rag, raw_text, char_count, facets_json
            ) VALUES (?, ?, ?, 1, 1, 1, ?, ?, ?, ?, ?, 50, 'active', 1, ?, ?, ?)
            """,
            (
                chunk_id,
                doc_id,
                sec_id,
                rec_id,
                rec_id,
                space_id,
                raw_hash,
                embed_hash,
                text,
                len(text),
                facets_json,
            ),
        )
        iconn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (chunk_id,))
        iconn.execute(
            "INSERT INTO chunks_fts (chunk_id, title_seg, entities_seg, body_seg) "
            "VALUES (?, ?, ?, ?)",
            (chunk_id, _jieba_seg(f"{title_cn} {section_title_cn}"), "", _jieba_seg(text)),
        )
        iconn.execute(
            """
            INSERT OR REPLACE INTO book_tree_nodes (
                node_id, parent_node_id, node_level, node_order, work, doc_type,
                doc_id, section_id, title_cn, canon_tier, start_chunk_id, end_chunk_id,
                chunk_count, char_count, cg_refs_json, summary_cn
            ) VALUES (
                ?, NULL, 'doc', 1, 'private_note', 'private_note',
                ?, ?, ?, 50, ?, ?, 1, ?, '[]', ?
            )
            """,
            (
                f"{space_id}:node:{note_id}",
                doc_id,
                sec_id,
                title_cn,
                chunk_id,
                chunk_id,
                len(text),
                text[:160],
            ),
        )
        iconn.commit()
    finally:
        lconn.close()
        iconn.close()

    return {"doc_id": doc_id, "section_id": sec_id, "record_id": rec_id, "chunk_id": chunk_id}


def main() -> None:
    """CLI 入口：初始化 cartridges/private_notes/ 私有动态空间。"""
    parser = argparse.ArgumentParser(description="初始化路线 A 私有动态考据空间")
    parser.add_argument("--space-dir", type=Path, default=DEFAULT_SPACE_DIR)
    parser.add_argument("--space-id", type=str, default="private_notes")
    parser.add_argument("--recreate", action="store_true")
    args = parser.parse_args()

    out = init_private_space(
        space_dir=args.space_dir,
        space_id=args.space_id,
        recreate=args.recreate,
    )
    print(json.dumps({"status": "ok", "space_dir": str(out), "space_id": args.space_id}))


if __name__ == "__main__":
    main()
