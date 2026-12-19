"""WO-13 增量 M3 向量同步、滚动备份、Markdown 导出与 manifest.json 收口门禁。"""

from __future__ import annotations

import contextlib
import json
import shutil
import sqlite3
import tarfile
import urllib.request
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import lancedb
import numpy as np
import pyarrow as pa

from gfl_engine.ingest.hash_contract import (
    HASH_CONTRACT_VERSION,
    build_chunk_vector_texts,
    compute_tree_node_hash,
    compute_unified_embed_hash,
)
from gfl_engine.ingest.incremental_p1 import resolve_space_ledger_path
from gfl_engine.ingest.schema import DeltaManifest
from gfl_engine.ingest.space_schema import (
    _load_doc_statuses,
    _load_entity_canon_names,
    normalize_cjk_ocr_spaces,
    sha256_file,
    utc_now_iso,
)

EmbedFn = Callable[[list[str]], np.ndarray]


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _safe_filename(name: str) -> str:
    return "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in name)


def _lancedb_table_names(db: Any) -> set[str]:
    if hasattr(db, "list_tables"):
        res = db.list_tables()
        if hasattr(res, "tables"):
            return set(res.tables)
        return set(res)
    return set(db.table_names())


def _lancedb_delete_ids(tbl: Any, col: str, ids: list[str], batch_size: int = 200) -> None:
    clean_ids = list(dict.fromkeys(str(i) for i in ids if i))
    for idx in range(0, len(clean_ids), batch_size):
        chunk = clean_ids[idx : idx + batch_size]
        quoted = ", ".join("'" + x.replace("'", "''") + "'" for x in chunk)
        tbl.delete(f"{col} IN ({quoted})")


def _checkpoint_sqlite(db_path: Path) -> None:
    if not db_path.exists():
        return
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.execute("PRAGMA journal_mode = DELETE;")
        conn.commit()
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        side = Path(f"{db_path}{suffix}")
        if side.exists():
            side.unlink()


def create_rolling_backup(
    cartridge_dir: Path,
    space_id: str,
    *,
    backups_root: Path | None = None,
    max_backups: int = 20,
) -> Path:
    """写前创建滚动快照（优先 .tar.zst，缺失 zstandard 时优雅回退 .tar.gz），默认保留 20 份。"""
    for db_p in (resolve_space_ledger_path(cartridge_dir), cartridge_dir / "index_p1.db"):
        if db_p.exists():
            conn = sqlite3.connect(str(db_p))
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            finally:
                conn.close()

    root = backups_root or (cartridge_dir.parent.parent / "backups")
    tier_dir = "dynamic" if space_id != "official_canon" else "static"
    dest_dir = root / tier_dir / space_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")

    def _add_cartridge_files(tf: tarfile.TarFile) -> None:
        if not cartridge_dir.exists():
            return
        for item in sorted(cartridge_dir.rglob("*")):
            rel = item.relative_to(cartridge_dir)
            if rel.parts and rel.parts[0] == "backups":
                continue
            tf.add(item, arcname=rel.as_posix(), recursive=False)

    try:
        import zstandard as zstd  # type: ignore[import-untyped]

        archive_path = dest_dir / f"{ts}.tar.zst"
        cctx = zstd.ZstdCompressor(level=3)
        with (
            archive_path.open("wb") as fh,
            cctx.stream_writer(fh) as zfh,
            tarfile.open(fileobj=zfh, mode="w|") as tf,
        ):
            _add_cartridge_files(tf)
    except ImportError:
        archive_path = dest_dir / f"{ts}.tar.gz"
        with tarfile.open(archive_path, "w:gz") as tf:
            _add_cartridge_files(tf)

    existing = sorted(
        [*dest_dir.glob("*.tar.zst"), *dest_dir.glob("*.tar.gz")],
        key=lambda p: p.name,
        reverse=True,
    )
    for old in existing[max(1, max_backups) :]:
        old.unlink(missing_ok=True)
    return archive_path


