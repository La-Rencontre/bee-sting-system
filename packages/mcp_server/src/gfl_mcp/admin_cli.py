"""gfl-admin 人类专属离线审签台（Typer + Rich，严禁暴露给 FastMCP）。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import jieba
import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from gfl_engine.space_registry import resolve_space_ledger_path
from gfl_engine.sqlite_uri import to_readonly_sqlite_uri
from gfl_mcp import __version__
from gfl_mcp.paths import (
    resolve_index_p1_db_path,
    resolve_ledger_db_path,
    resolve_project_root,
    resolve_spaces_config_path,
    resolve_staging_db_path,
)
from gfl_mcp.proposals import (
    ELMO_REVIEW_OP,
    _audit_ingest_op,
    _build_ingest_mutation,
    _contains_chunk_id_ref,
    _run_conflict_audit,
    resolve_space_dir_for_store,
)

DOCUMENT_INGEST_OPS = frozenset(
    {
        "UPSERT_DOCUMENT",
        "PATCH_DOCUMENT",
        "DELETE_DOCUMENT",
        "RESTORE_DOCUMENT",
        "ATTACH_MEDIA",
        "ELMO_NEW_DOC",
        "ELMO_MODIFIED_DOC",
    }
)

app = typer.Typer(
    name="gfl-admin",
    help="《少女前线》AI 剧情考据助手 — 人类专属离线审签台",
    no_args_is_help=True,
)
_console = Console()


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def list_proposals(
    staging_db_path: Path,
    *,
    review_status: str | None = "pending",
) -> list[dict[str, Any]]:
    """从 staging.db 列出待审或全部变更提案（库或表未初始化时返回空列表）。"""
    if not Path(staging_db_path).exists():
        return []
    with contextlib.closing(sqlite3.connect(str(staging_db_path))) as conn:
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mutation_proposals'"
        ).fetchone()
        if not has_tbl:
            return []
        if review_status:
            rows = conn.execute(
                """
                SELECT proposal_id, idempotency_key, op_type, target_store, payload_json,
                       rationale, audit_diff_json, review_status, created_at
                FROM mutation_proposals
                WHERE review_status = ?
                ORDER BY proposal_id ASC
                """,
                (review_status,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT proposal_id, idempotency_key, op_type, target_store, payload_json,
                       rationale, audit_diff_json, review_status, created_at
                FROM mutation_proposals
                ORDER BY proposal_id ASC
                """
            ).fetchall()

    return [
        {
            "proposal_id": r[0],
            "idempotency_key": r[1],
            "op_type": r[2],
            "target_store": r[3],
            "payload": json.loads(r[4] or "{}"),
            "rationale": r[5],
            "audit_diff": json.loads(r[6] or "{}"),
            "review_status": r[7],
            "created_at": r[8],
        }
        for r in rows
    ]


def _refresh_entity_fts(
    lconn: sqlite3.Connection,
    iconn: sqlite3.Connection,
    entity_id: str,
) -> int:
    """对受影响的实体切片执行局部 FTS5 entities_seg 增量刷新（基于 rowid O(log N) 更新）。"""
    target_chunks = {
        r[0]
        for r in iconn.execute(
            "SELECT DISTINCT chunk_id FROM chunk_entities WHERE entity_id = ?",
            (entity_id,),
        ).fetchall()
    }
    if not target_chunks:
        return 0

    # 一次性读取受影响 chunk 的关联实体，以及全量实体别名表
    chunk_eids_map: dict[str, set[str]] = {}
    placeholders = ",".join("?" for _ in target_chunks)
    for cid, eid in iconn.execute(
        f"SELECT chunk_id, entity_id FROM chunk_entities WHERE chunk_id IN ({placeholders})",
        list(target_chunks),
    ).fetchall():
        chunk_eids_map.setdefault(cid, set()).add(eid)

    needed_eids = {eid for eids in chunk_eids_map.values() for eid in eids}
    eid_terms: dict[str, set[str]] = {eid: set() for eid in needed_eids}
    if needed_eids:
        eph = ",".join("?" for _ in needed_eids)
        for eid, al in lconn.execute(
            f"SELECT entity_id, alias_text FROM entity_aliases WHERE entity_id IN ({eph})",
            list(needed_eids),
        ).fetchall():
            eid_terms[eid].add(al)
        for eid, cname, names_raw in lconn.execute(
            (
                "SELECT entity_id, canonical_name_cn, names_json "
                f"FROM entities WHERE entity_id IN ({eph})"
            ),
            list(needed_eids),
        ).fetchall():
            eid_terms[eid].add(cname)
            with contextlib.suppress(json.JSONDecodeError):
                for val in json.loads(names_raw or "{}").values():
                    if val:
                        eid_terms[eid].add(str(val))

    # 单次全表读取 FTS5 rowid -> 仅处理受影响行，再按 rowid O(log N) 删除重插
    to_delete: list[tuple[int]] = []
    to_insert: list[tuple[str, str, str, str]] = []
    for rowid, cid, title_seg, body_seg in iconn.execute(
        "SELECT rowid, chunk_id, title_seg, body_seg FROM chunks_fts"
    ):
        if cid not in target_chunks:
            continue
        all_terms: set[str] = set()
        for eid in chunk_eids_map.get(cid, set()):
            all_terms.update(eid_terms.get(eid, set()))
        new_entities_seg = " ".join(sorted({t.strip() for t in all_terms if t and t.strip()}))
        to_delete.append((rowid,))
        to_insert.append((cid, title_seg, new_entities_seg, body_seg))

    if to_delete:
        iconn.executemany("DELETE FROM chunks_fts WHERE rowid = ?", to_delete)
        iconn.executemany(
            "INSERT INTO chunks_fts (chunk_id, title_seg, entities_seg, body_seg) "
            "VALUES (?, ?, ?, ?)",
            to_insert,
        )
    return len(to_insert)


