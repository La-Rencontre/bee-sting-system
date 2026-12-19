"""M2 确定性场景级切片、三维目录外键桥与 SQLite FTS5 投影器 (`data/derived/index_p1.db`)。"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import jieba
import yaml

from gfl_compiler.db.sqlite_store import (
    compute_embed_hash,
    compute_raw_hash,
    open_ledger_readonly,
    utc_now_iso,
)
from gfl_compiler.text_hygiene import is_rag_noise_fragment, normalize_cjk_ocr_spaces

REPO_ROOT = Path(__file__).resolve().parents[5]

INDEX_P1_SCHEMA = """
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


def _split_oversized_text(text: str, max_len: int = 1100) -> list[str]:
    """若单个原子记录超过硬上限，按换行与句末标点无损劈分。"""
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
    """将语音前缀标签聚簇为高层语义大类，供 doc_type='voice' 按类别打包切片。"""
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
    """按语义语音大类分组后打包至 300-800 字（上限 1200 字），消除零散短碎片。"""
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
    """按单条目边界严格切块（每个 codex_entry / 档案条目独立成块，超长再按自然段分割）。"""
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
    """按体裁确定性切分章节原子单元，严禁跨节混合，保证 char_count <= 1200。"""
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

    # 先展开任何超过 HARD_CHAR_LIMIT 的极端单条文本，保持对应 unit_order 与 record_id 溯源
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
            # 兜底单条保护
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

        # 计算向前推进后的安全重叠起点（保证至少前进 1 条且重叠不超过 260 字）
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
            # 过滤纯数字短编号（如 '45'）避免年份数字误判，保留长度 >= 2 非纯数字别名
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
    """将统一语义契约（完整 14 列）同步至 index_p1.db.tag_registry，返回 registry 版本号。"""
    idx_cols = {
        str(r[1]) for r in idx_conn.execute("PRAGMA table_info(tag_registry)").fetchall()
    }
    for col_name, col_decl in (
        ("llm_handling_rule", "TEXT NOT NULL DEFAULT ''"),
        ("disclosure_required", "INTEGER NOT NULL DEFAULT 0"),
        ("allowed_values_json", "TEXT NOT NULL DEFAULT '[]'"),
    ):
        if idx_cols and col_name not in idx_cols:
            idx_conn.execute(f"ALTER TABLE tag_registry ADD COLUMN {col_name} {col_decl}")

    rows: list[tuple[Any, ...]] = []
    version = "2.0"
    has_reg = (
        ledger_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_registry'"
        ).fetchone()
        is not None
    )
    if has_reg:
        lcols = {
            str(r[1]) for r in ledger_conn.execute("PRAGMA table_info(tag_registry)").fetchall()
        }
        has_gov = {
            "llm_handling_rule",
            "disclosure_required",
            "allowed_values_json",
        }.issubset(lcols)
        if has_gov:
            rows = ledger_conn.execute(
                """
                SELECT tag_name, namespace, display_name_cn, description_cn,
                       value_type, ui_priority, default_value_json,
                       searchable, display_mode, deprecated_alias, status,
                       llm_handling_rule, disclosure_required, allowed_values_json
                FROM tag_registry
                """
            ).fetchall()
        else:
            raw_rows = ledger_conn.execute(
                """
                SELECT tag_name, namespace, display_name_cn, description_cn,
                       value_type, ui_priority, default_value_json,
                       searchable, display_mode, deprecated_alias, status
                FROM tag_registry
                """
            ).fetchall()
            rows = [(*r, "", 0, "[]") for r in raw_rows]
    if not rows and tag_registry_path and tag_registry_path.exists():
        payload = yaml.safe_load(tag_registry_path.read_text(encoding="utf-8")) or {}
        version = str(payload.get("schema_version") or "2.0")
        for item in payload.get("tags") or []:
            tname = str(item["tag_name"])
            raw_av = item.get("allowed_values_json")
            if isinstance(raw_av, str) and raw_av.strip():
                av_json = raw_av
            elif isinstance(item.get("allowed_values"), list):
                av_json = json.dumps(item["allowed_values"], ensure_ascii=False)
            else:
                av_json = "[]"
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
                    str(item.get("llm_handling_rule") or ""),
                    1 if item.get("disclosure_required", False) else 0,
                    av_json,
                )
            )
    if rows:
        idx_conn.executemany(
            """
            INSERT OR REPLACE INTO tag_registry (
                tag_name, namespace, display_name_cn, description_cn,
                value_type, ui_priority, default_value_json,
                searchable, display_mode, deprecated_alias, status,
                llm_handling_rule, disclosure_required, allowed_values_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
    """批量加载激活状态的非破坏性标签断言（按 priority 升序叠加，高优先级覆盖低优先级）。"""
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
    """按 ?mode=ro 只读读取内容寻址 enrichments.db 缓存（按 raw_hash 索引）。"""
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


def _jieba_seg(text: str) -> str:
    tokens = [tok.strip() for tok in jieba.cut_for_search(text) if tok.strip()]
    return " ".join(tokens)


def _norm_title_key(title: str) -> str:
    s = re.sub(r"^(?:EP\s*[\d\.]+|第[零一二三四五六七八九十\d]+[章回节])\s*", "", title, flags=re.I)
    return re.sub(r"[\s·・:：\-—_\"'“”‘’《》()（）]+", "", s).lower()


def _percentile(sorted_vals: list[int], q: float) -> int:
    if not sorted_vals:
        return 0
    pos = min(len(sorted_vals) - 1, max(0, int(round((len(sorted_vals) - 1) * q))))
    return sorted_vals[pos]


def project_index_p1(
    *,
    ledger_path: Path,
    out_path: Path,
    jieba_dict_path: Path | None = None,
    stats_path: Path | None = None,
    enrichments_path: Path | None = None,
    tag_registry_path: Path | None = None,
    space_id: str = "official_canon",
) -> dict[str, Any]:
    """从不可变 ledger.db 全量投影至派生 index_p1.db（冻结核心信封 + facets_json + FTS5）。"""
    if jieba_dict_path and jieba_dict_path.exists():
        jieba.load_userdict(str(jieba_dict_path))

    if enrichments_path is None:
        default_enrich = ledger_path.parent / "enrichments" / "enrichments.db"
        if default_enrich.exists():
            enrichments_path = default_enrich
    if tag_registry_path is None:
        tag_registry_path = REPO_ROOT / "config" / "tag_registry.yaml"

    out_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{out_path}{suffix}")
        if p.exists():
            p.unlink()

    ledger_conn = open_ledger_readonly(ledger_path)
    idx_conn = sqlite3.connect(str(out_path))
    idx_conn.executescript(INDEX_P1_SCHEMA)

    try:
        max_seq = ledger_conn.execute("SELECT COALESCE(MAX(seq_id), 0) FROM changelog").fetchone()[
            0
        ]
        _sync_tag_registry_to_index(ledger_conn, idx_conn, tag_registry_path)
        doc_assertions, sec_assertions, unit_assertions = _load_active_assertions(ledger_conn)
        enrich_cache = _load_enrichments_cache(enrichments_path)

        unambiguous_alias, _all_alias_eids, entity_terms, entity_redirect = _build_entity_matchers(
            ledger_conn
        )

        # 读取全部 documents & sections 元数据
        docs_meta: dict[str, dict[str, Any]] = {}
        for r in ledger_conn.execute(
            """
            SELECT doc_id, work, doc_type, title_cn, canon_tier, lang_primary,
                   status, superseded_by, is_primary_in_family, canonical_cluster_id, meta_json
            FROM documents
            """
        ).fetchall():
            try:
                m_obj = json.loads(r[10] or "{}") if r[10] else {}
            except json.JSONDecodeError:
                m_obj = {}
            if not isinstance(m_obj, dict):
                m_obj = {}
            ord_key = (1, 0.0)
            for k_ord in ("display_order", "order", "catalog_index"):
                raw_o = m_obj.get(k_ord)
                if raw_o is not None and str(raw_o).strip() != "":
                    try:
                        ord_key = (0, float(raw_o))
                        break
                    except (TypeError, ValueError):
                        continue
            docs_meta[r[0]] = {
                "doc_id": r[0],
                "work": r[1],
                "doc_type": r[2],
                "title_cn": r[3],
                "canon_tier": r[4],
                "lang_primary": r[5],
                "status": r[6],
                "superseded_by": r[7],
                "is_primary_in_family": r[8],
                "canonical_cluster_id": r[9],
                "order_key": ord_key,
            }

        sections_list = ledger_conn.execute(
            """
            SELECT section_id, doc_id, section_order, title_cn, meta_json
            FROM sections
            ORDER BY doc_id, section_order
            """
        ).fetchall()

        # 流式加载全部 raw_units 并按 section_id 分组保持顺序，实体 ID 归一化至合并目标
        units_by_sec: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for u in ledger_conn.execute(
            """
            SELECT record_id, doc_id, section_id, unit_order, unit_type,
                   speaker_raw, entity_id, text_primary, index_in_rag
            FROM raw_units
            ORDER BY doc_id, section_id, unit_order
            """
        ):
            raw_eid = u[6]
            norm_eid = entity_redirect.get(str(raw_eid), str(raw_eid)) if raw_eid else None
            units_by_sec[u[2]].append(
                {
                    "record_id": u[0],
                    "doc_id": u[1],
                    "section_id": u[2],
                    "unit_order": u[3],
                    "unit_type": u[4],
                    "speaker_raw": u[5],
                    "entity_id": norm_eid,
                    "text_primary": u[7],
                    "index_in_rag": u[8],
                }
            )

        chunk_rows: list[tuple[Any, ...]] = []
        fts_rows: list[tuple[Any, ...]] = []
        chunk_entity_rows: list[tuple[Any, ...]] = []

        sec_chunk_span: dict[str, tuple[str, str, int, int, list[str]]] = {}
        doc_chunk_span: dict[str, list[tuple[str, str, int, int, list[str]]]] = defaultdict(list)
        char_counts: list[int] = []
        chunks_with_entities = 0
        by_work_type: Counter[tuple[str, str]] = Counter()

        enrich_cache_hits = 0
        sec_global_counters: dict[str, int] = defaultdict(int)

        for sec_id, doc_id, sec_order, sec_title, sec_meta_raw in sections_list:
            dmeta = docs_meta.get(doc_id)
            if not dmeta:
                continue
            sec_units = units_by_sec.get(sec_id)
            if not sec_units:
                continue

            try:
                sec_meta = json.loads(sec_meta_raw)
            except json.JSONDecodeError:
                sec_meta = {}
            cg_refs = sec_meta.get("cg_refs") or []

            # 若一个 section 内同时混有 index_in_rag=1 与 0（通常不会，但做防御分组）
            sub_groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
            for u in sec_units:
                sub_groups[int(u["index_in_rag"])].append(u)

            sec_chunks_ids: list[str] = []
            sec_char_sum = 0
            title_seg = _jieba_seg(f"{dmeta['title_cn']} {sec_title}")

            for rag_flag, grp_units in sorted(sub_groups.items()):
                built_chunks = _chunk_units_for_section(dmeta["doc_type"], grp_units)
                for ch in built_chunks:
                    sec_global_counters[sec_id] += 1
                    c_order = sec_global_counters[sec_id]
                    chunk_id = f"{doc_id}:s{sec_order:03d}:c{c_order:03d}"

                    raw_hash = compute_raw_hash(
                        doc_id=doc_id,
                        section_id=sec_id,
                        start_unit_order=ch["start_unit_order"],
                        end_unit_order=ch["end_unit_order"],
                        raw_text=ch["raw_text"],
                    )
                    cached_enr = enrich_cache.get(raw_hash)
                    fts_text = normalize_cjk_ocr_spaces(ch["raw_text"])
                    if cached_enr and cached_enr.get("jieba_tokens"):
                        body_seg = normalize_cjk_ocr_spaces(cached_enr["jieba_tokens"])
                        enrich_cache_hits += 1
                    else:
                        body_seg = _jieba_seg(fts_text)

                    if cached_enr:
                        embed_hash = compute_embed_hash(
                            raw_hash=raw_hash,
                            space_id=space_id,
                            enrich_version=cached_enr["enrich_version"],
                            model_tag=cached_enr["model_tag"],
                            chunk_summary=cached_enr["chunk_summary"],
                            chunk_keywords_json=cached_enr["chunk_keywords_json"],
                        )
                    else:
                        embed_hash = compute_embed_hash(raw_hash=raw_hash, space_id=space_id)

                    seg_tokens = body_seg.split()
                    mention_counts: Counter[str] = Counter()
                    for tok in seg_tokens:
                        eid = unambiguous_alias.get(tok.lower())
                        if eid:
                            mention_counts[eid] += 1

                    # 额外正则捕获特定短编号如 416 / 45姐 / HK416
                    for sp_id, sp_cnt in ch["speaker_entity_counts"].items():
                        chunk_entity_rows.append((chunk_id, sp_id, "speaker", sp_cnt))
                    for m_id, m_cnt in mention_counts.items():
                        chunk_entity_rows.append((chunk_id, m_id, "mentioned", m_cnt))

                    linked_eids = set(ch["speaker_entity_counts"].keys()) | set(
                        mention_counts.keys()
                    )
                    if linked_eids:
                        chunks_with_entities += 1

                    ent_terms_flat: list[str] = []
                    for eid in sorted(linked_eids):
                        ent_terms_flat.extend(entity_terms.get(eid, []))
                    entities_seg = " ".join(sorted(set(ent_terms_flat)))

                    facets: dict[str, Any] = {
                        "core.work": dmeta["work"],
                        "core.doc_type": dmeta["doc_type"],
                        "core.title_cn": dmeta["title_cn"],
                        "core.section_title_cn": sec_title,
                        "core.lang_primary": dmeta["lang_primary"],
                        "sys.index_in_rag": bool(rag_flag),
                        "sys.space_id": space_id,
                        "sys.source_tier": "raw_ledger",
                    }
                    if dmeta.get("superseded_by"):
                        facets["core.superseded_by"] = dmeta["superseded_by"]
                    if dmeta.get("canonical_cluster_id"):
                        facets["core.canonical_cluster_id"] = dmeta["canonical_cluster_id"]
                    if cg_refs:
                        facets["lore.cg_refs"] = cg_refs
                    if linked_eids:
                        facets["lore.entity_ids"] = sorted(linked_eids)
                    if ch.get("voice_category"):
                        facets["lore.voice_category"] = ch["voice_category"]

                    if doc_id in doc_assertions:
                        facets.update(doc_assertions[doc_id])
                    if sec_id in sec_assertions:
                        facets.update(sec_assertions[sec_id])
                    for rid in ch.get("record_ids") or ():
                        if rid in unit_assertions:
                            facets.update(unit_assertions[rid])

                    is_noise = is_rag_noise_fragment(
                        ch["raw_text"], doc_type=str(dmeta["doc_type"])
                    )
                    effective_rag = (
                        1 if (bool(facets.get("sys.index_in_rag", True)) and not is_noise) else 0
                    )

                    chunk_rows.append(
                        (
                            chunk_id,
                            doc_id,
                            sec_id,
                            c_order,
                            ch["start_unit_order"],
                            ch["end_unit_order"],
                            ch["start_record_id"],
                            ch["end_record_id"],
                            space_id,
                            raw_hash,
                            embed_hash,
                            dmeta["canon_tier"],
                            dmeta["status"],
                            effective_rag,
                            ch["raw_text"],
                            ch["char_count"],
                            json.dumps(facets, ensure_ascii=False),
                        )
                    )
                    fts_rows.append((chunk_id, title_seg, entities_seg, body_seg))

                    sec_chunks_ids.append(chunk_id)
                    sec_char_sum += ch["char_count"]
                    char_counts.append(ch["char_count"])
                    by_work_type[(dmeta["work"], dmeta["doc_type"])] += 1

            if sec_chunks_ids:
                sec_chunk_span[sec_id] = (
                    sec_chunks_ids[0],
                    sec_chunks_ids[-1],
                    len(sec_chunks_ids),
                    sec_char_sum,
                    cg_refs,
                )
                doc_chunk_span[doc_id].append(
                    (
                        sec_chunks_ids[0],
                        sec_chunks_ids[-1],
                        len(sec_chunks_ids),
                        sec_char_sum,
                        cg_refs,
                    )
                )

        # 构建四层三维目录树: work -> doc_type -> doc -> section
        tree_rows: list[tuple[Any, ...]] = []
        work_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for dm in docs_meta.values():
            if dm["doc_id"] in doc_chunk_span:
                work_groups[dm["work"]].append(dm)

        for w_order, (work, w_docs) in enumerate(sorted(work_groups.items()), 1):
            w_node_id = f"tree:work:{work}"
            type_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for dm in w_docs:
                type_groups[dm["doc_type"]].append(dm)

            w_chunks = 0
            w_chars = 0
            w_start: str | None = None
            w_end: str | None = None

            for t_order, (dtype, t_docs) in enumerate(sorted(type_groups.items()), 1):
                t_node_id = f"tree:type:{work}:{dtype}"
                t_chunks = 0
                t_chars = 0
                t_start: str | None = None
                t_end: str | None = None

                t_docs_sorted = sorted(
                    t_docs,
                    key=lambda d: (
                        d["canon_tier"],
                        d["order_key"][0],
                        d["order_key"][1],
                        d["doc_id"],
                    ),
                )
                for d_order, dm in enumerate(t_docs_sorted, 1):
                    did = dm["doc_id"]
                    d_spans = doc_chunk_span[did]
                    d_start = d_spans[0][0]
                    d_end = d_spans[-1][1]
                    d_chunks = sum(x[2] for x in d_spans)
                    d_chars = sum(x[3] for x in d_spans)
                    d_cgs = sorted({cg for x in d_spans for cg in x[4]})
                    d_node_id = f"tree:doc:{did}"

                    tree_rows.append(
                        (
                            d_node_id,
                            t_node_id,
                            "doc",
                            d_order,
                            work,
                            dtype,
                            did,
                            None,
                            dm["title_cn"],
                            dm["canon_tier"],
                            d_start,
                            d_end,
                            d_chunks,
                            d_chars,
                            json.dumps(d_cgs[:20], ensure_ascii=False),
                            "",
                        )
                    )

                    if t_start is None:
                        t_start = d_start
                    t_end = d_end
                    t_chunks += d_chunks
                    t_chars += d_chars

                tree_rows.append(
                    (
                        t_node_id,
                        w_node_id,
                        "doc_type",
                        t_order,
                        work,
                        dtype,
                        None,
                        None,
                        f"{work} / {dtype}",
                        None,
                        t_start,
                        t_end,
                        t_chunks,
                        t_chars,
                        "[]",
                        "",
                    )
                )
                if w_start is None:
                    w_start = t_start
                w_end = t_end
                w_chunks += t_chunks
                w_chars += t_chars

            tree_rows.append(
                (
                    w_node_id,
                    None,
                    "work",
                    w_order,
                    work,
                    None,
                    None,
                    None,
                    work.upper(),
                    None,
                    w_start,
                    w_end,
                    w_chunks,
                    w_chars,
                    "[]",
                    "",
                )
            )

        # Section 叶子节点
        for sec_id, doc_id, sec_order, sec_title, _ in sections_list:
            span = sec_chunk_span.get(sec_id)
            if not span:
                continue
            dm = docs_meta[doc_id]
            tree_rows.append(
                (
                    f"tree:sec:{sec_id}",
                    f"tree:doc:{doc_id}",
                    "section",
                    sec_order,
                    dm["work"],
                    dm["doc_type"],
                    doc_id,
                    sec_id,
                    sec_title,
                    dm["canon_tier"],
                    span[0],
                    span[1],
                    span[2],
                    span[3],
                    json.dumps(span[4], ensure_ascii=False),
                    "",
                )
            )

        # 构建 doc_timeline_links（双轨时间线外键桥）
        title_to_doc_ids: dict[str, list[str]] = defaultdict(list)
        for did, dm in docs_meta.items():
            nk = _norm_title_key(dm["title_cn"])
            if nk and len(nk) >= 2:
                title_to_doc_ids[nk].append(did)

        tl_link_rows: list[tuple[Any, ...]] = []
        linked_docs_set: set[str] = set()
        for ref_id, ref_src, title, s_yr, e_yr, t_prec, p_stat, linked_raw in ledger_conn.execute(
            """
            SELECT ref_id, ref_source, title, start_year, end_year,
                   time_precision, precision_status, linked_doc_ids_json
            FROM timeline_refs
            """
        ).fetchall():
            try:
                linked_list = json.loads(linked_raw)
            except json.JSONDecodeError:
                linked_list = []

            for target_did in linked_list:
                if target_did in docs_meta:
                    tl_link_rows.append(
                        (
                            target_did,
                            ref_id,
                            ref_src,
                            s_yr,
                            e_yr,
                            t_prec,
                            p_stat,
                            "explicit_book_fk",
                        )
                    )
                    linked_docs_set.add(target_did)

            if ref_src == "cn_time_graphics":
                nk = _norm_title_key(title)
                for target_did in title_to_doc_ids.get(nk, []):
                    tl_link_rows.append(
                        (
                            target_did,
                            ref_id,
                            ref_src,
                            s_yr,
                            e_yr,
                            t_prec,
                            p_stat,
                            "title_exact_match",
                        )
                    )
                    linked_docs_set.add(target_did)

        # 批量写入 index_p1.db
        idx_conn.executemany(
            """
            INSERT INTO chunks (
                chunk_id, doc_id, section_id, chunk_order, start_unit_order, end_unit_order,
                start_record_id, end_record_id, space_id, raw_hash, embed_hash,
                canon_tier, status, index_in_rag, raw_text, char_count, facets_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            chunk_rows,
        )
        idx_conn.executemany(
            (
                "INSERT INTO chunks_fts (chunk_id, title_seg, entities_seg, body_seg) "
                "VALUES (?, ?, ?, ?)"
            ),
            fts_rows,
        )
        idx_conn.executemany(
            """
            INSERT OR IGNORE INTO chunk_entities (chunk_id, entity_id, role, mention_count)
            VALUES (?, ?, ?, ?)
            """,
            chunk_entity_rows,
        )
        idx_conn.executemany(
            """
            INSERT INTO book_tree_nodes (
                node_id, parent_node_id, node_level, node_order, work, doc_type,
                doc_id, section_id, title_cn, canon_tier, start_chunk_id, end_chunk_id,
                chunk_count, char_count, cg_refs_json, summary_cn
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            tree_rows,
        )
        idx_conn.executemany(
            """
            INSERT OR IGNORE INTO doc_timeline_links (
                doc_id, ref_id, ref_source, start_year, end_year,
                time_precision, precision_status, match_method
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            tl_link_rows,
        )
        idx_conn.execute(
            "INSERT OR REPLACE INTO sync_state (key, value, updated_at) VALUES (?, ?, ?)",
            ("last_synced_seq_id", str(max_seq), utc_now_iso()),
        )
        idx_conn.commit()
    finally:
        ledger_conn.close()
        idx_conn.close()

    sorted_chars = sorted(char_counts)
    scripts_total = sum(
        1 for dm in docs_meta.values() if dm["doc_type"] in {"script", "confidential_file"}
    )
    scripts_unlinked = sum(
        1
        for did, dm in docs_meta.items()
        if dm["doc_type"] in {"script", "confidential_file"} and did not in linked_docs_set
    )

    stats = {
        "schema_version": "2.0",
        "last_synced_seq_id": max_seq,
        "chunks_total": len(chunk_rows),
        "rag_indexed_chunks": sum(1 for c in chunk_rows if c[13] == 1),
        "enrichments_cache_hits": enrich_cache_hits,
        "tree_nodes_total": len(tree_rows),
        "chunk_entities_rows": len(chunk_entity_rows),
        "chunks_with_entities": chunks_with_entities,
        "entity_coverage_pct": round(100.0 * chunks_with_entities / max(1, len(chunk_rows)), 2),
        "doc_timeline_links_total": len(tl_link_rows),
        "docs_linked_to_timeline": len(linked_docs_set),
        "script_cf_docs_total": scripts_total,
        "script_cf_docs_missing_timeline_link": scripts_unlinked,
        "char_count_percentiles": {
            "min": sorted_chars[0] if sorted_chars else 0,
            "p50": _percentile(sorted_chars, 0.50),
            "p90": _percentile(sorted_chars, 0.90),
            "p99": _percentile(sorted_chars, 0.99),
            "max": sorted_chars[-1] if sorted_chars else 0,
        },
        "by_work_and_doc_type": [
            {"work": w, "doc_type": dt, "chunks": cnt}
            for (w, dt), cnt in sorted(by_work_type.items())
        ],
    }
    if stats_path:
        stats_path.parent.mkdir(parents=True, exist_ok=True)
        stats_path.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    return stats


def main() -> None:
    """CLI 入口：从 ledger.db 构建 M2 派生索引 index_p1.db。"""
    parser = argparse.ArgumentParser(description="构建 M2 场景切片、三维目录与 FTS5 索引")
    parser.add_argument("--ledger", type=Path, default=REPO_ROOT / "data" / "ledger.db")
    parser.add_argument(
        "--out",
        type=Path,
        default=REPO_ROOT / "data" / "derived" / "index_p1.db",
    )
    parser.add_argument(
        "--jieba-dict",
        type=Path,
        default=REPO_ROOT / "config" / "jieba_gfl_dict.txt",
    )
    parser.add_argument(
        "--stats-out",
        type=Path,
        default=REPO_ROOT / "data" / "derived" / "index_p1_stats.json",
    )
    args = parser.parse_args()

    stats = project_index_p1(
        ledger_path=args.ledger,
        out_path=args.out,
        jieba_dict_path=args.jieba_dict,
        stats_path=args.stats_out,
    )
    print(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