def export_readable_markdown(cartridge_dir: Path, out_dir: Path) -> dict[str, Any]:
    """将活跃文档与关联媒体附件导出为带 YAML Frontmatter 的纯可读 Markdown 目录。"""
    ledger_path = resolve_space_ledger_path(cartridge_dir)
    if not ledger_path.exists():
        raise FileNotFoundError(f"未找到底账库: {ledger_path}")

    out_dir.mkdir(parents=True, exist_ok=True)
    lconn = sqlite3.connect(f"file:{ledger_path.resolve().as_posix()}?mode=ro", uri=True)
    exported_docs = 0
    try:
        docs = lconn.execute(
            """
            SELECT doc_id, work, doc_type, title_cn, canon_tier, lang_primary, status, meta_json
            FROM documents
            WHERE status = 'active'
            ORDER BY work, doc_id
            """
        ).fetchall()

        media_by_doc: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        for aid, rel_p, cap, m_raw in lconn.execute(
            "SELECT asset_id, relative_path, paired_caption, meta_json FROM media_assets"
        ).fetchall():
            try:
                mobj = json.loads(m_raw or "{}")
            except json.JSONDecodeError:
                mobj = {}
            for d_id in mobj.get("doc_ids") or []:
                media_by_doc[str(d_id)].append(
                    (str(aid), str(rel_p), str(cap or mobj.get("ocr_text") or ""))
                )

        for did, work, doc_type, title_cn, tier, lang, status, m_raw in docs:
            doc_id = str(did)
            try:
                meta = json.loads(m_raw or "{}")
            except json.JSONDecodeError:
                meta = {}
            ymin = meta.get("story_year_min")
            ymax = meta.get("story_year_max")
            rel_ents = meta.get("related_entities") or []

            lines = [
                "---",
                f"doc_id: {doc_id}",
                f"work: {work}",
                f"doc_type: {doc_type}",
                f'title_cn: "{str(title_cn).replace(chr(34), chr(39))}"',
                f"canon_tier: {int(tier)}",
                f"lang_primary: {lang}",
                f"status: {status}",
                f"story_year_min: {ymin if ymin is not None else 'null'}",
                f"story_year_max: {ymax if ymax is not None else 'null'}",
                f"related_entities: {json.dumps(rel_ents, ensure_ascii=False)}",
                "---",
                "",
                f"# {title_cn}",
                "",
            ]

            secs = lconn.execute(
                "SELECT section_id, title_cn, meta_json FROM sections "
                "WHERE doc_id = ? ORDER BY section_order ASC",
                (doc_id,),
            ).fetchall()
            for sid, stitle, sm_raw in secs:
                lines.append(f"## {stitle}")
                try:
                    smeta = json.loads(sm_raw or "{}")
                except json.JSONDecodeError:
                    smeta = {}
                if smeta.get("summary_cn"):
                    lines.append(f"\n> {smeta['summary_cn']}\n")
                units = lconn.execute(
                    "SELECT unit_type, speaker_raw, text_primary FROM raw_units "
                    "WHERE section_id = ? AND status = 'active' ORDER BY unit_order ASC",
                    (sid,),
                ).fetchall()
                for _ut, spk, txt in units:
                    if spk:
                        lines.append(f"- **[{spk}]**: {txt}")
                    else:
                        lines.append(f"{txt}")
                lines.append("")

            doc_media = media_by_doc.get(doc_id)
            if doc_media:
                lines.append("## 关联媒体附件")
                for aid, rel_p, cap in doc_media:
                    lines.append(f"- ![{cap or aid}]({rel_p})")
                lines.append("")

            out_file = out_dir / f"{_safe_filename(doc_id)}.md"
            out_file.write_text("\n".join(lines), encoding="utf-8")
            exported_docs += 1
    finally:
        lconn.close()

    exported_media = 0
    media_src = cartridge_dir / "media"
    if media_src.exists():
        media_dst = out_dir / "media"
        shutil.copytree(media_src, media_dst, dirs_exist_ok=True)
        exported_media = sum(1 for p in media_dst.rglob("*") if p.is_file())

    return {
        "exported_docs": exported_docs,
        "exported_media_files": exported_media,
        "out_dir": str(out_dir),
    }


def _normalize_vecs(arr: np.ndarray, expected_rows: int, embed_dim: int) -> np.ndarray:
    mat = np.asarray(arr, dtype=np.float32)
    if mat.ndim == 1 and expected_rows == 1:
        mat = mat.reshape(1, -1)
    if mat.shape[0] != expected_rows:
        raise ValueError(f"向量行数不匹配: got {mat.shape[0]}, expected {expected_rows}")
    if mat.shape[1] < embed_dim:
        raise ValueError(f"向量维度不足: got {mat.shape[1]}, expected >= {embed_dim}")
    mat = mat[:, :embed_dim]
    if np.isnan(mat).any() or np.isinf(mat).any():
        raise ValueError("Embedding 结果包含 NaN/Inf")
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms = np.where(norms > 0.0, norms, 1.0)
    return (mat / norms).astype(np.float16)


def _default_local_embed_fn(
    texts: list[str],
    *,
    embed_url: str = "http://127.0.0.1:18081/v1/embeddings",
    embed_dim: int = 1024,
    embed_model_id: str = "Qwen/Qwen3-Embedding-4B",
) -> np.ndarray:
    if not texts:
        return np.zeros((0, embed_dim), dtype=np.float16)
    url = embed_url.rstrip("/")
    if not url.endswith("/embeddings"):
        url = f"{url}/embeddings"

    batches: list[np.ndarray] = []
    for start in range(0, len(texts), 16):
        batch = [t if t.strip() else "空白记录" for t in texts[start : start + 16]]
        payload = json.dumps(
            {"model": embed_model_id, "input": batch},
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        items = sorted(data["data"], key=lambda x: int(x.get("index", 0)))
        mat = np.asarray([it["embedding"] for it in items], dtype=np.float32)
        batches.append(_normalize_vecs(mat, len(batch), embed_dim))
    return np.vstack(batches) if batches else np.zeros((0, embed_dim), dtype=np.float16)


def _resolve_entity_names(cartridge_dir: Path, index_path: Path) -> dict[str, str]:
    ledger_path = resolve_space_ledger_path(cartridge_dir)
    if ledger_path.exists():
        lconn = sqlite3.connect(f"file:{ledger_path.resolve().as_posix()}?mode=ro", uri=True)
        try:
            has_ent = (
                lconn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entities'"
                ).fetchone()
                is not None
            )
            if has_ent:
                cols = {r[1] for r in lconn.execute("PRAGMA table_info(entities)").fetchall()}
                sql = (
                    "SELECT entity_id, canonical_name_cn, merged_into_entity_id FROM entities"
                    if "merged_into_entity_id" in cols
                    else "SELECT entity_id, canonical_name_cn, NULL FROM entities"
                )
                raw_names: dict[str, str] = {}
                redirects: dict[str, str] = {}
                for eid, cname, mto in lconn.execute(sql).fetchall():
                    if cname:
                        raw_names[str(eid)] = str(cname)
                    if mto:
                        redirects[str(eid)] = str(mto)
                if raw_names:
                    resolved: dict[str, str] = {}
                    for eid in raw_names:
                        cur = eid
                        seen = {cur}
                        while cur in redirects and redirects[cur] not in seen:
                            cur = redirects[cur]
                            seen.add(cur)
                        resolved[eid] = raw_names.get(cur) or raw_names[eid]
                    return resolved
        finally:
            lconn.close()
    return _load_entity_canon_names(cartridge_dir.parent.parent, index_path)