def _upsert_tag_registry_row(conn: sqlite3.Connection, payload: dict[str, Any]) -> None:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(tag_registry)").fetchall()}
    tname = str(payload["tag_name"]).strip()
    ns = str(payload.get("namespace") or tname.split(".", 1)[0]).strip()
    def_val = payload.get("default_value")
    def_json = (
        str(payload["default_value_json"])
        if "default_value_json" in payload
        else json.dumps(def_val, ensure_ascii=False)
    )
    allowed_json = (
        str(payload["allowed_values_json"])
        if "allowed_values_json" in payload
        else json.dumps(list(payload.get("allowed_values") or []), ensure_ascii=False)
    )
    base_data: dict[str, Any] = {
        "tag_name": tname,
        "namespace": ns,
        "display_name_cn": str(payload["display_name_cn"]),
        "description_cn": str(payload.get("description_cn") or ""),
        "value_type": str(payload.get("value_type") or "string"),
        "ui_priority": int(payload.get("ui_priority", 60)),
        "default_value_json": def_json,
        "searchable": int(bool(payload.get("searchable", True))),
        "display_mode": str(payload.get("display_mode") or "inline_badge"),
        "deprecated_alias": payload.get("deprecated_alias"),
        "status": str(payload.get("status") or "active"),
        "llm_handling_rule": str(payload.get("llm_handling_rule") or ""),
        "disclosure_required": int(bool(payload.get("disclosure_required", False))),
        "allowed_values_json": allowed_json,
    }
    insert_cols = [c for c in base_data if c in cols]
    ph = ", ".join("?" for _ in insert_cols)
    conn.execute(
        f"INSERT OR REPLACE INTO tag_registry ({', '.join(insert_cols)}) VALUES ({ph})",
        [base_data[c] for c in insert_cols],
    )


def _jieba_seg(text: str) -> str:
    return " ".join(tok.strip() for tok in jieba.cut_for_search(text) if tok.strip())


def _ensure_private_space_lazy(space_dir: Path, *, space_id: str = "private_notes") -> None:
    """在审批写入前按需懒初始化空的私有动态空间。"""
    from gfl_compiler.db.sqlite_store import init_ledger_db
    from gfl_compiler.projector.projector_p1 import INDEX_P1_SCHEMA

    space_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = space_dir / "ledger.db"
    index_path = space_dir / "index_p1.db"
    manifest_path = space_dir / "manifest.json"
    ts = _utc_now_iso()
    lconn = init_ledger_db(ledger_path)
    iconn = sqlite3.connect(str(index_path))
    try:
        iconn.executescript(INDEX_P1_SCHEMA)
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


def _resolve_private_paths(
    private_ledger_db_path: Path | None,
    private_index_p1_db_path: Path | None,
    *,
    repo_root: Path | None = None,
) -> tuple[Path, Path]:
    if private_ledger_db_path is None:
        root = repo_root if repo_root is not None else resolve_project_root()
        default_dir = root / "cartridges" / "private_notes"
        p_ledger = resolve_space_ledger_path(default_dir)
        p_index = private_index_p1_db_path or (p_ledger.parent / "index_p1.db")
        if not p_ledger.exists():
            _ensure_private_space_lazy(default_dir)
            p_ledger = resolve_space_ledger_path(default_dir)
            p_index = private_index_p1_db_path or (p_ledger.parent / "index_p1.db")
        return p_ledger, p_index
    p_ledger = private_ledger_db_path
    p_index = private_index_p1_db_path or (p_ledger.parent / "index_p1.db")
    if not p_ledger.exists():
        raise FileNotFoundError(f"私有动态空间底账不存在: {p_ledger}")
    return p_ledger, p_index


def _resolve_ingest_space_dir(
    target_store: str,
    *,
    repo_root: Path | None,
    spaces_config_path: Path | None,
    space_dir: Path | None,
    ledger_db_path: Path,
    private_ledger_db_path: Path | None,
) -> Path:
    if space_dir is not None:
        return Path(space_dir)
    sdir = resolve_space_dir_for_store(
        target_store, repo_root=repo_root, spaces_config=spaces_config_path
    )
    if sdir is not None:
        return sdir
    if target_store == "official_canon":
        return Path(ledger_db_path).parent
    if private_ledger_db_path is not None:
        return Path(private_ledger_db_path).parent
    raise FileNotFoundError(f"无法解析目标空间目录: {target_store}")


