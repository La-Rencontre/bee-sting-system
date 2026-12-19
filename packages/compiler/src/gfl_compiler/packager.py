"""阶段 2B-2：纯 Python zstandard + tarfile 双包发布打包器、发版前质检门禁与解压自检。

产出与 bootstrap.py data 严格对齐：
- release_out/official_canon_core.tar.zst  （顶层 official_canon/，不含 media/ 与 -wal/-shm）
- release_out/official_canon_media.tar.zst （顶层 official_canon/media/ + media_manifest.json）
- release_out/SHA256SUMS.txt
- release_out/RELEASE_NOTES.md
"""

from __future__ import annotations

import contextlib
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

import lancedb
import pyarrow.parquet as pq
import zstandard as zstd

from gfl_compiler.db.sqlite_store import sha256_file, utc_now_iso
from gfl_compiler.media_packager import export_media_pack, verify_media_pack

CORE_ARCHIVE_NAME = "official_canon_core.tar.zst"
MEDIA_ARCHIVE_NAME = "official_canon_media.tar.zst"


def _open_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{Path(path).resolve().as_posix()}?mode=ro", uri=True)


def _lancedb_table_names(db: Any) -> set[str]:
    if hasattr(db, "list_tables"):
        res = db.list_tables()
        if hasattr(res, "tables"):
            return set(res.tables)
        return set(res)
    return set(db.table_names())


def _is_excluded_from_core(rel_posix: str) -> bool:
    low = rel_posix.lower()
    if low.endswith(("-wal", "-shm")):
        return True
    return low == "media_manifest.json" or low == "media" or low.startswith("media/")


def _fmt_mb(size_bytes: int) -> str:
    return f"{size_bytes / (1024 * 1024):.2f} MiB"


