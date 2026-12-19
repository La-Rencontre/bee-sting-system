"""双库初始化、只读隔离挂载、JS-JSON 安全解码与告警日志工具。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

SCHEMA_DIR = Path(__file__).resolve().parent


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
    """计算与可变标签/状态正交的内容寻址 raw_hash（仅依赖不可变原文事实）。"""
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
    """计算正交于原生主键的嵌入与增强缓存摘要（仅由增强产物决定）。"""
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


def extract_first_json(text: str, marker: str | None = None) -> Any:
    """从包含 JS 包装语句的字符串中精确解码首个完整 JSON 对象或数组。"""
    search_from = 0
    if marker:
        idx = text.find(marker)
        if idx == -1:
            raise ValueError(f"未找到指定 JS 标记: {marker}")
        search_from = idx + len(marker)

    pos_obj = text.find("{", search_from)
    pos_arr = text.find("[", search_from)
    candidates = [p for p in (pos_obj, pos_arr) if p != -1]
    if not candidates:
        raise ValueError("目标文本中未包含 JSON 对象或数组起始符号")
    start = min(candidates)
    decoder = json.JSONDecoder()
    obj, _ = decoder.raw_decode(text, start)
    return obj


def _remove_sqlite_bundle(db_path: Path) -> None:
    """在重建数据库时清理主库及伴生 WAL/SHM 文件。"""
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


def init_ledger_db(db_path: Path, recreate: bool = False) -> sqlite3.Connection:
    """初始化 ledger.db 并启用 WAL 与外键约束。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if recreate:
        _remove_sqlite_bundle(db_path)

    conn = sqlite3.connect(str(db_path))
    schema_sql = (SCHEMA_DIR / "ledger_schema.sql").read_text(encoding="utf-8")
    conn.executescript(schema_sql)
    # 兼容存量库增量打开时的实体合并字段补列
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


def init_enrichments_db(db_path: Path, recreate: bool = False) -> sqlite3.Connection:
    """初始化按 raw_hash / image_sha256 内容寻址的独立增强附属库。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if recreate:
        _remove_sqlite_bundle(db_path)

    conn = sqlite3.connect(str(db_path))
    schema_sql = (SCHEMA_DIR / "enrichments_schema.sql").read_text(encoding="utf-8")
    conn.executescript(schema_sql)
    conn.execute("PRAGMA journal_mode = WAL;")
    write_db_meta(conn, {"schema_version": "2.0", "db_role": "enrichments"}, commit=False)
    conn.commit()
    return conn


def init_staging_db(db_path: Path, recreate: bool = False) -> sqlite3.Connection:
    """初始化 staging.db 隔离提案暂存库。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if recreate:
        _remove_sqlite_bundle(db_path)

    conn = sqlite3.connect(str(db_path))
    schema_sql = (SCHEMA_DIR / "staging_schema.sql").read_text(encoding="utf-8")
    conn.executescript(schema_sql)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.commit()
    return conn


def open_ledger_readonly(db_path: Path) -> sqlite3.Connection:
    """强制以 ?mode=ro 只读 URI 打开底账，物理禁止一切写入操作。"""
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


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


def upsert_external_id_map(
    conn: sqlite3.Connection,
    *,
    external_source: str,
    external_id: str,
    internal_table: str,
    internal_id: str,
    meta: dict[str, Any] | None = None,
    commit: bool = False,
) -> None:
    """记录外部系统主键到内部规范 ID 的解耦映射。"""
    conn.execute(
        """
        INSERT INTO external_id_map (
            external_source, external_id, internal_table, internal_id, meta_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(external_source, external_id, internal_table) DO UPDATE SET
            internal_id = excluded.internal_id,
            meta_json = excluded.meta_json
        """,
        (
            external_source,
            external_id,
            internal_table,
            internal_id,
            json.dumps(meta or {}, ensure_ascii=False),
            utc_now_iso(),
        ),
    )
    if commit:
        conn.commit()


