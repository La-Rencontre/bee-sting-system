"""WO-13 艾莫号图书馆严格差量审计器：只读对照 ledger.db，四桶分类 + 异常门禁 + 人工审批单。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from gfl_compiler.db.sqlite_store import init_staging_db, utc_now_iso
from gfl_compiler.ingest.adapters import _is_hidden, _iter_json_items
from gfl_compiler.ingest.schema import IngestMutation

Bucket = Literal["NEW", "MODIFIED", "REMOVED", "UNCHANGED"]

_NOISE_STEMS = frozenset({"manifest", "index", "timeline", "lib", "lib_nc", "lib_rc", "package"})
_CHARS_PER_CHUNK = 800
_DROP_RATIO = 0.7
_SPEAKER_OLD_MIN = 0.3
_LEGACY_SOURCES = {"elmolibrary": "elmo_lib"}


class ElmoDocDiff(BaseModel):
    """单文档差量审计结果。"""

    doc_id: str
    bucket: Bucket
    title_cn: str = ""
    old_units: int = 0
    new_units: int = 0
    old_chars: int = 0
    new_chars: int = 0
    est_chunks: int = 0
    content_hash: str = ""
    anomalies: list[str] = Field(default_factory=list)
    requires_manual_override: bool = False
    note: str = ""
    mutation: IngestMutation | None = None


class ElmoDiffReport(BaseModel):
    """差量审计总报告。"""

    source_name: str = "elmolibrary"
    docs: list[ElmoDocDiff] = Field(default_factory=list)

    def by_bucket(self, bucket: Bucket) -> list[ElmoDocDiff]:
        return [d for d in self.docs if d.bucket == bucket]

    @property
    def counts(self) -> dict[str, int]:
        out = {"NEW": 0, "MODIFIED": 0, "REMOVED": 0, "UNCHANGED": 0}
        for d in self.docs:
            out[d.bucket] += 1
        return out

    @property
    def blocked(self) -> list[ElmoDocDiff]:
        return [d for d in self.docs if d.requires_manual_override]


def _open_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{Path(path).resolve().as_posix()}?mode=ro", uri=True)


def _content_hash(title: str, pairs: list[tuple[str, str]]) -> str:
    h = hashlib.sha256()
    h.update(title.strip().encode("utf-8"))
    for speaker, text in pairs:
        h.update(b"\x1f")
        h.update(speaker.strip().encode("utf-8"))
        h.update(b"\x1e")
        h.update(text.strip().encode("utf-8"))
    return h.hexdigest()


def _candidate_pairs(mut: IngestMutation) -> list[tuple[str, str]]:
    secs = sorted(mut.sections, key=lambda s: s.section_order)
    return [
        ((u.speaker_raw or ""), u.text_primary)
        for s in secs
        for u in s.units
        if u.text_primary.strip()
    ]


def _ledger_doc_state(
    conn: sqlite3.Connection, doc_id: str
) -> tuple[str, str, list[tuple[str, str]]] | None:
    row = conn.execute(
        "SELECT title_cn, doc_type FROM documents WHERE doc_id = ?", (doc_id,)
    ).fetchone()
    if row is None:
        return None
    units = conn.execute(
        "SELECT COALESCE(speaker_raw, ''), text_primary FROM raw_units "
        "WHERE doc_id = ? AND status = 'active' AND TRIM(text_primary) != '' "
        "ORDER BY section_id, unit_order",
        (doc_id,),
    ).fetchall()
    return str(row[0]), str(row[1]), [(str(s), str(t)) for s, t in units]


def _speaker_ratio(pairs: list[tuple[str, str]]) -> float:
    if not pairs:
        return 0.0
    return sum(1 for s, _ in pairs if s.strip()) / len(pairs)


def diff_elmo_candidates(
    ledger_db_path: Path,
    candidates: list[IngestMutation],
    *,
    source_name: str = "elmolibrary",
    known_doc_ids: set[str] | None = None,
) -> ElmoDiffReport:
    """纯函数式只读审计：把上游候选分入 NEW / MODIFIED / REMOVED / UNCHANGED 四桶。

    ``known_doc_ids``：除 ``external_id_map`` 同来源集合外，额外纳入“消失检测”范围的主库 doc_id。
    """
    docs: list[ElmoDocDiff] = []
    seen: set[str] = set()

    with contextlib.closing(_open_ro(ledger_db_path)) as conn:
        for mut in candidates:
            if mut.op != "upsert_doc" or mut.doc_id in seen:
                continue
            seen.add(mut.doc_id)
            pairs = _candidate_pairs(mut)
            title = (mut.title_cn or "").strip()
            new_chars = sum(len(t) for _, t in pairs)
            new_units = len(pairs)
            chash = _content_hash(title, pairs)
            anomalies: list[str] = []
            if not pairs or not title:
                anomalies.append("empty_content")

            state = _ledger_doc_state(conn, mut.doc_id)
            if state is None:
                bucket: Bucket = "NEW"
                old_units = old_chars = 0
            else:
                old_title, old_type, old_pairs = state
                old_units = len(old_pairs)
                old_chars = sum(len(t) for _, t in old_pairs)
                if _content_hash(old_title, old_pairs) == chash:
                    bucket = "UNCHANGED"
                else:
                    bucket = "MODIFIED"
                    if old_units and (
                        new_chars < old_chars * _DROP_RATIO or new_units < old_units * _DROP_RATIO
                    ):
                        anomalies.append("suspected_truncation")
                    if (
                        old_type == "script"
                        and _speaker_ratio(old_pairs) >= _SPEAKER_OLD_MIN
                        and _speaker_ratio(pairs) == 0.0
                    ):
                        anomalies.append("speaker_structure_lost")

            if bucket == "UNCHANGED":
                anomalies = []
            docs.append(
                ElmoDocDiff(
                    doc_id=mut.doc_id,
                    bucket=bucket,
                    title_cn=title,
                    old_units=old_units,
                    new_units=new_units,
                    old_chars=old_chars,
                    new_chars=new_chars,
                    est_chunks=(new_chars // _CHARS_PER_CHUNK + 1) if new_chars else 0,
                    content_hash=chash,
                    anomalies=anomalies,
                    requires_manual_override=bool(anomalies),
                    mutation=mut,
                )
            )

        # 消失检测：只标红，绝不生成删除提案
        ext_sources = {source_name}
        if source_name in _LEGACY_SOURCES:
            ext_sources.add(_LEGACY_SOURCES[source_name])
        ph = ",".join("?" for _ in ext_sources)
        mapped = {
            str(r[0])
            for r in conn.execute(
                f"SELECT internal_id FROM external_id_map "
                f"WHERE internal_table = 'documents' AND external_source IN ({ph})",
                tuple(ext_sources),
            ).fetchall()
        }
        scope = mapped | set(known_doc_ids or ())
        for doc_id in sorted(scope - seen):
            row = conn.execute(
                "SELECT title_cn, status FROM documents WHERE doc_id = ?", (doc_id,)
            ).fetchone()
            if row is None or str(row[1]) != "active":
                continue
            cnt = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(LENGTH(text_primary)), 0) FROM raw_units "
                "WHERE doc_id = ? AND status = 'active'",
                (doc_id,),
            ).fetchone()
            docs.append(
                ElmoDocDiff(
                    doc_id=doc_id,
                    bucket="REMOVED",
                    title_cn=str(row[0]),
                    old_units=int(cnt[0]),
                    old_chars=int(cnt[1]),
                    anomalies=["upstream_removed_manual_review"],
                    requires_manual_override=True,
                    note="上游快照中已消失；严禁自动删除，仅供人工裁决。",
                )
            )

    return ElmoDiffReport(source_name=source_name, docs=docs)


def load_elmo_snapshot_candidates(snapshot_dir: Path) -> list[IngestMutation]:
    """读取标准化 Elmo 增量目录/JSON 快照（.json/.jsonl），过滤噪声与非正文条目。"""
    snapshot_dir = Path(snapshot_dir)
    if snapshot_dir.is_file():
        files = [(snapshot_dir, snapshot_dir.parent)]
    elif snapshot_dir.is_dir():
        files = [
            (p, snapshot_dir)
            for p in sorted(
                snapshot_dir.rglob("*"), key=lambda p: p.relative_to(snapshot_dir).as_posix()
            )
            if p.is_file()
            and p.suffix.lower() in (".json", ".jsonl")
            and not _is_hidden(p, snapshot_dir)
            and p.stem.lower() not in _NOISE_STEMS
            and not p.name.lower().endswith(".min.json")
        ]
    else:
        raise FileNotFoundError(f"快照目录不存在: {snapshot_dir}")

    out: list[IngestMutation] = []
    for fpath, _root in files:
        text = fpath.read_text(encoding="utf-8-sig")
        raw_items: list[dict[str, Any]] = []
        if fpath.suffix.lower() == ".jsonl":
            for ln in text.splitlines():
                if ln.strip():
                    raw_items.extend(_iter_json_items(json.loads(ln)))
        elif text.strip():
            raw_items.extend(_iter_json_items(json.loads(text)))
        for item in raw_items:
            if not item.get("doc_id"):
                continue
            if not (item.get("sections") or item.get("units") or item.get("text")):
                continue
            data = dict(item)
            data.setdefault("op", "upsert_doc")
            data.setdefault("space_id", "official_canon")
            data.setdefault("validation_mode", "flexible")
            data.setdefault("source_path", str(fpath.resolve()))
            out.append(IngestMutation.model_validate(data))
    return out


def write_elmo_review_report(report: ElmoDiffReport, out_path: Path) -> Path:
    """输出人类可读的 review_report.md。"""
    c = report.counts
    lines = [
        f"# 艾莫号图书馆差量审阅报告（来源：{report.source_name}）",
        "",
        "## 总览",
        "",
        f"- NEW：{c['NEW']}",
        f"- MODIFIED：{c['MODIFIED']}",
        f"- REMOVED（仅人工复核，不自动删除）：{c['REMOVED']}",
        f"- UNCHANGED：{c['UNCHANGED']}",
        f"- 阻断/需人工覆盖：{len(report.blocked)}",
        "",
    ]
    for bucket in ("NEW", "MODIFIED", "REMOVED"):
        items = report.by_bucket(bucket)  # type: ignore[arg-type]
        lines.append(f"## {bucket}（{len(items)}）")
        lines.append("")
        if not items:
            lines.append("_无_")
            lines.append("")
            continue
        for d in items:
            lines.append(f"### `{d.doc_id}` {d.title_cn}")
            lines.append(f"- 单元数：{d.old_units} -> {d.new_units}")
            lines.append(f"- 字数：{d.old_chars} -> {d.new_chars}")
            lines.append(f"- 预估切片数：{d.est_chunks}")
            if d.note:
                lines.append(f"- 备注：{d.note}")
            if d.anomalies:
                lines.append(f"- 告警：{', '.join(d.anomalies)}")
            lines.append("")
    lines.append("## 阻断告警明细")
    lines.append("")
    if report.blocked:
        for d in report.blocked:
            lines.append(f"- `{d.doc_id}` [{d.bucket}] {', '.join(d.anomalies)}（需人工覆盖）")
    else:
        lines.append("_无_")
    lines.append("")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


def stage_elmo_diff_proposals(staging_db_path: Path, report: ElmoDiffReport) -> dict[str, int]:
    """按单文档粒度把 NEW / MODIFIED / REMOVED(复核) 写入 staging.db，状态固定 pending。"""
    stats = {"inserted": 0, "duplicate_ignored": 0, "flagged": 0}
    conn = init_staging_db(Path(staging_db_path))
    try:
        for d in report.docs:
            if d.bucket == "UNCHANGED":
                continue
            if d.bucket == "REMOVED":
                op_type = "ELMO_REVIEW_UPSTREAM_REMOVED"
                payload: dict[str, Any] = {"doc_id": d.doc_id, "title_cn": d.title_cn}
                rationale = f"[{report.source_name}] 上游快照消失，仅人工复核，禁止自动删除"
            else:
                if d.mutation is None:
                    continue
                op_type = f"ELMO_{d.bucket}_DOC"
                payload = {"mutation": d.mutation.model_dump(mode="json")}
                rationale = f"[{report.source_name}] 差量审计 {d.bucket}：{d.title_cn}"
            key = f"elmo:{report.source_name}:{d.bucket}:{d.doc_id}:{d.content_hash or 'na'}"
            audit = {
                "bucket": d.bucket,
                "old_units": d.old_units,
                "new_units": d.new_units,
                "old_chars": d.old_chars,
                "new_chars": d.new_chars,
                "est_chunks": d.est_chunks,
                "anomalies": d.anomalies,
                "requires_manual_override": d.requires_manual_override,
            }
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO mutation_proposals (
                    idempotency_key, op_type, target_store, payload_json,
                    rationale, audit_diff_json, review_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    key,
                    op_type,
                    "official_canon",
                    json.dumps(payload, ensure_ascii=False),
                    rationale,
                    json.dumps(audit, ensure_ascii=False),
                    utc_now_iso(),
                ),
            )
            if cur.rowcount:
                stats["inserted"] += 1
                if d.requires_manual_override:
                    stats["flagged"] += 1
            else:
                stats["duplicate_ignored"] += 1
        conn.commit()
    finally:
        conn.close()
    return stats