def run_preflight_checks(
    cartridge_dir: Path,
    *,
    repo_root: Path | None = None,
    embed_url: str | None = None,
    check_skeleton: bool = False,
    skeleton_output: Path | None = None,
) -> dict[str, Any]:
    """发版前门禁：跨表行数与 embed_hash 对齐、媒体完整性、可选向量对齐与骨架校验。"""
    cdir = Path(cartridge_dir).resolve()
    errors: list[str] = []
    warnings: list[str] = []
    stats: dict[str, Any] = {}

    ledger_p = cdir / "ledger.db"
    index_p = cdir / "index_p1.db"
    manifest_p = cdir / "manifest.json"

    for req in (ledger_p, index_p, manifest_p):
        if not req.is_file():
            errors.append(f"missing_required_file: {req.name}")

    wal_leaks = [
        p.relative_to(cdir).as_posix()
        for p in sorted(cdir.rglob("*"))
        if p.is_file() and p.name.endswith(("-wal", "-shm"))
    ]
    if wal_leaks:
        errors.append(f"sqlite_wal_shm_present: {wal_leaks}")

    if errors:
        return {"ok": False, "errors": errors, "warnings": warnings, "stats": stats}

    # 1) ledger <-> index_p1 基础行数校验
    with contextlib.closing(_open_ro(ledger_p)) as lconn:
        ledger_docs = int(
            lconn.execute("SELECT COUNT(*) FROM documents WHERE status = 'active'").fetchone()[0]
        )
        ledger_units = int(
            lconn.execute("SELECT COUNT(*) FROM raw_units WHERE status = 'active'").fetchone()[0]
        )

    p1_hash_by_cid: dict[str, str] = {}
    with contextlib.closing(_open_ro(index_p)) as iconn:
        for cid, eh in iconn.execute(
            "SELECT chunk_id, embed_hash FROM chunks WHERE index_in_rag = 1 AND status = 'active'"
        ).fetchall():
            p1_hash_by_cid[str(cid)] = str(eh or "")
        p1_total_chunks = int(iconn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])

    stats["ledger_active_docs"] = ledger_docs
    stats["ledger_active_units"] = ledger_units
    stats["index_p1_total_chunks"] = p1_total_chunks
    stats["index_p1_rag_active_chunks"] = len(p1_hash_by_cid)
    if ledger_docs <= 0 or p1_total_chunks <= 0:
        errors.append("empty_cartridge_database")

    # 2) vectors.lance <-> index_p1 embed_hash 对齐
    lance_dir = cdir / "vectors.lance"
    if lance_dir.is_dir():
        db = lancedb.connect(str(lance_dir))
        tbls = _lancedb_table_names(db)
        if "chunks" in tbls:
            c_tbl = db.open_table("chunks")
            c_arr = c_tbl.to_arrow()
            lance_rows = c_arr.num_rows
            stats["lance_chunks_rows"] = lance_rows
            cids = c_arr.column("chunk_id").to_pylist()
            ehs = (
                c_arr.column("embed_hash").to_pylist()
                if "embed_hash" in c_arr.column_names
                else [""] * lance_rows
            )
            mismatch = 0
            orphan_lance = 0
            for cid, eh in zip(cids, ehs, strict=True):
                cid_s = str(cid)
                if cid_s not in p1_hash_by_cid:
                    orphan_lance += 1
                elif p1_hash_by_cid[cid_s] and str(eh or "") != p1_hash_by_cid[cid_s]:
                    mismatch += 1
            stats["lance_embed_hash_mismatches"] = mismatch
            stats["lance_orphan_chunks"] = orphan_lance
            if mismatch > 0:
                errors.append(
                    f"embed_hash_mismatch: {mismatch} 条 vectors.lance/chunks 与 index_p1 不一致"
                )
        if "tree_nodes" in tbls:
            stats["lance_tree_nodes_rows"] = int(db.open_table("tree_nodes").count_rows())

    # 3) hipporag nodes.parquet <-> node_embeddings.parquet 对齐
    hip_dir = cdir / "hipporag"
    nodes_pq = hip_dir / "nodes.parquet"
    ne_pq = hip_dir / "node_embeddings.parquet"
    if nodes_pq.is_file() and ne_pq.is_file():
        n_ids = set(pq.read_table(nodes_pq, columns=["node_id"]).column("node_id").to_pylist())
        ne_ids = set(pq.read_table(ne_pq, columns=["node_id"]).column("node_id").to_pylist())
        missing_ne = len(n_ids - ne_ids)
        stats["hipporag_nodes"] = len(n_ids)
        stats["hipporag_node_embeddings"] = len(ne_ids)
        stats["hipporag_missing_embeddings"] = missing_ne
        if missing_ne > 0:
            errors.append(f"hipporag_missing_node_embeddings: {missing_ne} 个节点缺少向量")

    # 4) 媒体包完整性核验（若存在 media_manifest.json）
    if (cdir / "media_manifest.json").is_file():
        m_rep = verify_media_pack(cdir)
        stats["media_integrity"] = m_rep
        if not m_rep.get("pack_complete"):
            errors.append(
                f"media_integrity_failed: missing={m_rep.get('missing_assets')}, "
                f"corrupted={m_rep.get('corrupted_assets')}"
            )

    # 5) 可选跨端向量空间对齐门禁
    if embed_url:
        root = repo_root or Path(__file__).resolve().parents[4]
        v_script = root / "scripts" / "eval" / "verify_vector_alignment.py"
        if v_script.is_file():
            proc = subprocess.run(
                [
                    sys.executable,
                    str(v_script),
                    "--cartridge-dir",
                    str(cdir),
                    "--embed-url",
                    embed_url,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            stats["vector_alignment_rc"] = proc.returncode
            if proc.returncode != 0:
                msg = proc.stderr[-300:] or proc.stdout[-300:]
                errors.append(f"vector_alignment_failed: {msg}")

    # 6) 可选 AGENTS.md 骨架只读校验
    if check_skeleton:
        root = repo_root or Path(__file__).resolve().parents[4]
        s_script = root / "scripts" / "build_agents_skeleton.py"
        if s_script.is_file():
            cmd = [sys.executable, str(s_script), "--cartridge-dir", str(cdir), "--check"]
            if skeleton_output is not None:
                cmd.extend(["--output", str(skeleton_output)])
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            stats["skeleton_check_rc"] = proc.returncode
            if proc.returncode != 0:
                errors.append(f"agents_skeleton_check_failed: {proc.stdout[-300:]}")

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "stats": stats,
    }


def _pack_core_tar_zst(
    cartridge_dir: Path,
    output_path: Path,
    *,
    archive_prefix: str = "official_canon",
    zstd_level: int = 3,
) -> dict[str, Any]:
    cdir = Path(cartridge_dir).resolve()
    out_p = Path(output_path).resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)
    prefix = archive_prefix.strip("/")
    arc_prefix = f"{prefix}/" if prefix else ""

    entries: list[tuple[Path, str]] = []
    for fp in sorted(cdir.rglob("*")):
        if not fp.is_file():
            continue
        rel = fp.relative_to(cdir).as_posix()
        if _is_excluded_from_core(rel):
            continue
        entries.append((fp, f"{arc_prefix}{rel}"))

    cctx = zstd.ZstdCompressor(level=zstd_level)
    with (
        out_p.open("wb") as raw_out,
        cctx.stream_writer(raw_out) as zstream,
        tarfile.open(fileobj=zstream, mode="w|") as tf,
    ):
        for src, arcname in entries:
            tf.add(src, arcname=arcname)

    return {
        "output_path": str(out_p),
        "archive_name": out_p.name,
        "archive_prefix": prefix,
        "packed_files": len(entries),
        "archive_bytes": out_p.stat().st_size,
        "sha256": sha256_file(out_p),
    }