def _approve_document_ingest(
    proposal_id: int,
    op_type: str,
    target_store: str,
    payload: dict[str, Any],
    diff_obj: dict[str, Any],
    *,
    ledger_db_path: Path,
    private_ledger_db_path: Path | None,
    jieba_dict_path: Path | None,
    allow_official_canon: bool,
    force_override: bool,
    skip_embed: bool,
    embed_fn: Callable[..., Any] | None,
    embed_url: str,
    backup_static: bool,
    backups_root: Path | None,
    repo_root: Path | None,
    spaces_config_path: Path | None,
    space_dir: Path | None,
) -> dict[str, Any]:
    """文档级 ingest 提案的统一执行管线（防线 -> 校验 -> 账本+P1 -> M3/跳过）。"""
    from gfl_compiler.ingest import (
        apply_ledger_and_p1_delta,
        apply_m3_delta,
        checkpoint_and_rebuild_manifest,
    )

    if target_store == "official_canon" and not allow_official_canon:
        raise PermissionError(
            f"提案 #{proposal_id} 目标为 official_canon，高危操作需显式传入 --allow-official-canon"
        )
    if diff_obj.get("requires_manual_override") and not force_override:
        raise PermissionError(
            f"提案 #{proposal_id} 带有异常拦截标记 {diff_obj.get('anomalies')}，"
            "请人工核对异常后加 --force-override 重试"
        )

    sdir = _resolve_ingest_space_dir(
        target_store,
        repo_root=repo_root,
        spaces_config_path=spaces_config_path,
        space_dir=space_dir,
        ledger_db_path=ledger_db_path,
        private_ledger_db_path=private_ledger_db_path,
    )
    audit = _audit_ingest_op(
        op_type,
        target_store,
        payload,
        repo_root=repo_root,
        spaces_config=spaces_config_path,
        space_dir=sdir,
    )
    if not audit.get("valid", True):
        raise ValueError(f"提案 #{proposal_id} 安全校验失败，拒绝入账: {audit.get('errors')}")

    mut = _build_ingest_mutation(op_type, target_store, payload)
    delta = apply_ledger_and_p1_delta(
        sdir, [mut], space_id=target_store, jieba_dict_path=jieba_dict_path
    )
    result: dict[str, Any] = {
        "target_store": target_store,
        "doc_id": mut.doc_id,
        "ingest_op": mut.op,
        "delta": delta.model_dump(),
        "m3_skipped": bool(skip_embed),
    }
    if skip_embed:
        mf_path = sdir / "manifest.json"
        if not delta.affected_doc_ids and mut.doc_id in delta.skipped_unchanged_doc_ids:
            result["noop_unchanged"] = True
            result["message"] = "内容无变化，已跳过重复写入与向量化"
            if mf_path.exists():
                with contextlib.suppress(OSError, json.JSONDecodeError):
                    result["manifest"] = json.loads(mf_path.read_text(encoding="utf-8"))
            if "manifest" not in result:
                result["manifest"] = checkpoint_and_rebuild_manifest(sdir, space_id=target_store)
        else:
            result["manifest"] = checkpoint_and_rebuild_manifest(sdir, space_id=target_store)
    else:
        m3 = apply_m3_delta(
            sdir,
            delta,
            space_id=target_store,
            allow_official_canon=allow_official_canon,
            backup_static=backup_static,
            backups_root=backups_root,
            embed_fn=embed_fn,
            embed_url=embed_url,
        )
        result["m3"] = {k: v for k, v in m3.items() if k != "manifest"}
        result["backup_path"] = m3.get("backup_path")
        if m3.get("status") == "NEEDS_COLAB":
            result["m3_needs_colab"] = True
        elif m3.get("status") == "NOOP_UNCHANGED":
            result["noop_unchanged"] = True
            result["message"] = "内容无变化，已跳过重复写入与向量化"

    seq = 0
    ledger_file = resolve_space_ledger_path(sdir)
    if ledger_file.exists():
        with contextlib.closing(sqlite3.connect(str(ledger_file))) as lconn:
            has_cl = (
                lconn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='changelog'"
                ).fetchone()
                is not None
            )
            if has_cl:
                seq = int(
                    lconn.execute("SELECT COALESCE(MAX(seq_id), 0) FROM changelog").fetchone()[0]
                )
    result["changelog_seq_id"] = seq
    result["refreshed_chunks"] = len(delta.upserted_chunk_ids)
    return result