def upsert_tag_assertion(
    conn: sqlite3.Connection,
    *,
    assertion_id: str,
    target_table: str,
    target_id: str,
    tag_name: str,
    tag_value: Any,
    source: str,
    priority: int = 50,
    active: int = 1,
    reason: str = "",
    commit: bool = False,
) -> None:
    """写入或更新非破坏性标签断言（tag_assertions），不覆盖不可变原文列。"""
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO tag_assertions (
            assertion_id, target_table, target_id, tag_name, tag_value_json,
            source, priority, active, reason, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(assertion_id) DO UPDATE SET
            target_table = excluded.target_table,
            target_id = excluded.target_id,
            tag_name = excluded.tag_name,
            tag_value_json = excluded.tag_value_json,
            source = excluded.source,
            priority = excluded.priority,
            active = excluded.active,
            reason = excluded.reason,
            updated_at = excluded.updated_at
        """,
        (
            assertion_id,
            target_table,
            target_id,
            tag_name,
            json.dumps(tag_value, ensure_ascii=False),
            source,
            int(priority),
            int(active),
            reason,
            now,
            now,
        ),
    )
    if commit:
        conn.commit()


def _ensure_tag_registry_14_cols(conn: sqlite3.Connection) -> None:
    """兼容旧库：补齐 tag_registry 运行时反射治理三列。"""
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(tag_registry)").fetchall()}
    if not cols:
        return
    for col_name, col_decl in (
        ("llm_handling_rule", "TEXT NOT NULL DEFAULT ''"),
        ("disclosure_required", "INTEGER NOT NULL DEFAULT 0"),
        ("allowed_values_json", "TEXT NOT NULL DEFAULT '[]'"),
    ):
        if col_name not in cols:
            conn.execute(f"ALTER TABLE tag_registry ADD COLUMN {col_name} {col_decl}")


def _serialize_allowed_values(item: dict[str, Any]) -> str:
    raw = item.get("allowed_values_json")
    if isinstance(raw, str) and raw.strip():
        return raw
    vals = item.get("allowed_values")
    if isinstance(vals, list):
        return json.dumps(vals, ensure_ascii=False)
    return "[]"


def load_tag_registry(conn: sqlite3.Connection, registry_yaml_path: Path) -> int:
    """将 config/tag_registry.yaml 的完整 14 列语义契约同步至 tag_registry 表。"""
    if not registry_yaml_path.exists():
        return 0
    _ensure_tag_registry_14_cols(conn)
    payload = yaml.safe_load(registry_yaml_path.read_text(encoding="utf-8")) or {}
    tags = payload.get("tags") or []
    schema_version = str(payload.get("schema_version") or "2.0")
    loaded = 0
    for item in tags:
        tag_name = str(item["tag_name"])
        conn.execute(
            """
            INSERT INTO tag_registry (
                tag_name, namespace, display_name_cn, description_cn,
                value_type, ui_priority, default_value_json,
                searchable, display_mode, deprecated_alias, status,
                llm_handling_rule, disclosure_required, allowed_values_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tag_name) DO UPDATE SET
                namespace = excluded.namespace,
                display_name_cn = excluded.display_name_cn,
                description_cn = excluded.description_cn,
                value_type = excluded.value_type,
                ui_priority = excluded.ui_priority,
                default_value_json = excluded.default_value_json,
                searchable = excluded.searchable,
                display_mode = excluded.display_mode,
                deprecated_alias = excluded.deprecated_alias,
                status = excluded.status,
                llm_handling_rule = excluded.llm_handling_rule,
                disclosure_required = excluded.disclosure_required,
                allowed_values_json = excluded.allowed_values_json
            """,
            (
                tag_name,
                str(item.get("namespace") or tag_name.split(".", 1)[0]),
                str(item.get("display_name_cn") or tag_name),
                str(item.get("description_cn") or ""),
                str(item.get("value_type") or "string"),
                int(item.get("ui_priority", 50)),
                str(item.get("default_value_json", "null")),
                1 if item.get("searchable", True) else 0,
                str(item.get("display_mode") or "inline_badge"),
                item.get("deprecated_alias"),
                str(item.get("status") or "active"),
                str(item.get("llm_handling_rule") or ""),
                1 if item.get("disclosure_required", False) else 0,
                _serialize_allowed_values(item),
            ),
        )
        loaded += 1
    write_db_meta(conn, {"tag_registry_version": schema_version}, commit=False)
    conn.commit()
    return loaded


def load_known_retcons(
    conn: sqlite3.Connection,
    retcons_yaml_path: Path,
    *,
    warnings: WarningLogger | None = None,
) -> int:
    """将 config/known_retcons.yaml 中的预置吃书关系导入 retcon_links 表并校验锚点状态。"""
    if not retcons_yaml_path.exists():
        return 0
    payload = yaml.safe_load(retcons_yaml_path.read_text(encoding="utf-8")) or {}
    entries = payload.get("entries") or []
    has_raw_units = False
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM raw_units").fetchone()
        has_raw_units = bool(cnt and int(cnt[0]) > 0)
    except sqlite3.Error:
        has_raw_units = False

    inserted = 0
    for item in entries:
        retcon_id = str(item["retcon_id"])
        old_rid = str(item["old_record_id"])
        new_rid = str(item["new_record_id"])
        meta = {
            k: v
            for k, v in item.items()
            if k
            not in {
                "retcon_id",
                "topic",
                "old_record_id",
                "new_record_id",
                "old_canon_tier",
                "new_canon_tier",
                "summary",
                "status",
            }
        }
        unresolved: list[str] = []
        for role_name, rid in (("old_record_id", old_rid), ("new_record_id", new_rid)):
            if rid.endswith(":pending_ocr") or ":pending_" in rid:
                unresolved.append(f"{role_name}:{rid}")
            elif has_raw_units:
                row = conn.execute(
                    "SELECT 1 FROM raw_units WHERE record_id = ?", (rid,)
                ).fetchone()
                if row is None:
                    unresolved.append(f"{role_name}:{rid}")
        if unresolved:
            meta["anchor_resolution_status"] = "pending_resolution"
            meta["unresolved_anchors"] = unresolved
            if warnings is not None:
                warnings.warn(
                    "known_retcons",
                    "unresolved_retcon_anchor",
                    f"吃书记录 {retcon_id} 存在未解析锚点: {', '.join(unresolved)}",
                    source_path=str(retcons_yaml_path),
                    details={"retcon_id": retcon_id, "unresolved": unresolved},
                )
        else:
            meta["anchor_resolution_status"] = "resolved"

        conn.execute(
            """
            INSERT OR REPLACE INTO retcon_links (
                retcon_id, topic, old_record_id, new_record_id,
                old_canon_tier, new_canon_tier, summary, status, meta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                retcon_id,
                str(item["topic"]),
                old_rid,
                new_rid,
                int(item["old_canon_tier"]),
                int(item["new_canon_tier"]),
                str(item.get("summary", "")),
                str(item.get("status", "confirmed")),
                json.dumps(meta, ensure_ascii=False),
            ),
        )
        append_changelog(conn, "retcon_links", retcon_id, "upsert")
        inserted += 1
    conn.commit()
    return inserted


class WarningLogger:
    """将 ETL 异常、编码降级、噪音剥离与跳过信息写入 JSONL 日志（支持无路径纯内存模式）。"""

    def __init__(self, log_path: Path | None = None, reset: bool = False) -> None:
        self.log_path = log_path
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            if reset and self.log_path.exists():
                self.log_path.unlink()
        self.count = 0
        self.entries: list[dict[str, Any]] = []

    def warn(
        self,
        stage: str,
        code: str,
        message: str,
        *,
        source_path: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        """追加一条结构化 ETL 告警记录。"""
        entry = {
            "ts": utc_now_iso(),
            "stage": stage,
            "code": code,
            "message": message,
            "source_path": source_path,
            "details": details or {},
        }
        self.entries.append(entry)
        if self.log_path is not None:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.count += 1