def _safe_extract_tar_zst(archive_path: Path, dest_dir: Path) -> list[str]:
    dest = Path(dest_dir).resolve()
    extracted: list[str] = []
    dctx = zstd.ZstdDecompressor()
    with (
        Path(archive_path).open("rb") as raw_in,
        dctx.stream_reader(raw_in) as zstream,
        tarfile.open(fileobj=zstream, mode="r|") as tf,
    ):
        for member in tf:
            norm = Path(member.name)
            if norm.is_absolute() or ".." in norm.parts:
                raise ValueError(f"压缩包存在非法路径穿越成员: {member.name}")
            target = (dest / norm).resolve()
            if dest not in target.parents and target != dest:
                raise ValueError(f"压缩包成员越界目标目录: {member.name}")
            tf.extract(member, path=dest, filter="data")
            if member.isfile():
                extracted.append(member.name)
    return extracted


def verify_release_archives_extract(
    *,
    source_cartridge_dir: Path,
    core_archive: Path,
    media_archive: Path | None = None,
    archive_prefix: str = "official_canon",
) -> dict[str, Any]:
    """将双包解压到隔离临时目录，验证防套娃、零 -wal/-shm 且核心文件 SHA-256 100% 匹配。"""
    src_dir = Path(source_cartridge_dir).resolve()
    prefix = archive_prefix.strip("/")
    tmp_root = Path(tempfile.mkdtemp(prefix="gfl_release_selftest_"))
    try:
        core_members = _safe_extract_tar_zst(core_archive, tmp_root)
        media_members: list[str] = []
        if media_archive is not None and Path(media_archive).is_file():
            media_members = _safe_extract_tar_zst(media_archive, tmp_root)

        extracted_root = tmp_root / prefix
        if not extracted_root.is_dir():
            raise AssertionError(f"解压后缺少顶层目录 {prefix}/")
        nested_dup = extracted_root / prefix
        if nested_dup.exists():
            raise AssertionError(f"检测到非法套娃目录: {prefix}/{prefix}/")

        wal_found = [
            p.relative_to(tmp_root).as_posix()
            for p in tmp_root.rglob("*")
            if p.is_file() and p.name.endswith(("-wal", "-shm"))
        ]
        if wal_found:
            raise AssertionError(f"解压产物残留 SQLite WAL/SHM 文件: {wal_found}")

        verified_files: list[str] = []
        for rel in ("ledger.db", "index_p1.db", "manifest.json"):
            src_f = src_dir / rel
            ext_f = extracted_root / rel
            if not ext_f.is_file():
                raise AssertionError(f"解压后缺少核心文件: {prefix}/{rel}")
            if sha256_file(src_f) != sha256_file(ext_f):
                raise AssertionError(f"解压文件 SHA-256 不一致: {prefix}/{rel}")
            verified_files.append(rel)

        if media_archive is not None and Path(media_archive).is_file():
            src_mm = src_dir / "media_manifest.json"
            ext_mm = extracted_root / "media_manifest.json"
            if not ext_mm.is_file():
                raise AssertionError(f"解压后缺少媒体清单: {prefix}/media_manifest.json")
            if sha256_file(src_mm) != sha256_file(ext_mm):
                raise AssertionError("解压 media_manifest.json SHA-256 不一致")
            verified_files.append("media_manifest.json")

        return {
            "ok": True,
            "core_members": len(core_members),
            "media_members": len(media_members),
            "verified_files": verified_files,
            "nested_prefix_clean": True,
            "wal_shm_clean": True,
        }
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def _render_release_notes(
    *,
    release_tag: str,
    repo_slug: str,
    core_meta: dict[str, Any],
    media_meta: dict[str, Any] | None,
) -> str:
    rows = [
        f"| `{core_meta['archive_name']}` | {_fmt_mb(core_meta['archive_bytes'])} "
        f"({core_meta['archive_bytes']:,} B) | `{core_meta['sha256']}` | "
        "必选核心卡带（底账 + P1 + 4B 向量 + HippoRAG 图谱） |"
    ]
    if media_meta is not None:
        rows.append(
            f"| `{media_meta['archive_name']}` | {_fmt_mb(media_meta['archive_bytes'])} "
            f"({media_meta['archive_bytes']:,} B) | `{media_meta['sha256']}` | "
            "可选立绘 / CG / 态势图媒体包 |"
        )
    tag_arg = f"--tag {release_tag}" if release_tag and release_tag != "latest" else "--tag latest"
    manual_cmds = [f"tar --zstd -xf {CORE_ARCHIVE_NAME} -C cartridges"]
    if media_meta is not None:
        manual_cmds.append(f"tar --zstd -xf {MEDIA_ARCHIVE_NAME} -C cartridges")

    return "\n".join(
        [
            f"# Official Canon Cartridge Release ({release_tag})",
            "",
            f"生成时间（UTC）：`{utc_now_iso()}`",
            "",
            "## 资产校验清单（`SHA256SUMS.txt`）",
            "",
            "| 文件名 | 体积 | SHA-256 | 说明 |",
            "| --- | ---: | --- | --- |",
            *rows,
            "",
            "## 一键下载并解压（推荐）",
            "",
            "```bash",
            f"uv run --no-project --with zstandard python scripts/bootstrap.py data "
            f"--repo {repo_slug} {tag_arg}",
            "```",
            "",
            "如仅需纯文本与向量核心包（跳过媒体图包），追加 `--core-only`。",
            "",
            "## 手动解压备选命令",
            "",
            "两份压缩包均携带 `official_canon/` 顶层前缀，解压到 `cartridges/` 即可无冲突合并：",
            "",
            "```bash",
            "mkdir -p cartridges",
            *manual_cmds,
            "```",
            "",
        ]
    )