def _compute_tree_embed_hash(
    *,
    work: str,
    title_cn: str,
    section_title_cn: str,
    summary_cn: str,
    embed_model_id: str,
    embed_dim: int,
) -> str:
    return compute_tree_node_hash(
        work=work,
        title_cn=title_cn,
        section_title_cn=section_title_cn,
        summary_cn=summary_cn,
        embed_model_id=embed_model_id,
        embed_dim=embed_dim,
    )


def _find_missing_vector_ids(
    cartridge_dir: Path,
    index_path: Path,
) -> tuple[list[str], list[str]]:
    """对比 index_p1.db 活跃记录与 vectors.lance，返回尚未向量化的 chunk_id 与 section_id。"""
    if not index_path.exists():
        return [], []
    iconn = sqlite3.connect(f"file:{index_path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        expected_cids = [
            str(r[0])
            for r in iconn.execute("SELECT chunk_id FROM chunks WHERE index_in_rag = 1").fetchall()
        ]
        expected_sids = [
            str(r[0])
            for r in iconn.execute(
                "SELECT section_id FROM book_tree_nodes "
                "WHERE node_level = 'section' AND trim(summary_cn) != ''"
            ).fetchall()
        ]
    finally:
        iconn.close()

    if not expected_cids and not expected_sids:
        return [], []

    lance_dir = cartridge_dir / "vectors.lance"
    if not lance_dir.exists():
        return expected_cids, expected_sids

    db = lancedb.connect(str(lance_dir))
    existing_tbls = _lancedb_table_names(db)

    missing_c: list[str] = expected_cids
    if expected_cids and "chunks" in existing_tbls:
        c_tbl = db.open_table("chunks")
        n_c = int(c_tbl.count_rows())
        if n_c > 0:
            have_c = {
                str(x)
                for x in c_tbl.search()
                .select(["chunk_id"])
                .limit(n_c)
                .to_arrow()
                .column("chunk_id")
                .to_pylist()
            }
            missing_c = [cid for cid in expected_cids if cid not in have_c]

    missing_s: list[str] = expected_sids
    if expected_sids and "tree_nodes" in existing_tbls:
        t_tbl = db.open_table("tree_nodes")
        n_t = int(t_tbl.count_rows())
        if n_t > 0:
            have_s = {
                str(x)
                for x in t_tbl.search()
                .select(["section_id"])
                .limit(n_t)
                .to_arrow()
                .column("section_id")
                .to_pylist()
            }
            missing_s = [sid for sid in expected_sids if sid not in have_s]

    return missing_c, missing_s


def has_missing_vectors(cartridge_dir: Path) -> bool:
    """只读判断空间内是否存在 index_p1 有记录但 vectors.lance 尚未写入的缺失向量。"""
    mc, ms = _find_missing_vector_ids(cartridge_dir, cartridge_dir / "index_p1.db")
    return bool(mc or ms)


def _is_valid_vec(raw: Any, embed_dim: int) -> np.ndarray | None:
    if raw is None:
        return None
    arr = np.asarray(raw, dtype=np.float16)
    if arr.ndim != 1 or arr.shape[0] != embed_dim:
        return None
    if np.isnan(arr).any() or np.isinf(arr).any():
        return None
    return arr


def _load_chunk_vec_cache(
    db: Any,
    existing_tbls: set[str],
    *,
    doc_ids: list[str],
    embed_dim: int,
) -> dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]]:
    cache: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    if "chunks" not in existing_tbls or not doc_ids:
        return cache
    tbl = db.open_table("chunks")
    cols = set(tbl.schema.names)
    req = {"embed_hash", "text_vec", "summary_vec", "meta_vec"}
    if not req <= cols:
        return cache
    n_rows = int(tbl.count_rows())
    if n_rows <= 0:
        return cache
    sel_cols = ["embed_hash", "text_vec", "summary_vec", "meta_vec"]
    for start in range(0, len(doc_ids), 100):
        batch = doc_ids[start : start + 100]
        quoted = ", ".join("'" + x.replace("'", "''") + "'" for x in batch)
        rows = (
            tbl.search()
            .where(f"doc_id IN ({quoted})")
            .select(sel_cols)
            .limit(n_rows)
            .to_arrow()
            .to_pylist()
        )
        for row in rows:
            eh = str(row.get("embed_hash") or "")
            if not eh:
                continue
            tv = _is_valid_vec(row.get("text_vec"), embed_dim)
            sv = _is_valid_vec(row.get("summary_vec"), embed_dim)
            mv = _is_valid_vec(row.get("meta_vec"), embed_dim)
            if tv is not None and sv is not None and mv is not None:
                cache[eh] = (tv, sv, mv)
    return cache


def _load_tree_vec_cache(
    db: Any,
    existing_tbls: set[str],
    *,
    doc_ids: list[str],
    embed_model_id: str,
    embed_dim: int,
) -> dict[str, np.ndarray]:
    cache: dict[str, np.ndarray] = {}
    if "tree_nodes" not in existing_tbls or not doc_ids:
        return cache
    tbl = db.open_table("tree_nodes")
    cols = set(tbl.schema.names)
    req = {"work", "title_cn", "section_title_cn", "summary_cn", "summary_vec"}
    if not req <= cols:
        return cache
    n_rows = int(tbl.count_rows())
    if n_rows <= 0:
        return cache
    sel_cols = ["work", "title_cn", "section_title_cn", "summary_cn", "summary_vec"]
    for start in range(0, len(doc_ids), 100):
        batch = doc_ids[start : start + 100]
        quoted = ", ".join("'" + x.replace("'", "''") + "'" for x in batch)
        rows = (
            tbl.search()
            .where(f"doc_id IN ({quoted})")
            .select(sel_cols)
            .limit(n_rows)
            .to_arrow()
            .to_pylist()
        )
        for row in rows:
            sv = _is_valid_vec(row.get("summary_vec"), embed_dim)
            if sv is None:
                continue
            th = _compute_tree_embed_hash(
                work=str(row.get("work") or ""),
                title_cn=str(row.get("title_cn") or ""),
                section_title_cn=str(row.get("section_title_cn") or ""),
                summary_cn=str(row.get("summary_cn") or ""),
                embed_model_id=embed_model_id,
                embed_dim=embed_dim,
            )
            cache[th] = sv
    return cache


