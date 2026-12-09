"""staging.db 隔离提案写入与确定性冲突体检（严禁写正式 ledger.db）。"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gfl_engine.space_registry import resolve_space_ledger_path
from gfl_engine.sqlite_uri import open_sqlite_readonly

TAG_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")

ALLOWED_ANCHOR_TABLES = frozenset({"documents", "sections", "raw_units"})
SUPPORTED_OP_TYPES = frozenset(
    {
        "UPDATE_ALIAS",
        "MERGE_ENTITY",
        "ADD_TAG_ASSERTION",
        "REGISTER_TAG",
        "ADD_RETCON_LINK",
        "ADD_RETCON",  # 向下兼容历史别名
        "UPSERT_OPEN_CASE",
        "PROMOTE_DYNAMIC_LORE",
        "ADD_ENTITY",
        "UPDATE_RECORD_STATUS",
        "UPSERT_DOCUMENT",
        "PATCH_DOCUMENT",
        "DELETE_DOCUMENT",
        "RESTORE_DOCUMENT",
        "ATTACH_MEDIA",
    }
)

# 文档级 CRUD op_type → ingest 原语
DOCUMENT_CRUD_OPS: dict[str, str] = {
    "UPSERT_DOCUMENT": "upsert_doc",
    "PATCH_DOCUMENT": "patch_doc",
    "DELETE_DOCUMENT": "delete_doc",
    "RESTORE_DOCUMENT": "restore_doc",
    "ATTACH_MEDIA": "attach_media",
}
# Elmo 差量审计产出的提案（payload 为 {"mutation": ...}）
ELMO_INGEST_OPS: dict[str, str] = {
    "ELMO_NEW_DOC": "upsert_doc",
    "ELMO_MODIFIED_DOC": "upsert_doc",
}
ELMO_REVIEW_OP = "ELMO_REVIEW_UPSTREAM_REMOVED"
INGEST_AUDIT_OPS = frozenset({*DOCUMENT_CRUD_OPS, *ELMO_INGEST_OPS, ELMO_REVIEW_OP})


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


_open_ledger_ro = open_sqlite_readonly


def _contains_chunk_id_ref(obj: Any) -> bool:
    """递归检测是否违规包含派生索引层 chunk_id 引用。"""
    if isinstance(obj, str):
        low = obj.strip().lower()
        return low == "chunks" or ":chk:" in low or low.startswith("chk_")
    if isinstance(obj, list):
        return any(_contains_chunk_id_ref(x) for x in obj)
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).strip().lower() == "chunk_id":
                return True
            if _contains_chunk_id_ref(v):
                return True
    return False


def resolve_space_dir_for_store(
    target_store: str,
    *,
    repo_root: Path | None = None,
    spaces_config: Path | None = None,
) -> Path | None:
    """把 target_store(space_id) 解析为空间目录；解析失败返回 None。"""
    root = Path(repo_root) if repo_root else Path.cwd()
    if spaces_config and Path(spaces_config).exists():
        from gfl_engine.space_registry import SpaceRegistry

        with contextlib.suppress(Exception):
            reg = SpaceRegistry.from_yaml(Path(spaces_config))
            sdir = reg.resolve_space_dir(target_store, root)
            if sdir is not None:
                return sdir
    cand = root / "cartridges" / target_store
    return cand if cand.exists() else None


def _space_ledger_path(sdir: Path | None) -> Path | None:
    if sdir is None:
        return None
    cand = resolve_space_ledger_path(sdir)
    return cand if cand.exists() else None


def _build_ingest_mutation(
    op_type: str,
    target_store: str,
    payload: dict[str, Any],
) -> Any:
    """payload -> IngestMutation（official_canon 强制 strict，其余默认 flexible）。"""
    from gfl_compiler.ingest import mutation_from_proposal_payload

    data: Any = payload
    inner = data.get("mutation") if isinstance(data, dict) else None
    if isinstance(inner, dict):
        data = inner
    data = dict(data)
    ingest_op = DOCUMENT_CRUD_OPS.get(op_type) or ELMO_INGEST_OPS.get(op_type)
    if ingest_op is None:
        raise ValueError(f"不是文档级 ingest op_type: {op_type}")
    data["op"] = ingest_op
    data["space_id"] = target_store
    if target_store == "official_canon":
        data["validation_mode"] = "strict"
    else:
        data["validation_mode"] = data.get("validation_mode") or "flexible"
    return mutation_from_proposal_payload(data, default_space_id=target_store)


def _audit_ingest_op(
    op_type: str,
    target_store: str,
    payload: dict[str, Any],
    *,
    repo_root: Path | None = None,
    spaces_config: Path | None = None,
    space_dir: Path | None = None,
) -> dict[str, Any]:
    """文档级 CRUD / Elmo 提案的只读校验与影响面估算。"""
    warnings: list[str] = []
    errors: list[str] = []
    diff: dict[str, Any] = {
        "op_type": op_type,
        "target_store": target_store,
        "warnings": warnings,
        "errors": errors,
    }
    is_official = target_store == "official_canon"
    inner_m = payload.get("mutation") if isinstance(payload, dict) else None
    raw_vm = (
        inner_m.get("validation_mode")
        if isinstance(inner_m, dict)
        else (payload.get("validation_mode") if isinstance(payload, dict) else None)
    )
    diff["validation_mode"] = "strict" if is_official else (str(raw_vm) if raw_vm else "flexible")
    if is_official:
        diff["official_canon_high_risk"] = True
        warnings.append(
            "official_canon_high_risk: 目标为只读官方正史卡带，需人工终审并显式允许写入"
        )

    if op_type == ELMO_REVIEW_OP:
        warnings.append("上游消失复核提案：批准仅确认审阅，绝不删除主库文档")
        diff["valid"] = True
        return diff

    if _contains_chunk_id_ref(payload):
        errors.append(f"{op_type} 严禁引用 chunk_id")
        diff["valid"] = False
        return diff

    try:
        mut = _build_ingest_mutation(op_type, target_store, payload)
    except Exception as exc:
        errors.append(f"文档提案解析/校验失败: {exc}")
        diff["valid"] = False
        return diff

    diff["doc_id"] = mut.doc_id
    diff["validation_mode"] = mut.validation_mode
    from gfl_compiler.ingest import (
        compute_document_fingerprint,
        compute_stored_document_fingerprint,
    )

    doc_fp = compute_document_fingerprint(mut)
    diff["ingest_fingerprint"] = doc_fp
    diff["unchanged_noop"] = False
    for w in mut.warnings:
        if w not in warnings:
            warnings.append(w)

    incoming_units = sum(len(s.units) for s in mut.sections)
    incoming_chars = sum(len(u.text_primary) for s in mut.sections for u in s.units)
    diff["incoming_units"] = incoming_units
    diff["incoming_attachments"] = len(mut.attachments)
    diff["estimated_chunks"] = (incoming_chars // 800 + 1) if incoming_chars else 0
    for att in mut.attachments:
        if not Path(att.source_path).is_file():
            errors.append(f"附件源文件不存在: {att.source_path}")

    sdir = space_dir or resolve_space_dir_for_store(
        target_store, repo_root=repo_root, spaces_config=spaces_config
    )
    ledger_p = _space_ledger_path(sdir)
    exists = False
    existing_units = 0
    existing_atts = 0
    existing_status = None
    unchanged_noop = False
    if ledger_p is not None:
        with contextlib.suppress(sqlite3.Error), _open_ledger_ro(ledger_p) as conn:
            row = conn.execute(
                "SELECT status FROM documents WHERE doc_id = ?", (mut.doc_id,)
            ).fetchone()
            if row is not None:
                exists = True
                existing_status = str(row[0])
                existing_units = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM raw_units WHERE doc_id = ? AND status = 'active'",
                        (mut.doc_id,),
                    ).fetchone()[0]
                )
                with contextlib.suppress(sqlite3.Error):
                    existing_atts = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM media_assets m, "
                            "json_each(m.meta_json, '$.doc_ids') j WHERE j.value = ?",
                            (mut.doc_id,),
                        ).fetchone()[0]
                    )
                if mut.op == "upsert_doc" and existing_status == "active":
                    unchanged_noop = compute_stored_document_fingerprint(conn, mut.doc_id) == doc_fp
    diff["space_dir_found"] = sdir is not None
    diff["target_doc_exists"] = exists
    diff["existing_status"] = existing_status
    diff["existing_units"] = existing_units
    diff["existing_attachments"] = existing_atts
    diff["unchanged_noop"] = unchanged_noop

    if unchanged_noop:
        warnings.append("文档内容与目标空间现存版本完全一致，无需重复入库")
    elif mut.op == "upsert_doc" and exists:
        warnings.append(f"doc_id 已存在，批准将覆盖更新: {mut.doc_id}")
    if mut.op in {"patch_doc", "delete_doc", "restore_doc", "attach_media"} and not exists:
        errors.append(f"目标文档不存在于空间 {target_store}: {mut.doc_id}")
    if mut.op == "restore_doc" and exists and existing_status == "active":
        warnings.append("文档当前已是 active，恢复操作无实际变化")
    if mut.op == "delete_doc" and mut.delete_mode == "hard":
        warnings.append("hard 删除将物理清除账本与索引，不可恢复")
    if is_official:
        diff["official_impact_summary"] = {
            "doc_id": mut.doc_id,
            "op": mut.op,
            "existing_units": existing_units,
            "incoming_units": incoming_units,
            "attachments": len(mut.attachments),
        }
    diff["valid"] = not errors
    return diff


def preview_ingest_mutation(
    op_type: str,
    target_store: str,
    payload: dict[str, Any],
    *,
    repo_root: Path | None = None,
    spaces_config: Path | None = None,
) -> dict[str, Any]:
    """纯只读预检：不写 staging.db，返回校验/冲突/影响面预览。"""
    if op_type not in INGEST_AUDIT_OPS:
        return {
            "op_type": op_type,
            "target_store": target_store,
            "valid": False,
            "errors": [f"preview_ingest_mutation 仅支持文档级 op_type: {sorted(INGEST_AUDIT_OPS)}"],
            "warnings": [],
            "would_write_staging": False,
        }
    diff = _audit_ingest_op(
        op_type, target_store, payload, repo_root=repo_root, spaces_config=spaces_config
    )
    diff["would_write_staging"] = False
    diff["requires_user_confirmation"] = bool(diff.get("official_canon_high_risk"))
    return diff


def _run_conflict_audit(
    ledger_conn: sqlite3.Connection,
    op_type: str,
    payload: dict[str, Any],
    *,
    private_ledger_db_path: Path | None = None,
    target_store: str | None = None,
    repo_root: Path | None = None,
    spaces_config: Path | None = None,
) -> dict[str, Any]:
    """在只读 ledger.db 上执行确定性合法性与冲突体检（严禁持久化引用 chunk_id 或篡改 sys.*）。"""
    if op_type in INGEST_AUDIT_OPS:
        return _audit_ingest_op(
            op_type,
            target_store or "private_notes",
            payload,
            repo_root=repo_root,
            spaces_config=spaces_config,
        )
    warnings: list[str] = []
    errors: list[str] = []
    diff: dict[str, Any] = {"op_type": op_type, "warnings": warnings, "errors": errors}

    if op_type == "UPDATE_ALIAS":
        eid = str(payload.get("entity_id") or "").strip()
        alias_text = str(payload.get("alias_text") or "").strip()
        lang = str(payload.get("lang") or "cn").strip()
        if not eid or not alias_text:
            errors.append("UPDATE_ALIAS 缺少 entity_id 或 alias_text")
        else:
            ent = ledger_conn.execute(
                "SELECT canonical_name_cn, category FROM entities WHERE entity_id = ?",
                (eid,),
            ).fetchone()
            if not ent:
                errors.append(f"目标实体不存在: {eid}")
            else:
                diff["target_entity"] = {
                    "entity_id": eid,
                    "canonical_name_cn": ent[0],
                    "category": ent[1],
                }

            existing = ledger_conn.execute(
                "SELECT entity_id, source FROM entity_aliases WHERE LOWER(alias_text) = LOWER(?)",
                (alias_text,),
            ).fetchall()
            other_eids = sorted({r[0] for r in existing if r[0] != eid})
            if other_eids:
                warnings.append(f"别名 '{alias_text}' 已归属于其他实体: {other_eids}")
            same_hits = [r for r in existing if r[0] == eid]
            diff["already_present_on_target"] = len(same_hits) > 0
            diff["conflicting_entities"] = other_eids
            diff["proposed_alias"] = {"alias_text": alias_text, "lang": lang}

    elif op_type == "MERGE_ENTITY":
        src_eid = str(payload.get("source_entity_id") or "").strip()
        dst_eid = str(payload.get("target_entity_id") or "").strip()
        if not src_eid or not dst_eid:
            errors.append("MERGE_ENTITY 缺少 source_entity_id 或 target_entity_id")
        elif src_eid == dst_eid:
            errors.append("MERGE_ENTITY 禁止自合并（source == target）")
        else:
            ent_cols = {
                row[1] for row in ledger_conn.execute("PRAGMA table_info(entities)").fetchall()
            }
            has_merged = "merged_into_entity_id" in ent_cols
            sel = (
                "SELECT entity_id, canonical_name_cn, merged_into_entity_id FROM entities "
                "WHERE entity_id IN (?, ?)"
                if has_merged
                else "SELECT entity_id, canonical_name_cn, NULL FROM entities "
                "WHERE entity_id IN (?, ?)"
            )
            found = {
                str(r[0]): (str(r[1]), r[2]) for r in ledger_conn.execute(sel, (src_eid, dst_eid))
            }
            if src_eid not in found:
                errors.append(f"源实体不存在: {src_eid}")
            if dst_eid not in found:
                errors.append(f"目标主实体不存在: {dst_eid}")
            if src_eid in found and dst_eid in found:
                if found[dst_eid][1] == src_eid:
                    errors.append(f"检测到双向合并环路: {src_eid} <-> {dst_eid}")
                if found[src_eid][1]:
                    warnings.append(
                        f"源实体 {src_eid} 已重定向至 {found[src_eid][1]}，批准后改向 {dst_eid}"
                    )
                diff["source_entity"] = {"entity_id": src_eid, "name": found[src_eid][0]}
                diff["target_entity"] = {"entity_id": dst_eid, "name": found[dst_eid][0]}

    elif op_type == "ADD_TAG_ASSERTION":
        tbl = str(payload.get("target_table") or "").strip()
        tid = str(payload.get("target_id") or "").strip()
        tname = str(payload.get("tag_name") or "").strip()
        if "chunk_id" in payload or _contains_chunk_id_ref(tbl) or _contains_chunk_id_ref(tid):
            errors.append("严禁锚定派生索引层 chunk_id，仅允许 documents/sections/raw_units")
        elif tbl not in ALLOWED_ANCHOR_TABLES:
            errors.append(f"非法 target_table={tbl}，仅允许 {sorted(ALLOWED_ANCHOR_TABLES)}")
        if not tid or not tname:
            errors.append("ADD_TAG_ASSERTION 缺少 target_id 或 tag_name")
        elif tname.startswith("sys."):
            errors.append(f"安全拦截：严禁外部断言覆盖 sys.* 系统保留标签 ({tname})")
        elif not TAG_NAME_RE.fullmatch(tname):
            errors.append(
                "ADD_TAG_ASSERTION tag_name 必须符合 '<namespace>.<key>' 规范（禁止裸词），"
                f"收到: {tname!r}"
            )
        if not errors:
            registered = (
                ledger_conn.execute(
                    "SELECT 1 FROM tag_registry WHERE tag_name = ? AND status = 'active'",
                    (tname,),
                ).fetchone()
                is not None
            )
            if not registered:
                cand_privs: list[Path] = []
                if private_ledger_db_path and private_ledger_db_path.exists():
                    cand_privs.append(private_ledger_db_path)
                elif target_store and target_store not in {"official_canon", "ledger.db"}:
                    s_priv = _space_ledger_path(
                        resolve_space_dir_for_store(
                            target_store, repo_root=repo_root, spaces_config=spaces_config
                        )
                    )
                    if s_priv is not None:
                        cand_privs.append(s_priv)
                for p_path in cand_privs:
                    with contextlib.suppress(sqlite3.Error), _open_ledger_ro(p_path) as pconn:
                        has_tr = pconn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_registry'"
                        ).fetchone()
                        if (
                            has_tr
                            and pconn.execute(
                                "SELECT 1 FROM tag_registry WHERE tag_name = ?",
                                (tname,),
                            ).fetchone()
                        ):
                            registered = True
                            break
            if not registered:
                errors.append(
                    f"标签 {tname} 尚未在目标或官方 tag_registry 注册，请先通过 REGISTER_TAG 注册"
                )
        if not errors:
            col_pk = {"documents": "doc_id", "sections": "section_id", "raw_units": "record_id"}[
                tbl
            ]
            row = ledger_conn.execute(
                f"SELECT 1 FROM {tbl} WHERE {col_pk} = ?",
                (tid,),
            ).fetchone()
            if not row:
                warnings.append(
                    f"目标锚点 {tbl}:{tid} 尚未在官方底账中查得（若锚定私有空间可忽略）"
                )
            diff["assertion"] = {
                "target_table": tbl,
                "target_id": tid,
                "tag_name": tname,
                "tag_value": payload.get("tag_value"),
            }

    elif op_type == "REGISTER_TAG":
        tname = str(payload.get("tag_name") or "").strip()
        raw_ns = str(payload.get("namespace") or "").strip()
        ns = raw_ns or (tname.split(".", 1)[0] if "." in tname else "")
        cname = str(payload.get("display_name_cn") or "").strip()
        if not tname or not cname or not ns:
            errors.append("REGISTER_TAG 缺少 tag_name / namespace / display_name_cn")
        elif ns == "sys" or tname.startswith("sys."):
            errors.append(f"安全拦截：严禁注册或覆盖 sys.* 命名空间标签 ({tname})")
        elif not TAG_NAME_RE.fullmatch(tname):
            errors.append(
                "REGISTER_TAG tag_name 必须符合 '<namespace>.<key>' 规范（禁止裸词），"
                f"收到: {tname!r}"
            )
        elif raw_ns and not tname.startswith(f"{ns}."):
            errors.append(
                f"REGISTER_TAG 命名空间不一致：namespace={ns!r} 与 tag_name={tname!r} 前缀不匹配"
            )
        else:
            existing = ledger_conn.execute(
                "SELECT namespace, display_name_cn FROM tag_registry WHERE tag_name = ?",
                (tname,),
            ).fetchone()
            if existing:
                warnings.append(f"标签 {tname} 已存在于官方注册表（{existing[1]}）")
            diff["proposed_tag"] = {
                "tag_name": tname,
                "namespace": ns,
                "display_name_cn": cname,
                "disclosure_required": bool(payload.get("disclosure_required", False)),
            }

    elif op_type in {"ADD_RETCON_LINK", "ADD_RETCON"}:
        rid = str(payload.get("retcon_id") or "").strip()
        topic = str(payload.get("topic") or "").strip()
        old_rid = str(payload.get("old_record_id") or "").strip()
        new_rid = str(payload.get("new_record_id") or "").strip()
        if not rid or not topic or not old_rid or not new_rid:
            errors.append("ADD_RETCON_LINK 缺少 retcon_id / topic / old_record_id / new_record_id")
        elif _contains_chunk_id_ref([old_rid, new_rid]) or "chunk_id" in payload:
            errors.append("ADD_RETCON_LINK 严禁引用 chunk_id，必须锚定不可变 record_id")
        else:
            old_hit = ledger_conn.execute(
                "SELECT text_primary, canon_tier FROM raw_units WHERE record_id = ?", (old_rid,)
            ).fetchone()
            new_hit = ledger_conn.execute(
                "SELECT text_primary, canon_tier FROM raw_units WHERE record_id = ?", (new_rid,)
            ).fetchone()
            if not old_hit:
                warnings.append(f"old_record_id 尚未出现在当前底账: {old_rid}")
            if not new_hit:
                warnings.append(f"new_record_id 尚未出现在当前底账: {new_rid}")
            diff["retcon_id"] = rid
            diff["mark_old_superseded"] = bool(payload.get("mark_old_superseded", False))
            diff["old_preview"] = old_hit[0][:120] if old_hit else None
            diff["new_preview"] = new_hit[0][:120] if new_hit else None

    elif op_type == "UPSERT_OPEN_CASE":
        cid = str(payload.get("case_id") or "").strip()
        title = str(payload.get("title") or "").strip()
        summary_cn = str(payload.get("summary_cn") or "").strip()
        anchor_refs = payload.get("anchor_refs") or []
        if not cid or not title or not summary_cn:
            errors.append("UPSERT_OPEN_CASE 缺少 case_id / title / summary_cn")
        elif _contains_chunk_id_ref(anchor_refs) or "chunk_id" in payload:
            errors.append(
                "UPSERT_OPEN_CASE 锚点严禁包含派生层 chunk_id，仅允许 doc_id/section_id/record_id"
            )
        else:
            existing_case = None
            if private_ledger_db_path and private_ledger_db_path.exists():
                with _open_ledger_ro(private_ledger_db_path) as pconn:
                    has_tbl = (
                        pconn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='open_cases'"
                        ).fetchone()
                        is not None
                    )
                    if has_tbl:
                        existing_case = pconn.execute(
                            "SELECT title, status, priority FROM open_cases WHERE case_id = ?",
                            (cid,),
                        ).fetchone()
            diff["action"] = "update" if existing_case else "insert"
            if existing_case:
                diff["before"] = {
                    "title": existing_case[0],
                    "status": existing_case[1],
                    "priority": existing_case[2],
                }
            diff["after"] = {
                "case_id": cid,
                "title": title,
                "status": str(payload.get("status") or "open"),
                "priority": int(payload.get("priority", 50)),
            }

    elif op_type == "PROMOTE_DYNAMIC_LORE":
        note_id = str(payload.get("note_id") or "").strip()
        title_cn = str(payload.get("title_cn") or "").strip()
        text = str(payload.get("text") or "").strip()
        tier = int(payload.get("canon_tier", 35))
        if not note_id or not title_cn or not text:
            errors.append("PROMOTE_DYNAMIC_LORE 缺少 note_id / title_cn / text")
        elif tier < 30:
            errors.append(
                f"安全拦截：动态考据转正条目的 canon_tier={tier} 严禁低于 30（不得伪装为官方正史）"
            )
        elif _contains_chunk_id_ref(payload.get("linked_anchors") or []):
            errors.append("PROMOTE_DYNAMIC_LORE 关联锚点严禁引用 chunk_id")
        else:
            diff["promoted_entry"] = {
                "note_id": note_id,
                "title_cn": title_cn,
                "canon_tier": tier,
                "text_preview": text[:140],
                "target_space": "private_notes (quarantined dynamic tier >= 30)",
            }

    elif op_type == "ADD_ENTITY":
        eid = str(payload.get("entity_id") or "").strip()
        cname = str(payload.get("canonical_name_cn") or "").strip()
        if not eid or not cname:
            errors.append("ADD_ENTITY 缺少 entity_id 或 canonical_name_cn")
        else:
            exists = ledger_conn.execute(
                "SELECT canonical_name_cn FROM entities WHERE entity_id = ?", (eid,)
            ).fetchone()
            if exists:
                warnings.append(f"entity_id 已存在（批准将覆盖）: {eid} ({exists[0]})")
            diff["proposed_entity"] = {"entity_id": eid, "canonical_name_cn": cname}

    elif op_type == "UPDATE_RECORD_STATUS":
        rid = str(payload.get("record_id") or "").strip()
        if _contains_chunk_id_ref(rid) or "chunk_id" in payload:
            errors.append("UPDATE_RECORD_STATUS 严禁传入 chunk_id，仅允许 record_id")
        else:
            cur = ledger_conn.execute(
                "SELECT status, superseded_by, text_primary FROM raw_units WHERE record_id = ?",
                (rid,),
            ).fetchone()
            if not cur:
                errors.append(f"目标 record_id 不存在: {rid}")
            else:
                diff["before"] = {
                    "status": cur[0],
                    "superseded_by": cur[1],
                    "text": cur[2][:120],
                }
                diff["after"] = {
                    "status": payload.get("status"),
                    "superseded_by": payload.get("superseded_by"),
                }
    else:
        errors.append(f"不支持的 op_type: {op_type}")

    diff["valid"] = len(errors) == 0
    return diff


def propose_mutation(
    op_type: str,
    target_store: str,
    payload: dict[str, Any],
    rationale: str,
    idempotency_key: str,
    *,
    staging_db_path: Path,
    ledger_db_path: Path,
    private_ledger_db_path: Path | None = None,
    repo_root: Path | None = None,
    spaces_config_path: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """将跨层修改提案写入 staging.db，强制校验幂等键、同内容待审去重与只读确定性体检。"""
    if not idempotency_key.strip():
        raise ValueError("idempotency_key 不能为空")

    with contextlib.closing(sqlite3.connect(str(staging_db_path))) as sconn:
        sconn.execute("PRAGMA journal_mode = WAL;")
        existing = sconn.execute(
            """
            SELECT proposal_id, review_status, audit_diff_json
            FROM mutation_proposals
            WHERE idempotency_key = ?
            """,
            (idempotency_key,),
        ).fetchone()
        if existing:
            return {
                "status": "duplicate_ignored",
                "deduplicated": True,
                "proposal_id": existing[0],
                "review_status": existing[1],
                "idempotency_key": idempotency_key,
                "audit_diff": json.loads(existing[2] or "{}"),
            }

        with _open_ledger_ro(ledger_db_path) as lconn:
            audit_diff = _run_conflict_audit(
                lconn,
                op_type,
                payload,
                private_ledger_db_path=private_ledger_db_path,
                target_store=target_store,
                repo_root=repo_root,
                spaces_config=spaces_config_path,
            )

        if op_type in INGEST_AUDIT_OPS:
            target_doc_id = str(audit_diff.get("doc_id") or payload.get("doc_id") or "").strip()
            target_fp = str(audit_diff.get("ingest_fingerprint") or "").strip()
            if target_doc_id and target_fp:
                pend_rows = sconn.execute(
                    """
                    SELECT proposal_id, review_status, idempotency_key,
                           payload_json, audit_diff_json
                    FROM mutation_proposals
                    WHERE review_status = 'pending' AND target_store = ? AND op_type = ?
                    ORDER BY proposal_id ASC
                    """,
                    (target_store, op_type),
                ).fetchall()
                for p_id, p_status, p_key, p_raw, d_raw in pend_rows:
                    try:
                        d_obj = json.loads(d_raw or "{}")
                    except json.JSONDecodeError:
                        d_obj = {}
                    try:
                        pl_obj = json.loads(p_raw or "{}")
                    except json.JSONDecodeError:
                        pl_obj = {}
                    inner_pl = pl_obj.get("mutation") if isinstance(pl_obj, dict) else None
                    row_doc_id = str(
                        d_obj.get("doc_id")
                        or (inner_pl.get("doc_id") if isinstance(inner_pl, dict) else None)
                        or (pl_obj.get("doc_id") if isinstance(pl_obj, dict) else None)
                        or ""
                    ).strip()
                    row_fp = str(d_obj.get("ingest_fingerprint") or "").strip()
                    if row_doc_id == target_doc_id and row_fp == target_fp:
                        return {
                            "status": "duplicate_ignored",
                            "deduplicated": True,
                            "proposal_id": int(p_id),
                            "review_status": str(p_status),
                            "idempotency_key": idempotency_key,
                            "existing_idempotency_key": str(p_key),
                            "audit_diff": d_obj,
                        }

            if audit_diff.get("unchanged_noop") and not force:
                return {
                    "status": "noop_unchanged",
                    "proposal_id": None,
                    "deduplicated": True,
                    "unchanged_noop": True,
                    "idempotency_key": idempotency_key,
                    "audit_diff": audit_diff,
                    "message": (
                        "文档内容与目标空间现存版本完全一致，已拦截冗余提案"
                        "（如需强制入库请传 force=True）。"
                    ),
                }

        cur = sconn.execute(
            """
            INSERT INTO mutation_proposals (
                idempotency_key, op_type, target_store, payload_json,
                rationale, audit_diff_json, review_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                idempotency_key,
                op_type,
                target_store,
                json.dumps(payload, ensure_ascii=False),
                rationale,
                json.dumps(audit_diff, ensure_ascii=False),
                _utc_now_iso(),
            ),
        )
        sconn.commit()
        return {
            "status": "pending",
            "proposal_id": cur.lastrowid,
            "idempotency_key": idempotency_key,
            "audit_diff": audit_diff,
        }