def approve_proposal(
    proposal_id: int,
    *,
    staging_db_path: Path,
    ledger_db_path: Path,
    index_p1_db_path: Path | None = None,
    private_ledger_db_path: Path | None = None,
    private_index_p1_db_path: Path | None = None,
    edited_payload: dict[str, Any] | None = None,
    jieba_dict_path: Path | None = None,
    allow_official_canon: bool = False,
    force_override: bool = False,
    skip_embed: bool = False,
    embed_fn: Callable[..., Any] | None = None,
    embed_url: str = "http://127.0.0.1:18081/v1/embeddings",
    backup_static: bool = False,
    backups_root: Path | None = None,
    repo_root: Path | None = None,
    spaces_config_path: Path | None = None,
    space_dir: Path | None = None,
) -> dict[str, Any]:
    """批准（或微调后批准）提案：原子落库指定存储 + 写 changelog + 局部增量刷新。"""
    with contextlib.closing(sqlite3.connect(str(staging_db_path))) as sconn:
        row = sconn.execute(
            """
            SELECT op_type, target_store, payload_json, review_status, audit_diff_json
            FROM mutation_proposals WHERE proposal_id = ?
            """,
            (proposal_id,),
        ).fetchone()
        if not row:
            raise KeyError(f"提案不存在: {proposal_id}")
        op_type, target_store, payload_raw, rev_status, diff_raw = row
        if rev_status != "pending":
            raise ValueError(f"提案 #{proposal_id} 状态为 {rev_status}，无法重复审批")

        payload = edited_payload if edited_payload is not None else json.loads(payload_raw)
        now_ts = _utc_now_iso()

        # 文档级 ingest 统一路由（UPSERT/PATCH/DELETE/RESTORE/ATTACH 与 Elmo 差量提案）
        if op_type in DOCUMENT_INGEST_OPS or op_type == ELMO_REVIEW_OP:
            diff_obj = json.loads(diff_raw or "{}")
            if op_type == ELMO_REVIEW_OP:
                ing_res: dict[str, Any] = {
                    "doc_id": payload.get("doc_id"),
                    "note": (
                        "上游消失已人工确认审阅；未删除主库文档"
                        "（如需下线请显式提交 DELETE_DOCUMENT）"
                    ),
                    "deleted": False,
                    "changelog_seq_id": 0,
                    "refreshed_chunks": 0,
                }
            else:
                ing_res = _approve_document_ingest(
                    proposal_id,
                    op_type,
                    target_store,
                    payload,
                    diff_obj,
                    ledger_db_path=ledger_db_path,
                    private_ledger_db_path=private_ledger_db_path,
                    jieba_dict_path=jieba_dict_path,
                    allow_official_canon=allow_official_canon,
                    force_override=force_override,
                    skip_embed=skip_embed,
                    embed_fn=embed_fn,
                    embed_url=embed_url,
                    backup_static=backup_static,
                    backups_root=backups_root,
                    repo_root=repo_root,
                    spaces_config_path=spaces_config_path,
                    space_dir=space_dir,
                )
            diff_obj["reviewed_at"] = now_ts
            diff_obj["edited"] = edited_payload is not None
            diff_obj["approve_result"] = {
                k: v for k, v in ing_res.items() if k in {"doc_id", "note", "deleted", "m3_skipped"}
            }
            sconn.execute(
                """
                UPDATE mutation_proposals
                SET payload_json = ?, audit_diff_json = ?, review_status = 'approved'
                WHERE proposal_id = ?
                """,
                (
                    json.dumps(payload, ensure_ascii=False),
                    json.dumps(diff_obj, ensure_ascii=False),
                    proposal_id,
                ),
            )

            superseded_ids: list[int] = []
            approved_doc_id = str(
                ing_res.get("doc_id")
                or (
                    payload.get("mutation", {}).get("doc_id")
                    if isinstance(payload.get("mutation"), dict)
                    else None
                )
                or payload.get("doc_id")
                or ""
            ).strip()
            if approved_doc_id and op_type in DOCUMENT_INGEST_OPS:
                doc_ops_ph = ",".join("?" for _ in DOCUMENT_INGEST_OPS)
                other_pending = sconn.execute(
                    f"""
                    SELECT proposal_id, payload_json, audit_diff_json
                    FROM mutation_proposals
                    WHERE proposal_id != ?
                      AND review_status = 'pending'
                      AND target_store = ?
                      AND op_type IN ({doc_ops_ph})
                    """,
                    (proposal_id, target_store, *sorted(DOCUMENT_INGEST_OPS)),
                ).fetchall()
                for o_pid, o_pl_raw, o_diff_raw in other_pending:
                    try:
                        o_pl = json.loads(o_pl_raw or "{}")
                    except json.JSONDecodeError:
                        o_pl = {}
                    try:
                        o_diff = json.loads(o_diff_raw or "{}")
                    except json.JSONDecodeError:
                        o_diff = {}
                    o_inner = o_pl.get("mutation") if isinstance(o_pl, dict) else None
                    o_doc_id = str(
                        (o_diff.get("doc_id") if isinstance(o_diff, dict) else None)
                        or (o_inner.get("doc_id") if isinstance(o_inner, dict) else None)
                        or (o_pl.get("doc_id") if isinstance(o_pl, dict) else None)
                        or ""
                    ).strip()
                    if o_doc_id == approved_doc_id:
                        if isinstance(o_diff, dict):
                            o_diff["superseded_by_proposal_id"] = proposal_id
                            o_diff["superseded_at"] = now_ts
                        sconn.execute(
                            """
                            UPDATE mutation_proposals
                            SET review_status = 'superseded', audit_diff_json = ?
                            WHERE proposal_id = ?
                            """,
                            (json.dumps(o_diff, ensure_ascii=False), o_pid),
                        )
                        superseded_ids.append(int(o_pid))

            sconn.commit()
            return {
                "proposal_id": proposal_id,
                "review_status": "approved",
                "superseded_proposal_ids": superseded_ids,
                **ing_res,
            }

        # 若为人类微调后的载荷，或待审提案本身未通过体检，重新在只读底账上执行安全核验
        ro_uri = to_readonly_sqlite_uri(ledger_db_path)
        with contextlib.closing(sqlite3.connect(ro_uri, uri=True)) as ro_lconn:
            audit_obj = _run_conflict_audit(
                ro_lconn,
                op_type,
                payload,
                private_ledger_db_path=private_ledger_db_path,
            )
        if not audit_obj.get("valid", True):
            raise ValueError(
                f"提案 #{proposal_id} 安全校验失败，拒绝入账: {audit_obj.get('errors')}"
            )

        new_seq_id = 0
        refreshed_chunks = 0
        new_jieba_term: str | None = None

        # 1) 旁挂悬案观察簿与动态考据转正：严禁写入官方主底账，固定落盘私有动态空间
        if op_type == "UPSERT_OPEN_CASE":
            p_ledger, _ = _resolve_private_paths(
                private_ledger_db_path, private_index_p1_db_path, repo_root=repo_root
            )
            anchor_refs = list(payload.get("anchor_refs") or [])
            if _contains_chunk_id_ref(anchor_refs) or "chunk_id" in payload:
                raise ValueError("UPSERT_OPEN_CASE 严禁保存 chunk_id")
            with contextlib.closing(sqlite3.connect(str(p_ledger))) as pconn:
                pconn.execute(
                    """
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
                    )
                    """
                )
                cid = str(payload["case_id"])
                prev = pconn.execute(
                    "SELECT created_at FROM open_cases WHERE case_id = ?", (cid,)
                ).fetchone()
                created_at = str(prev[0]) if prev else now_ts
                pconn.execute(
                    """
                    INSERT OR REPLACE INTO open_cases (
                        case_id, title, summary_cn, involved_entity_ids_json,
                        anchor_refs_json, hypotheses_json, status, priority,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid,
                        str(payload["title"]),
                        str(payload["summary_cn"]),
                        json.dumps(
                            list(payload.get("involved_entity_ids") or []), ensure_ascii=False
                        ),
                        json.dumps(anchor_refs, ensure_ascii=False),
                        json.dumps(list(payload.get("hypotheses") or []), ensure_ascii=False),
                        str(payload.get("status") or "open"),
                        int(payload.get("priority", 50)),
                        created_at,
                        now_ts,
                    ),
                )
                pconn.commit()

        elif op_type == "PROMOTE_DYNAMIC_LORE":
            tier = int(payload.get("canon_tier", 35))
            if tier < 30:
                raise ValueError(f"PROMOTE_DYNAMIC_LORE 强制要求 canon_tier >= 30，收到 {tier}")
            p_ledger, p_index = _resolve_private_paths(
                private_ledger_db_path,
                private_index_p1_db_path,
                repo_root=repo_root,
            )
            note_id = str(payload["note_id"])
            title_cn = str(payload["title_cn"])
            sec_title = str(payload.get("section_title_cn") or "已转正动态考据")
            text = str(payload["text"])
            sp_id = str(payload.get("space_id") or "private_notes")
            doc_id = f"{sp_id}:doc:{note_id}"
            sec_id = f"{sp_id}:sec:{note_id}"
            rec_id = f"{sp_id}:rec:{note_id}:001"
            chunk_id = f"{sp_id}:chk:{note_id}:001"
            raw_hash = hashlib.sha256(text.encode()).hexdigest()
            embed_hash = hashlib.sha256(f"{sp_id}:{raw_hash}".encode()).hexdigest()
            facets: dict[str, Any] = {
                "core.work": str(payload.get("work") or "dynamic_lore"),
                "core.doc_type": "dynamic_lore",
                "core.title_cn": title_cn,
                "core.section_title_cn": sec_title,
                "core.lang_primary": "zh-CN",
                "sys.space_id": sp_id,
                "sys.promoted_from_proposal": proposal_id,
            }
            if payload.get("linked_anchors"):
                facets["user.linked_anchors"] = payload["linked_anchors"]
            with contextlib.closing(sqlite3.connect(str(p_ledger))) as pconn:
                pconn.execute(
                    """
                    INSERT OR REPLACE INTO documents (
                        doc_id, work, doc_type, title_cn, canon_tier, lang_primary,
                        status, source_path
                    ) VALUES (?, ?, 'dynamic_lore', ?, ?, 'zh-CN', 'active', ?)
                    """,
                    (doc_id, facets["core.work"], title_cn, tier, f"promoted/{note_id}.md"),
                )
                pconn.execute(
                    "INSERT OR REPLACE INTO sections (section_id, doc_id, section_order, title_cn) "
                    "VALUES (?, ?, 1, ?)",
                    (sec_id, doc_id, sec_title),
                )
                pconn.execute(
                    """
                    INSERT OR REPLACE INTO raw_units (
                        record_id, doc_id, section_id, unit_order, unit_type,
                        lang_primary, text_primary, canon_tier, status, index_in_rag
                    ) VALUES (?, ?, ?, 1, 'lore_note', 'zh-CN', ?, ?, 'active', 1)
                    """,
                    (rec_id, doc_id, sec_id, text, tier),
                )
                pconn.commit()
            if p_index.exists():
                with contextlib.closing(sqlite3.connect(str(p_index))) as piconn:
                    piconn.execute(
                        """
                        INSERT OR REPLACE INTO chunks (
                            chunk_id, doc_id, section_id, chunk_order,
                            start_unit_order, end_unit_order, start_record_id, end_record_id,
                            space_id, raw_hash, embed_hash, canon_tier, status,
                            index_in_rag, raw_text, char_count, facets_json
                        ) VALUES (?, ?, ?, 1, 1, 1, ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?, ?)
                        """,
                        (
                            chunk_id,
                            doc_id,
                            sec_id,
                            rec_id,
                            rec_id,
                            sp_id,
                            raw_hash,
                            embed_hash,
                            tier,
                            text,
                            len(text),
                            json.dumps(facets, ensure_ascii=False),
                        ),
                    )
                    piconn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (chunk_id,))
                    piconn.execute(
                        "INSERT INTO chunks_fts (chunk_id, title_seg, entities_seg, body_seg) "
                        "VALUES (?, ?, ?, ?)",
                        (chunk_id, _jieba_seg(f"{title_cn} {sec_title}"), "", _jieba_seg(text)),
                    )
                    piconn.execute(
                        """
                        INSERT OR REPLACE INTO book_tree_nodes (
                            node_id, parent_node_id, node_level, node_order, work, doc_type,
                            doc_id, section_id, title_cn, canon_tier, start_chunk_id,
                            end_chunk_id, chunk_count, char_count, cg_refs_json, summary_cn
                        ) VALUES (
                            ?, NULL, 'doc', 1, ?, 'dynamic_lore', ?, ?, ?, ?, ?, ?, 1, ?, '[]', ?
                        )
                        """,
                        (
                            f"{sp_id}:node:{note_id}",
                            facets["core.work"],
                            doc_id,
                            sec_id,
                            title_cn,
                            tier,
                            chunk_id,
                            chunk_id,
                            len(text),
                            text[:160],
                        ),
                    )
                    piconn.commit()
                refreshed_chunks = 1

        elif op_type in {"ADD_TAG_ASSERTION", "REGISTER_TAG"} and "private" in str(target_store):
            p_ledger, p_index = _resolve_private_paths(
                private_ledger_db_path,
                private_index_p1_db_path,
                repo_root=repo_root,
            )
            with contextlib.closing(sqlite3.connect(str(p_ledger))) as pconn:
                if op_type == "ADD_TAG_ASSERTION":
                    sig = hashlib.sha256(f"{proposal_id}:{payload}".encode()).hexdigest()[:16]
                    aid = str(payload.get("assertion_id") or f"priv_tag:{sig}")
                    pconn.execute(
                        """
                        INSERT OR REPLACE INTO tag_assertions (
                            assertion_id, target_table, target_id, tag_name, tag_value_json,
                            source, priority, active, reason, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                        """,
                        (
                            aid,
                            str(payload["target_table"]),
                            str(payload["target_id"]),
                            str(payload["tag_name"]),
                            json.dumps(payload.get("tag_value"), ensure_ascii=False),
                            str(payload.get("source") or "gfl_admin_approved"),
                            int(payload.get("priority", 95)),
                            str(payload.get("reason") or ""),
                            now_ts,
                            now_ts,
                        ),
                    )
                else:
                    _upsert_tag_registry_row(pconn, payload)
                pconn.commit()
            if op_type == "REGISTER_TAG" and p_index.exists():
                with contextlib.closing(sqlite3.connect(str(p_index))) as piconn:
                    _upsert_tag_registry_row(piconn, payload)
                    piconn.commit()

        else:
            # 2) 官方底账变更操作（仅在可写 ledger_db 副本或允许维护的底账库上执行）
            with contextlib.closing(sqlite3.connect(str(ledger_db_path))) as lconn:
                lconn.execute("PRAGMA foreign_keys = ON;")
                affected_entity_id: str | None = None
                target_rec_id = str(proposal_id)

                if op_type == "UPDATE_ALIAS":
                    eid = str(payload["entity_id"])
                    alias_text = str(payload["alias_text"]).strip()
                    lang = str(payload.get("lang") or "cn")
                    source = str(payload.get("source") or "gfl_admin_approved")
                    lconn.execute(
                        """
                        INSERT OR IGNORE INTO entity_aliases (
                            alias_text, lang, entity_id, source, attested_count
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (alias_text, lang, eid, source, int(payload.get("attested_count", 1))),
                    )
                    affected_entity_id = eid
                    new_jieba_term = alias_text
                    target_rec_id = f"alias:{eid}:{alias_text}"

                elif op_type == "MERGE_ENTITY":
                    src_eid = str(payload["source_entity_id"])
                    dst_eid = str(payload["target_entity_id"])
                    lconn.execute(
                        "UPDATE entities SET merged_into_entity_id = ? WHERE entity_id = ?",
                        (dst_eid, src_eid),
                    )
                    affected_entity_id = src_eid
                    target_rec_id = f"merge:{src_eid}->{dst_eid}"

                elif op_type == "ADD_TAG_ASSERTION":
                    sig = hashlib.sha256(f"{proposal_id}:{payload}".encode()).hexdigest()[:16]
                    aid = str(payload.get("assertion_id") or f"tag:{sig}")
                    lconn.execute(
                        """
                        INSERT OR REPLACE INTO tag_assertions (
                            assertion_id, target_table, target_id, tag_name, tag_value_json,
                            source, priority, active, reason, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                        """,
                        (
                            aid,
                            str(payload["target_table"]),
                            str(payload["target_id"]),
                            str(payload["tag_name"]),
                            json.dumps(payload.get("tag_value"), ensure_ascii=False),
                            str(payload.get("source") or "gfl_admin_approved"),
                            int(payload.get("priority", 95)),
                            str(payload.get("reason") or ""),
                            now_ts,
                            now_ts,
                        ),
                    )
                    target_rec_id = aid

                elif op_type == "REGISTER_TAG":
                    _upsert_tag_registry_row(lconn, payload)
                    target_rec_id = str(payload["tag_name"])

                elif op_type == "ADD_ENTITY":
                    eid = str(payload["entity_id"])
                    cname = str(payload["canonical_name_cn"])
                    lconn.execute(
                        """
                        INSERT OR REPLACE INTO entities (
                            entity_id, category, canonical_name_cn, names_json, attributes_json
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            eid,
                            str(payload.get("category") or "character"),
                            cname,
                            json.dumps(payload.get("names") or {"cn": cname}, ensure_ascii=False),
                            json.dumps(payload.get("attributes") or {}, ensure_ascii=False),
                        ),
                    )
                    affected_entity_id = eid
                    new_jieba_term = cname
                    target_rec_id = eid

                elif op_type in {"ADD_RETCON_LINK", "ADD_RETCON"}:
                    rid = str(payload["retcon_id"])
                    old_rid = str(payload["old_record_id"])
                    new_rid = str(payload["new_record_id"])
                    lconn.execute(
                        """
                        INSERT OR REPLACE INTO retcon_links (
                            retcon_id, topic, old_record_id, new_record_id,
                            old_canon_tier, new_canon_tier, summary, status, meta_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            rid,
                            str(payload["topic"]),
                            old_rid,
                            new_rid,
                            int(payload.get("old_canon_tier", 10)),
                            int(payload.get("new_canon_tier", 10)),
                            str(payload.get("summary", "")),
                            str(payload.get("status", "confirmed")),
                            json.dumps(payload.get("meta") or {}, ensure_ascii=False),
                        ),
                    )
                    if payload.get("mark_old_superseded"):
                        lconn.execute(
                            "UPDATE raw_units SET status = 'superseded', superseded_by = ? "
                            "WHERE record_id = ?",
                            (new_rid, old_rid),
                        )
                    target_rec_id = rid

                elif op_type == "UPDATE_RECORD_STATUS":
                    rec_id = str(payload["record_id"])
                    new_stat = str(payload["status"])
                    sup_by = payload.get("superseded_by")
                    lconn.execute(
                        "UPDATE raw_units SET status = ?, superseded_by = ? WHERE record_id = ?",
                        (new_stat, sup_by, rec_id),
                    )
                    target_rec_id = rec_id
                else:
                    raise ValueError(f"不支持的 op_type: {op_type}")

                cur = lconn.execute(
                    "INSERT INTO changelog (table_name, record_id, op, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (op_type.lower(), target_rec_id, "admin_approve", now_ts),
                )
                new_seq_id = int(cur.lastrowid)
                lconn.commit()

                if index_p1_db_path and index_p1_db_path.exists():
                    with contextlib.closing(sqlite3.connect(str(index_p1_db_path))) as iconn:
                        if affected_entity_id:
                            refreshed_chunks = _refresh_entity_fts(lconn, iconn, affected_entity_id)
                        elif op_type == "REGISTER_TAG":
                            _upsert_tag_registry_row(iconn, payload)
                        elif op_type == "UPDATE_RECORD_STATUS" or (
                            op_type in {"ADD_RETCON_LINK", "ADD_RETCON"}
                            and payload.get("mark_old_superseded")
                        ):
                            rec_id = str(
                                payload.get("record_id") or payload.get("old_record_id") or ""
                            )
                            new_stat = str(payload.get("status") or "superseded")
                            sup_val = payload.get("superseded_by") or payload.get("new_record_id")
                            iconn.execute(
                                """
                                UPDATE chunks
                                SET status = ?,
                                    facets_json = json_set(
                                        COALESCE(facets_json, '{}'),
                                        '$."core.superseded_by"',
                                        ?
                                    )
                                WHERE start_record_id = ? OR end_record_id = ?
                                """,
                                (new_stat, sup_val, rec_id, rec_id),
                            )
                        iconn.execute(
                            (
                                "INSERT OR REPLACE INTO sync_state (key, value, updated_at) "
                                "VALUES (?, ?, ?)"
                            ),
                            ("last_synced_seq_id", str(new_seq_id), now_ts),
                        )
                        iconn.commit()

        if new_jieba_term and jieba_dict_path and jieba_dict_path.exists():
            existing_text = jieba_dict_path.read_text(encoding="utf-8")
            line = f"{new_jieba_term} 9999 n"
            if line not in existing_text:
                with jieba_dict_path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")

        new_diff = json.loads(diff_raw or "{}")
        new_diff["reviewed_at"] = now_ts
        new_diff["edited"] = edited_payload is not None
        sconn.execute(
            """
            UPDATE mutation_proposals
            SET payload_json = ?, audit_diff_json = ?, review_status = 'approved'
            WHERE proposal_id = ?
            """,
            (
                json.dumps(payload, ensure_ascii=False),
                json.dumps(new_diff, ensure_ascii=False),
                proposal_id,
            ),
        )
        sconn.commit()

    return {
        "proposal_id": proposal_id,
        "review_status": "approved",
        "changelog_seq_id": new_seq_id,
        "refreshed_chunks": refreshed_chunks,
    }


def reject_proposal(
    proposal_id: int,
    reason: str,
    *,
    staging_db_path: Path,
) -> dict[str, Any]:
    """驳回指定变更提案并记录审核理由。"""
    with contextlib.closing(sqlite3.connect(str(staging_db_path))) as sconn:
        row = sconn.execute(
            "SELECT review_status, audit_diff_json FROM mutation_proposals WHERE proposal_id = ?",
            (proposal_id,),
        ).fetchone()
        if not row:
            raise KeyError(f"提案不存在: {proposal_id}")
        if row[0] != "pending":
            raise ValueError(f"提案 #{proposal_id} 状态为 {row[0]}，无法驳回")
        diff_obj = json.loads(row[1] or "{}")
        diff_obj["reject_reason"] = reason
        diff_obj["reviewed_at"] = _utc_now_iso()
        sconn.execute(
            """
            UPDATE mutation_proposals
            SET review_status = 'rejected', audit_diff_json = ?
            WHERE proposal_id = ?
            """,
            (json.dumps(diff_obj, ensure_ascii=False), proposal_id),
        )
        sconn.commit()
    return {"proposal_id": proposal_id, "review_status": "rejected", "reason": reason}


@app.command("status")
def status() -> None:
    """显示审签台版本与物理隔离状态。"""
    _console.print(f"gfl-admin v{__version__}（人类专属离线三态审签台，物理独立于 FastMCP）")


@app.command("list")
def cli_list(
    staging: Annotated[
        Path | None,
        typer.Option("--staging", help="staging.db 路径（默认按 GFL_STAGING_DB / 项目根解析）"),
    ] = None,
    all_items: Annotated[bool, typer.Option("--all", help="显示全部状态提案")] = False,
) -> None:
    """以 Rich 表格列出待审或全部变更提案。"""
    resolved_staging = resolve_staging_db_path(staging)
    suffix = "" if resolved_staging.exists() else " (文件尚未创建，按空队列处理)"
    _console.print(f"[dim]staging.db: {resolved_staging}{suffix}[/dim]", soft_wrap=True)
    items = list_proposals(resolved_staging, review_status=None if all_items else "pending")
    table = Table(title=f"staging.db 变更提案清单 ({len(items)} 条)")
    table.add_column("ID", justify="right", style="cyan")
    table.add_column("Op", style="magenta")
    table.add_column("Status", style="green")
    table.add_column("Idempotency Key")
    table.add_column("Rationale")
    for p in items:
        table.add_row(
            str(p["proposal_id"]),
            p["op_type"],
            p["review_status"],
            p["idempotency_key"],
            p["rationale"][:60],
        )
    _console.print(table)


@app.command("review")
def cli_review(
    staging: Annotated[
        Path | None,
        typer.Option("--staging", help="staging.db 路径（默认按 GFL_STAGING_DB / 项目根解析）"),
    ] = None,
    ledger: Annotated[
        Path | None,
        typer.Option("--ledger", help="ledger.db 路径（默认按 GFL_LEDGER_DB / 项目根解析）"),
    ] = None,
    index_p1: Annotated[
        Path | None,
        typer.Option("--index-p1", help="派生 index_p1.db 路径（默认按项目根解析）"),
    ] = None,
    allow_official_canon: Annotated[
        bool, typer.Option("--allow-official-canon", help="允许文档级提案写入 official_canon")
    ] = False,
    force_override: Annotated[
        bool, typer.Option("--force-override", help="人工核对异常后强制放行被拦截提案")
    ] = False,
    skip_embed: Annotated[
        bool, typer.Option("--skip-embed", help="仅更新账本+P1，跳过向量化")
    ] = False,
) -> None:
    """交互式逐条审阅 pending 提案：a 批准 / e 微调批准 / r 驳回 / s 跳过。"""
    root = resolve_project_root()
    resolved_staging = resolve_staging_db_path(staging, repo_root=root)
    resolved_ledger = resolve_ledger_db_path(ledger, repo_root=root)
    resolved_index = resolve_index_p1_db_path(index_p1, repo_root=root)
    resolved_spaces = resolve_spaces_config_path(repo_root=root)
    suffix = "" if resolved_staging.exists() else " (文件尚未创建，按空队列处理)"
    _console.print(f"[dim]staging.db: {resolved_staging}{suffix}[/dim]", soft_wrap=True)
    items = list_proposals(resolved_staging, review_status="pending")
    if not items:
        _console.print("[green]当前没有待审提案。[/green]")
        return

    for item in items:
        pid = item["proposal_id"]
        with contextlib.closing(sqlite3.connect(str(resolved_staging))) as chk_conn:
            cur_st = chk_conn.execute(
                "SELECT review_status FROM mutation_proposals WHERE proposal_id = ?",
                (pid,),
            ).fetchone()
        if cur_st is not None and str(cur_st[0]) != "pending":
            _console.print(f"[dim]跳过 #{pid}（当前状态已更新为 {cur_st[0]}）[/dim]")
            continue
        p_json = json.dumps(item["payload"], ensure_ascii=False, indent=2)
        d_json = json.dumps(item["audit_diff"], ensure_ascii=False, indent=2)
        body = (
            f"[bold]操作类型:[/bold] {item['op_type']}\n"
            f"[bold]理由:[/bold] {item['rationale']}\n"
            f"[bold]Payload:[/bold]\n{p_json}\n"
            f"[bold]体检 Diff:[/bold]\n{d_json}"
        )
        _console.print(Panel(body, title=f"提案 #{pid} ({item['idempotency_key']})"))
        choice = typer.prompt("请选择 [a=批准 / e=微调JSON后批准 / r=驳回 / s=跳过]", default="s")
        c = choice.strip().lower()
        if c == "a":
            res = approve_proposal(
                pid,
                staging_db_path=resolved_staging,
                ledger_db_path=resolved_ledger,
                index_p1_db_path=resolved_index,
                allow_official_canon=allow_official_canon,
                force_override=force_override,
                skip_embed=skip_embed,
                repo_root=root,
                spaces_config_path=resolved_spaces,
            )
            _console.print(f"[green]已批准 #{pid}: {res}[/green]")
            if res.get("noop_unchanged") or (res.get("m3") or {}).get("status") == "NOOP_UNCHANGED":
                _console.print("[cyan]内容无变化，已跳过重复写入与向量化[/cyan]")
            if res.get("superseded_proposal_ids"):
                _console.print(
                    f"[dim]已自动 superseded 同文档旧提案: {res['superseded_proposal_ids']}[/dim]"
                )
        elif c == "e":
            raw_json = typer.prompt("请输入修改后的完整 JSON Payload")
            edited = json.loads(raw_json)
            res = approve_proposal(
                pid,
                staging_db_path=resolved_staging,
                ledger_db_path=resolved_ledger,
                index_p1_db_path=resolved_index,
                edited_payload=edited,
                allow_official_canon=allow_official_canon,
                force_override=force_override,
                skip_embed=skip_embed,
                repo_root=root,
                spaces_config_path=resolved_spaces,
            )
            _console.print(f"[green]已微调批准 #{pid}: {res}[/green]")
            if res.get("noop_unchanged") or (res.get("m3") or {}).get("status") == "NOOP_UNCHANGED":
                _console.print("[cyan]内容无变化，已跳过重复写入与向量化[/cyan]")
            if res.get("superseded_proposal_ids"):
                _console.print(
                    f"[dim]已自动 superseded 同文档旧提案: {res['superseded_proposal_ids']}[/dim]"
                )
        elif c == "r":
            reason = typer.prompt("请输入驳回理由", default="事实核验未通过")
            reject_proposal(pid, reason, staging_db_path=resolved_staging)
            _console.print(f"[yellow]已驳回 #{pid}[/yellow]")
        else:
            _console.print(f"跳过 #{pid}")


def main() -> None:
    """CLI 主入口。"""
    app()