def checkpoint_and_rebuild_manifest(
    cartridge_dir: Path,
    *,
    space_id: str,
    tree_nodes_count: int | None = None,
    embed_dim: int = 1024,
    embed_model_id: str = "Qwen/Qwen3-Embedding-4B",
) -> dict[str, Any]:
    """执行 WAL 截断清理与文件校验和重算，输出标准 manifest.json。"""
    ledger_path = resolve_space_ledger_path(cartridge_dir)
    index_path = cartridge_dir / "index_p1.db"
    for p in (ledger_path, index_path):
        _checkpoint_sqlite(p)

    prev_mf_data: dict[str, Any] = {}
    prev_mf = cartridge_dir / "manifest.json"
    if prev_mf.exists():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            parsed_prev = json.loads(prev_mf.read_text(encoding="utf-8"))
            if isinstance(parsed_prev, dict):
                prev_mf_data = parsed_prev
    prev_min_ev = str(prev_mf_data.get("min_engine_version") or "0.1.0")

    files_meta: dict[str, Any] = {}
    for fname, p in (
        (ledger_path.name, ledger_path),
        ("index_p1.db", index_path),
        ("media_manifest.json", cartridge_dir / "media_manifest.json"),
    ):
        if p.exists():
            files_meta[fname] = {"bytes": p.stat().st_size, "sha256": sha256_file(p)}

    hip_dir = cartridge_dir / "hipporag"
    if hip_dir.exists():
        for hp in sorted(hip_dir.glob("*")):
            if hp.is_file():
                files_meta[f"hipporag/{hp.name}"] = {
                    "bytes": hp.stat().st_size,
                    "sha256": sha256_file(hp),
                }

    lance_dir = cartridge_dir / "vectors.lance"
    if tree_nodes_count is None:
        tree_nodes_count = 0
        if lance_dir.exists():
            db = lancedb.connect(str(lance_dir))
            if "tree_nodes" in _lancedb_table_names(db):
                tree_nodes_count = int(db.open_table("tree_nodes").count_rows())

    meta_kv: dict[str, str] = {}
    idx_p = cartridge_dir / "index_p1.db"
    if idx_p.exists():
        iconn = sqlite3.connect(f"file:{idx_p.resolve().as_posix()}?mode=ro", uri=True)
        try:
            meta_kv = dict(iconn.execute("SELECT key, value FROM db_meta").fetchall())
        finally:
            iconn.close()

    lance_bytes = _dir_size_bytes(lance_dir)
    media_bytes = _dir_size_bytes(cartridge_dir / "media")
    total_uncompressed = _dir_size_bytes(cartridge_dir)
    core_bytes = max(0, total_uncompressed - media_bytes)
    est_zstd_bytes = int(core_bytes * 0.42)
    stage3_ready = lance_dir.exists() and (lance_dir / "chunks.lance").exists()

    manifest: dict[str, Any] = {
        "schema_version": meta_kv.get("schema_version", "2.0"),
        "min_engine_version": prev_min_ev,
        "tag_registry_version": meta_kv.get("tag_registry_version", "2.0"),
        "hash_contract_version": HASH_CONTRACT_VERSION,
        "space_id": space_id,
        "ledger_db": ledger_path.name,
        "index_p1_db": "index_p1.db",
        "built_at": utc_now_iso(),
        "embed_model_id": embed_model_id,
        "embed_dim": embed_dim,
        "vector_dtype": "float16",
        "stage3_vectors_ready": stage3_ready,
        "tree_nodes_vectors_ready": tree_nodes_count > 0,
        "tree_nodes_count": tree_nodes_count,
        "core_bytes": core_bytes,
        "media_bytes": media_bytes,
        "uncompressed_bytes": total_uncompressed,
        "uncompressed_mb": round(total_uncompressed / (1024 * 1024), 2),
        "estimated_zstd_bytes": est_zstd_bytes,
        "estimated_zstd_mb": round(est_zstd_bytes / (1024 * 1024), 2),
        "vectors_lance_bytes": lance_bytes,
        "files": files_meta,
    }
    for media_key in (
        "media_manifest",
        "media_manifest_sha256",
        "elmo_media_count",
        "media_pack_optional",
    ):
        if media_key in prev_mf_data:
            manifest[media_key] = prev_mf_data[media_key]
    mm_p = cartridge_dir / "media_manifest.json"
    if mm_p.is_file():
        manifest["media_manifest"] = mm_p.name
        manifest["media_manifest_sha256"] = sha256_file(mm_p)
        manifest.setdefault("media_pack_optional", True)
    (cartridge_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest


def apply_m3_delta(
    cartridge_dir: Path,
    delta: DeltaManifest,
    *,
    space_id: str | None = None,
    allow_official_canon: bool = False,
    backup_static: bool = False,
    backups_root: Path | None = None,
    max_backups: int = 20,
    skip_backup: bool = False,
    enrich_mode: Literal["template_only", "cache_or_template"] = "template_only",
    enrichments_path: Path | None = None,
    embed_fn: EmbedFn | None = None,
    embed_url: str = "http://127.0.0.1:18081/v1/embeddings",
    colab_threshold: int = 5000,
    force_local: bool = False,
    embed_dim: int = 1024,
    embed_model_id: str = "Qwen/Qwen3-Embedding-4B",
) -> dict[str, Any]:
    """按 DeltaManifest 执行差量向量化、LanceDB 切片/章节级复用与 manifest.json 重建。"""
    eff_space = space_id or delta.space_id
    if eff_space == "official_canon" and not allow_official_canon:
        raise PermissionError(
            "拒绝未显式授权写入 official_canon（需传入 allow_official_canon=True）"
        )

    index_path = cartridge_dir / "index_p1.db"
    if not index_path.exists():
        raise FileNotFoundError(f"缺少派生索引 index_p1.db: {index_path}")

    m3_warnings = list(delta.warnings)
    model_mismatched = False
    manifest_path = cartridge_dir / "manifest.json"
    if manifest_path.exists():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            prev_mf = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(prev_mf, dict):
                prev_model = str(prev_mf.get("embed_model_id") or "").strip()
                prev_dim = prev_mf.get("embed_dim")
                if (prev_model and prev_model != embed_model_id) or (
                    isinstance(prev_dim, int) and prev_dim != embed_dim
                ):
                    model_mismatched = True
                    m_warn = (
                        f"向量模型配置不一致: manifest 为 ({prev_model}, dim={prev_dim})，"
                        f"本次为 ({embed_model_id}, dim={embed_dim})，已禁用旧向量复用"
                    )
                    if m_warn not in m3_warnings:
                        m3_warnings.append(m_warn)

    missing_chunks, missing_secs = _find_missing_vector_ids(cartridge_dir, index_path)
    eff_upserted_chunks = list(dict.fromkeys([*delta.upserted_chunk_ids, *missing_chunks]))
    eff_deleted_chunks = list(delta.deleted_chunk_ids)
    eff_upserted_secs = list(dict.fromkeys([*delta.upserted_section_ids, *missing_secs]))
    eff_deleted_secs = list(delta.deleted_section_ids)

    if (
        not eff_upserted_chunks
        and not eff_deleted_chunks
        and not eff_upserted_secs
        and not eff_deleted_secs
    ):
        manifest_out: dict[str, Any] | None = None
        if not manifest_path.exists():
            manifest_out = checkpoint_and_rebuild_manifest(
                cartridge_dir,
                space_id=eff_space,
                embed_dim=embed_dim,
                embed_model_id=embed_model_id,
            )
        return {
            "status": "NOOP_UNCHANGED",
            "space_id": eff_space,
            "backup_path": None,
            "encoded_chunks": 0,
            "embedded_chunks": 0,
            "reused_chunks": 0,
            "deleted_chunks": 0,
            "encoded_tree_nodes": 0,
            "embedded_tree_nodes": 0,
            "reused_tree_nodes": 0,
            "deleted_tree_nodes": 0,
            "manifest": manifest_out,
            "warnings": m3_warnings,
        }

    enrich_by_hash: dict[str, tuple[str, str, str]] = {}
    if enrich_mode == "cache_or_template":
        enr_p = enrichments_path or (
            cartridge_dir.parent.parent / "data" / "enrichments" / "enrichments.db"
        )
        if enr_p.exists():
            econn = sqlite3.connect(f"file:{enr_p.resolve().as_posix()}?mode=ro", uri=True)
            try:
                for r_hash, p_raw, mid in econn.execute(
                    "SELECT raw_hash, payload_json, model_id FROM llm_enrichments "
                    "WHERE task_type = 'chunk_refine' ORDER BY updated_at ASC"
                ).fetchall():
                    try:
                        p = json.loads(p_raw)
                        enrich_by_hash[str(r_hash)] = (
                            str(p.get("context_prefix") or ""),
                            str(p.get("summary_cn") or ""),
                            str(mid),
                        )
                    except json.JSONDecodeError:
                        continue
            finally:
                econn.close()

    eid_to_name = _resolve_entity_names(cartridge_dir, index_path)
    doc_statuses = _load_doc_statuses(cartridge_dir.parent.parent)

    chunk_rows_db: list[Any] = []
    sec_rows_db: list[Any] = []
    doc_titles: dict[str, str] = {}
    doc_years: dict[str, tuple[int | None, int | None]] = {}
    sec_eids: dict[str, set[str]] = defaultdict(set)
    sec_facet_years: dict[str, tuple[int | None, int | None]] = {}

    iconn = sqlite3.connect(f"file:{index_path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        if eff_upserted_chunks:
            ph_c = ",".join("?" for _ in eff_upserted_chunks)
            chunk_rows_db = iconn.execute(
                f"""
                SELECT chunk_id, doc_id, section_id, chunk_order, start_unit_order, end_unit_order,
                       start_record_id, end_record_id, space_id, raw_hash, canon_tier,
                       status, index_in_rag, raw_text, char_count, facets_json
                FROM chunks
                WHERE chunk_id IN ({ph_c}) AND index_in_rag = 1
                ORDER BY doc_id, section_id, chunk_order
                """,
                eff_upserted_chunks,
            ).fetchall()

        if eff_upserted_secs:
            ph_s = ",".join("?" for _ in eff_upserted_secs)
            sec_rows_db = iconn.execute(
                f"""
                SELECT section_id, doc_id, work, doc_type, title_cn, canon_tier, summary_cn
                FROM book_tree_nodes
                WHERE node_level = 'section' AND section_id IN ({ph_s})
                  AND trim(summary_cn) != ''
                ORDER BY doc_id, node_order, section_id
                """,
                eff_upserted_secs,
            ).fetchall()
            doc_titles = {
                str(did): str(tcn or "")
                for did, tcn in iconn.execute(
                    "SELECT doc_id, title_cn FROM book_tree_nodes WHERE node_level = 'doc'"
                ).fetchall()
            }
            for did_y, ymn, ymx in iconn.execute(
                "SELECT doc_id, MIN(start_year), MAX(end_year) "
                "FROM doc_timeline_links GROUP BY doc_id"
            ).fetchall():
                doc_years[str(did_y)] = (
                    int(ymn) if ymn is not None else None,
                    int(ymx) if ymx is not None else None,
                )
            for sid_e, eid_e in iconn.execute(
                f"SELECT DISTINCT c.section_id, ce.entity_id "
                f"FROM chunk_entities ce JOIN chunks c ON ce.chunk_id = c.chunk_id "
                f"WHERE c.section_id IN ({ph_s})",
                eff_upserted_secs,
            ).fetchall():
                if eid_e:
                    sec_eids[str(sid_e)].add(str(eid_e))
            for sid_f, f_raw in iconn.execute(
                f"SELECT section_id, facets_json FROM chunks WHERE section_id IN ({ph_s})",
                eff_upserted_secs,
            ).fetchall():
                try:
                    fobj = json.loads(f_raw or "{}")
                except json.JSONDecodeError:
                    continue
                for eid_l in fobj.get("lore.entity_ids") or ():
                    if eid_l:
                        sec_eids[str(sid_f)].add(str(eid_l))
                ymn_f = fobj.get("core.story_year_min")
                ymx_f = fobj.get("core.story_year_max")
                if isinstance(ymn_f, int) and str(sid_f) not in sec_facet_years:
                    sec_facet_years[str(sid_f)] = (
                        ymn_f,
                        ymx_f if isinstance(ymx_f, int) else None,
                    )
    finally:
        iconn.close()

    encode = embed_fn or (
        lambda texts: _default_local_embed_fn(
            texts,
            embed_url=embed_url,
            embed_dim=embed_dim,
            embed_model_id=embed_model_id,
        )
    )

    chunk_records: list[dict[str, Any]] = []
    text_inputs: list[str] = []
    summary_inputs: list[str] = []
    meta_inputs: list[str] = []
    for (
        cid,
        did,
        sid,
        c_ord,
        su,
        eu,
        s_rid,
        e_rid,
        sp_id,
        r_hash,
        tier,
        status,
        rag,
        raw_txt,
        c_len,
        f_raw,
    ) in chunk_rows_db:
        facets = json.loads(f_raw or "{}")
        doc_type = str(facets.get("core.doc_type") or "")
        work = str(facets.get("core.work") or "")
        title_cn = str(facets.get("core.title_cn") or "")
        sec_title = str(facets.get("core.section_title_cn") or "")

        cached = enrich_by_hash.get(str(r_hash))
        if cached is not None:
            ctx_p, sum_c, mdl = cached
        elif doc_type in {"codex", "dossier"}:
            kind_cn = "词典" if doc_type == "codex" else "档案"
            ctx_p = f"[{work} | {kind_cn}] {title_cn} - {sec_title}"
            sum_c = str(facets.get("core.summary_cn") or "")
            mdl = "codex_template_v1"
        else:
            ctx_p = str(facets.get("core.context_prefix") or "") or (
                f"[{work} | {doc_type}] {title_cn} - {sec_title}"
            )
            sum_c = str(facets.get("core.summary_cn") or "")
            mdl = "template_v1"

        t_vec_in, s_vec_in, m_vec_in = build_chunk_vector_texts(
            raw_text=str(raw_txt),
            facets=facets,
            eid_to_name=eid_to_name,
            context_prefix=ctx_p,
            summary_cn=sum_c,
        )

        emb_h = compute_unified_embed_hash(
            raw_hash=str(r_hash),
            space_id=str(sp_id),
            text_for_vec=t_vec_in,
            summary_for_vec=s_vec_in,
            meta_for_vec=m_vec_in,
            embed_model_id=embed_model_id,
            embed_dim=embed_dim,
            enrich_version="s1_v1",
            model_tag=mdl,
        )

        text_inputs.append(t_vec_in)
        summary_inputs.append(s_vec_in)
        meta_inputs.append(m_vec_in)
        chunk_records.append(
            {
                "chunk_id": str(cid),
                "doc_id": str(did),
                "section_id": str(sid),
                "chunk_order": int(c_ord),
                "start_unit_order": int(su),
                "end_unit_order": int(eu),
                "start_record_id": str(s_rid),
                "end_record_id": str(e_rid),
                "space_id": str(sp_id),
                "raw_hash": str(r_hash),
                "embed_hash": emb_h,
                "canon_tier": int(tier),
                "status": str(status),
                "index_in_rag": int(rag),
                "char_count": int(c_len),
                "facets_json": str(f_raw or "{}"),
            }
        )

    tree_records: list[dict[str, Any]] = []
    tree_inputs: list[str] = []
    tree_hashes: list[str] = []
    for sid_t, did_t, wk_t, dt_t, sec_title_t, tier_t, sum_t in sec_rows_db:
        sid_s = str(sid_t or "")
        did_s = str(did_t or "")
        sum_clean = normalize_cjk_ocr_spaces(str(sum_t or "").strip())
        if not (sid_s and sum_clean):
            continue
        wk_s = str(wk_t or "")
        dt_s = str(dt_t or "")
        doc_title_s = doc_titles.get(did_s) or did_s
        sec_title_s = str(sec_title_t or sid_s)
        ymn_t, ymx_t = doc_years.get(did_s) or sec_facet_years.get(sid_s, (None, None))
        tree_inputs.append(f"[{wk_s} | {doc_title_s} | {sec_title_s}] {sum_clean}")
        tree_hashes.append(
            _compute_tree_embed_hash(
                work=wk_s,
                title_cn=doc_title_s,
                section_title_cn=sec_title_s,
                summary_cn=sum_clean,
                embed_model_id=embed_model_id,
                embed_dim=embed_dim,
            )
        )
        tree_records.append(
            {
                "section_id": sid_s,
                "doc_id": did_s,
                "work": wk_s,
                "doc_type": dt_s,
                "title_cn": doc_title_s,
                "section_title_cn": sec_title_s,
                "summary_cn": sum_clean,
                "story_year_min": ymn_t,
                "story_year_max": ymx_t,
                "canon_tier": int(tier_t) if tier_t is not None else 30,
                "status": doc_statuses.get(did_s, "active"),
                "entity_ids_json": json.dumps(sorted(sec_eids.get(sid_s, ())), ensure_ascii=False),
            }
        )

    lance_dir = cartridge_dir / "vectors.lance"
    chunk_vec_cache: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    tree_vec_cache: dict[str, np.ndarray] = {}
    if lance_dir.exists() and not model_mismatched:
        ro_db = lancedb.connect(str(lance_dir))
        ro_tbls = _lancedb_table_names(ro_db)
        if chunk_records:
            chunk_vec_cache = _load_chunk_vec_cache(
                ro_db,
                ro_tbls,
                doc_ids=sorted({r["doc_id"] for r in chunk_records}),
                embed_dim=embed_dim,
            )
        if tree_records:
            tree_vec_cache = _load_tree_vec_cache(
                ro_db,
                ro_tbls,
                doc_ids=sorted({r["doc_id"] for r in tree_records}),
                embed_model_id=embed_model_id,
                embed_dim=embed_dim,
            )

    reused_idx: list[int] = []
    encode_idx: list[int] = []
    for idx, rec in enumerate(chunk_records):
        if rec["embed_hash"] in chunk_vec_cache:
            reused_idx.append(idx)
        else:
            encode_idx.append(idx)

    tree_reused_idx: list[int] = []
    tree_encode_idx: list[int] = []
    for idx, th in enumerate(tree_hashes):
        if th in tree_vec_cache:
            tree_reused_idx.append(idx)
        else:
            tree_encode_idx.append(idx)

    if len(encode_idx) > colab_threshold and not force_local:
        return {
            "status": "NEEDS_COLAB",
            "space_id": eff_space,
            "delta_chunks": len(encode_idx),
            "reused_chunks": len(reused_idx),
            "colab_threshold": colab_threshold,
            "warnings": m3_warnings,
        }

    backup_path: Path | None = None
    if not skip_backup and (eff_space != "official_canon" or backup_static):
        backup_path = create_rolling_backup(
            cartridge_dir,
            eff_space,
            backups_root=backups_root,
            max_backups=max_backups,
        )

    db = lancedb.connect(str(lance_dir))
    existing_tbls = _lancedb_table_names(db)
    vec_type = pa.list_(pa.float16(), embed_dim)

    def _to_fixed(arr: np.ndarray) -> pa.FixedSizeListArray:
        flat = pa.array(arr.astype(np.float16).reshape(-1), type=pa.float16())
        return pa.FixedSizeListArray.from_arrays(flat, embed_dim)

    chunk_del_ids = list(dict.fromkeys([*eff_deleted_chunks, *eff_upserted_chunks]))
    if "chunks" in existing_tbls and chunk_del_ids:
        _lancedb_delete_ids(db.open_table("chunks"), "chunk_id", chunk_del_ids)

    if chunk_records:
        n_c = len(chunk_records)
        t_vecs = np.zeros((n_c, embed_dim), dtype=np.float16)
        s_vecs = np.zeros((n_c, embed_dim), dtype=np.float16)
        m_vecs = np.zeros((n_c, embed_dim), dtype=np.float16)
        for idx in reused_idx:
            tv, sv, mv = chunk_vec_cache[chunk_records[idx]["embed_hash"]]
            t_vecs[idx] = tv
            s_vecs[idx] = sv
            m_vecs[idx] = mv
        if encode_idx:
            enc_t = _normalize_vecs(
                encode([text_inputs[i] for i in encode_idx]), len(encode_idx), embed_dim
            )
            enc_s = _normalize_vecs(
                encode([summary_inputs[i] for i in encode_idx]), len(encode_idx), embed_dim
            )
            enc_m = _normalize_vecs(
                encode([meta_inputs[i] for i in encode_idx]), len(encode_idx), embed_dim
            )
            for pos, idx in enumerate(encode_idx):
                t_vecs[idx] = enc_t[pos]
                s_vecs[idx] = enc_s[pos]
                m_vecs[idx] = enc_m[pos]

        c_schema = pa.schema(
            [
                pa.field("chunk_id", pa.string()),
                pa.field("doc_id", pa.string()),
                pa.field("section_id", pa.string()),
                pa.field("chunk_order", pa.int64()),
                pa.field("start_unit_order", pa.int64()),
                pa.field("end_unit_order", pa.int64()),
                pa.field("start_record_id", pa.string()),
                pa.field("end_record_id", pa.string()),
                pa.field("space_id", pa.string()),
                pa.field("raw_hash", pa.string()),
                pa.field("embed_hash", pa.string()),
                pa.field("canon_tier", pa.int64()),
                pa.field("status", pa.string()),
                pa.field("index_in_rag", pa.int64()),
                pa.field("char_count", pa.int64()),
                pa.field("facets_json", pa.string()),
                pa.field("text_vec", vec_type),
                pa.field("summary_vec", vec_type),
                pa.field("meta_vec", vec_type),
            ]
        )
        c_cols: dict[str, Any] = {
            k: pa.array([r[k] for r in chunk_records])
            for k in (
                "chunk_id",
                "doc_id",
                "section_id",
                "chunk_order",
                "start_unit_order",
                "end_unit_order",
                "start_record_id",
                "end_record_id",
                "space_id",
                "raw_hash",
                "embed_hash",
                "canon_tier",
                "status",
                "index_in_rag",
                "char_count",
                "facets_json",
            )
        }
        c_cols["text_vec"] = _to_fixed(t_vecs)
        c_cols["summary_vec"] = _to_fixed(s_vecs)
        c_cols["meta_vec"] = _to_fixed(m_vecs)
        c_tbl = pa.table(c_cols, schema=c_schema)
        if "chunks" in existing_tbls:
            db.open_table("chunks").add(c_tbl)
        else:
            db.create_table("chunks", data=c_tbl)

        # 将统一版 embed_hash 回写至 index_p1.db，保证 SQLite 与 LanceDB 哈希严格对齐
        if index_path.exists():
            with contextlib.closing(sqlite3.connect(str(index_path))) as w_iconn:
                w_iconn.executemany(
                    "UPDATE chunks SET embed_hash = ? WHERE chunk_id = ?",
                    [(r["embed_hash"], r["chunk_id"]) for r in chunk_records],
                )
                w_iconn.commit()

    sec_del_ids = list(dict.fromkeys([*eff_deleted_secs, *eff_upserted_secs]))
    if "tree_nodes" in existing_tbls and sec_del_ids:
        _lancedb_delete_ids(db.open_table("tree_nodes"), "section_id", sec_del_ids)

    if tree_records:
        n_t = len(tree_records)
        tn_vecs = np.zeros((n_t, embed_dim), dtype=np.float16)
        for idx in tree_reused_idx:
            tn_vecs[idx] = tree_vec_cache[tree_hashes[idx]]
        if tree_encode_idx:
            enc_tn = _normalize_vecs(
                encode([tree_inputs[i] for i in tree_encode_idx]),
                len(tree_encode_idx),
                embed_dim,
            )
            for pos, idx in enumerate(tree_encode_idx):
                tn_vecs[idx] = enc_tn[pos]
        include_tree_hash = True
        if "tree_nodes" in existing_tbls:
            include_tree_hash = "tree_hash" in set(db.open_table("tree_nodes").schema.names)

        tn_fields = [
            pa.field("section_id", pa.string()),
            pa.field("doc_id", pa.string()),
            pa.field("work", pa.string()),
            pa.field("doc_type", pa.string()),
            pa.field("title_cn", pa.string()),
            pa.field("section_title_cn", pa.string()),
            pa.field("summary_cn", pa.string()),
            pa.field("story_year_min", pa.int32()),
            pa.field("story_year_max", pa.int32()),
            pa.field("canon_tier", pa.int32()),
            pa.field("status", pa.string()),
            pa.field("entity_ids_json", pa.string()),
            pa.field("summary_vec", vec_type),
        ]
        tn_cols: dict[str, Any] = {
            "section_id": pa.array([r["section_id"] for r in tree_records], type=pa.string()),
            "doc_id": pa.array([r["doc_id"] for r in tree_records], type=pa.string()),
            "work": pa.array([r["work"] for r in tree_records], type=pa.string()),
            "doc_type": pa.array([r["doc_type"] for r in tree_records], type=pa.string()),
            "title_cn": pa.array([r["title_cn"] for r in tree_records], type=pa.string()),
            "section_title_cn": pa.array(
                [r["section_title_cn"] for r in tree_records], type=pa.string()
            ),
            "summary_cn": pa.array([r["summary_cn"] for r in tree_records], type=pa.string()),
            "story_year_min": pa.array(
                [r["story_year_min"] for r in tree_records], type=pa.int32()
            ),
            "story_year_max": pa.array(
                [r["story_year_max"] for r in tree_records], type=pa.int32()
            ),
            "canon_tier": pa.array([r["canon_tier"] for r in tree_records], type=pa.int32()),
            "status": pa.array([r["status"] for r in tree_records], type=pa.string()),
            "entity_ids_json": pa.array(
                [r["entity_ids_json"] for r in tree_records], type=pa.string()
            ),
            "summary_vec": _to_fixed(tn_vecs),
        }
        if include_tree_hash:
            tn_fields.append(pa.field("tree_hash", pa.string()))
            tn_cols["tree_hash"] = pa.array(tree_hashes, type=pa.string())
        tn_tbl = pa.table(tn_cols, schema=pa.schema(tn_fields))
        if "tree_nodes" in existing_tbls:
            db.open_table("tree_nodes").add(tn_tbl)
        else:
            db.create_table("tree_nodes", data=tn_tbl)

    manifest = checkpoint_and_rebuild_manifest(
        cartridge_dir,
        space_id=eff_space,
        embed_dim=embed_dim,
        embed_model_id=embed_model_id,
    )
    return {
        "status": "COMPLETED",
        "space_id": eff_space,
        "backup_path": str(backup_path) if backup_path else None,
        "encoded_chunks": len(encode_idx),
        "embedded_chunks": len(encode_idx),
        "reused_chunks": len(reused_idx),
        "deleted_chunks": len(chunk_del_ids),
        "encoded_tree_nodes": len(tree_encode_idx),
        "embedded_tree_nodes": len(tree_encode_idx),
        "reused_tree_nodes": len(tree_reused_idx),
        "deleted_tree_nodes": len(sec_del_ids),
        "manifest": manifest,
        "warnings": m3_warnings,
    }