def package_official_canon_release(
    *,
    cartridge_dir: Path,
    out_dir: Path,
    repo_root: Path | None = None,
    release_tag: str = "latest",
    repo_slug: str = "La-Rencontre/bee-sting-system",
    zstd_level: int = 3,
    run_preflight: bool = True,
    embed_url: str | None = None,
    check_skeleton: bool = False,
    skeleton_output: Path | None = None,
    verify_extract: bool = True,
) -> dict[str, Any]:
    """执行质检门禁 -> 生成双 .tar.zst + SHA256SUMS.txt + RELEASE_NOTES.md -> 解压防套娃自检。"""
    cdir = Path(cartridge_dir).resolve()
    odir = Path(out_dir).resolve()
    odir.mkdir(parents=True, exist_ok=True)

    preflight: dict[str, Any] = {"skipped": True, "ok": True}
    if run_preflight:
        preflight = run_preflight_checks(
            cdir,
            repo_root=repo_root,
            embed_url=embed_url,
            check_skeleton=check_skeleton,
            skeleton_output=skeleton_output,
        )
        if not preflight["ok"]:
            raise RuntimeError(
                "发版前质检门禁未通过，拒绝打包: " + "; ".join(preflight["errors"])
            )

    core_path = odir / CORE_ARCHIVE_NAME
    core_meta = _pack_core_tar_zst(
        cdir, core_path, archive_prefix="official_canon", zstd_level=zstd_level
    )

    media_meta: dict[str, Any] | None = None
    media_path: Path | None = None
    if (cdir / "media_manifest.json").is_file():
        media_path = odir / MEDIA_ARCHIVE_NAME
        res_m = export_media_pack(
            cdir,
            media_path,
            fmt="tar.zst",
            archive_prefix="official_canon",
            zstd_level=zstd_level,
        )
        media_meta = {
            **res_m,
            "archive_name": media_path.name,
        }

    # 写出 SHA256SUMS.txt
    sums_lines = [f"{core_meta['sha256']}  {core_meta['archive_name']}"]
    if media_meta is not None:
        sums_lines.append(f"{media_meta['sha256']}  {media_meta['archive_name']}")
    sums_path = odir / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    # 写出 RELEASE_NOTES.md
    notes_path = odir / "RELEASE_NOTES.md"
    notes_path.write_text(
        _render_release_notes(
            release_tag=release_tag,
            repo_slug=repo_slug,
            core_meta=core_meta,
            media_meta=media_meta,
        ),
        encoding="utf-8",
    )

    extract_check: dict[str, Any] = {"skipped": True, "ok": True}
    if verify_extract:
        extract_check = verify_release_archives_extract(
            source_cartridge_dir=cdir,
            core_archive=core_path,
            media_archive=media_path,
            archive_prefix="official_canon",
        )

    return {
        "ok": True,
        "cartridge_dir": str(cdir),
        "out_dir": str(odir),
        "preflight": preflight,
        "core_archive": core_meta,
        "media_archive": media_meta,
        "sha256sums_path": str(sums_path),
        "release_notes_path": str(notes_path),
        "extract_selftest": extract_check,
    }
