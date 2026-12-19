"""WO-13 增量更新总控 CLI：inbox / elmo-diff / export-readable。

用法::

    uv run python scripts/etl/run_incremental_update.py inbox --path inbox/ --space private_notes
    uv run python scripts/etl/run_incremental_update.py elmo-diff --snapshot snap/ \
        --ledger data/ledger.db --staging data/staging.db --report out/review_report.md
    uv run python scripts/etl/run_incremental_update.py export-readable \
        --space private_notes --out out/
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SIDECAR_SCRIPT = REPO_ROOT / "scripts" / "local_inference" / "sidecar.py"
DEFAULT_EMBED_URL = "http://127.0.0.1:18081/v1/embeddings"


def resolve_cartridge_dir(
    space_id: str,
    *,
    cartridge_dir: Path | None = None,
    spaces_config: Path | None = None,
    repo_root: Path = REPO_ROOT,
) -> Path:
    """显式 --cartridge-dir 优先；其次 spaces.yaml；最后 cartridges/<space_id>。"""
    if cartridge_dir is not None:
        return Path(cartridge_dir)
    cfg = spaces_config or (repo_root / "config" / "spaces.yaml")
    if Path(cfg).exists():
        try:
            from gfl_engine.space_registry import SpaceRegistry

            sdir = SpaceRegistry.from_yaml(Path(cfg)).resolve_space_dir(space_id, repo_root)
            if sdir is not None:
                return sdir
        except Exception:  # noqa: BLE001 - 配置异常时回退默认目录
            pass
    return repo_root / "cartridges" / space_id


def _sidecar(action: str, *extra: str) -> int:
    cmd = [sys.executable, str(SIDECAR_SCRIPT), action, *extra]
    return subprocess.run(cmd, check=False).returncode  # noqa: S603


def _classify_inbox_mutations(
    space_dir: Path,
    mutations: list[Any],
    *,
    force: bool = False,
) -> tuple[dict[str, int], list[dict[str, Any]]]:
    """只读预检各投递条目的目标状态（new / updated / skipped_unchanged）。"""
    from gfl_compiler.ingest import (
        compute_document_fingerprint,
        compute_stored_document_fingerprint,
        resolve_space_ledger_path,
    )

    counts = {"new": 0, "updated": 0, "skipped_unchanged": 0}
    items: list[dict[str, Any]] = []
    ledger_p = resolve_space_ledger_path(space_dir)

    lconn: sqlite3.Connection | None = None
    if ledger_p.exists():
        ro_uri = f"file:{ledger_p.resolve().as_posix()}?mode=ro"
        lconn = sqlite3.connect(ro_uri, uri=True)

    try:
        for m in mutations:
            fp = compute_document_fingerprint(m)
            action = "new"
            if lconn is not None:
                row = lconn.execute(
                    "SELECT status FROM documents WHERE doc_id = ?",
                    (m.doc_id,),
                ).fetchone()
                if row is not None:
                    doc_status = str(row[0])
                    if (
                        m.op == "upsert_doc"
                        and not force
                        and doc_status == "active"
                        and compute_stored_document_fingerprint(lconn, m.doc_id) == fp
                    ):
                        action = "skipped_unchanged"
                    else:
                        action = "updated"
                elif m.op in {"patch_doc", "delete_doc", "restore_doc", "attach_media"}:
                    action = "updated"
            elif m.op in {"patch_doc", "delete_doc", "restore_doc", "attach_media"}:
                action = "updated"

            counts[action] += 1
            items.append(
                {
                    "doc_id": m.doc_id,
                    "op": m.op,
                    "title_cn": m.title_cn,
                    "units": sum(len(s.units) for s in m.sections),
                    "attachments": len(m.attachments),
                    "action": action,
                    "ingest_fingerprint": fp,
                    "warnings": m.warnings,
                }
            )
    finally:
        if lconn is not None:
            lconn.close()
    return counts, items


def run_inbox(
    path: Path,
    *,
    space_id: str = "private_notes",
    cartridge_dir: Path | None = None,
    spaces_config: Path | None = None,
    dry_run: bool = False,
    allow_official_canon: bool = False,
    backup_static: bool = False,
    skip_embed: bool = False,
    auto_sidecar: bool = False,
    embed_url: str = DEFAULT_EMBED_URL,
    colab_threshold: int = 5000,
    embed_fn: Callable[..., Any] | None = None,
    backups_root: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """读取投递 -> 指纹预检 -> 账本+P1 -> M3；dry-run 仅校验并预览。"""
    from gfl_compiler.ingest import (
        apply_ledger_and_p1_delta,
        apply_m3_delta,
        checkpoint_and_rebuild_manifest,
        create_rolling_backup,
        has_missing_vectors,
        load_inbox_mutations,
        resolve_space_ledger_path,
    )

    if space_id == "official_canon" and not allow_official_canon and not dry_run:
        raise PermissionError("写入 official_canon 需显式传入 --allow-official-canon")

    batch = load_inbox_mutations(Path(path), space_id=space_id)
    sdir = resolve_cartridge_dir(space_id, cartridge_dir=cartridge_dir, spaces_config=spaces_config)
    counts, mut_items = _classify_inbox_mutations(sdir, batch.mutations, force=force)
    warnings = sorted({w for m in batch.mutations for w in m.warnings})
    summary: dict[str, Any] = {
        "command": "inbox",
        "space_id": space_id,
        "cartridge_dir": str(sdir),
        "dry_run": dry_run,
        "force": force,
        "mutation_count": len(batch.mutations),
        "new": counts["new"],
        "updated": counts["updated"],
        "skipped_unchanged": counts["skipped_unchanged"],
        "counts": counts,
        "mutations": mut_items,
        "warnings": warnings,
    }
    if dry_run or not batch.mutations:
        return summary

    started_sidecar = False
    pre_backup_done = False
    try:
        has_existing_db = (
            resolve_space_ledger_path(sdir).exists() or (sdir / "index_p1.db").exists()
        )
        if (
            has_existing_db
            and (counts["new"] > 0 or counts["updated"] > 0)
            and (space_id != "official_canon" or backup_static)
        ):
            bp = create_rolling_backup(sdir, space_id, backups_root=backups_root)
            summary["pre_write_backup_path"] = str(bp)
            pre_backup_done = True

        delta = apply_ledger_and_p1_delta(sdir, batch, space_id=space_id, force=force)
        summary["delta"] = delta.model_dump()
        summary["skipped_unchanged"] = len(delta.skipped_unchanged_doc_ids)
        if skip_embed:
            summary["m3_skipped"] = True
            mf_path = sdir / "manifest.json"
            if delta.affected_doc_ids or not mf_path.exists():
                summary["manifest_tree_nodes"] = checkpoint_and_rebuild_manifest(
                    sdir, space_id=space_id
                ).get("tree_nodes_count")
            else:
                with contextlib.suppress(OSError, json.JSONDecodeError):
                    summary["manifest_tree_nodes"] = json.loads(
                        mf_path.read_text(encoding="utf-8")
                    ).get("tree_nodes_count")
        else:
            needs_embed = bool(
                delta.upserted_chunk_ids or delta.upserted_section_ids
            ) or has_missing_vectors(sdir)
            if auto_sidecar and embed_fn is None and needs_embed:
                started_sidecar = _sidecar("start", "--profile", "embed-only") == 0
                summary["sidecar_started"] = started_sidecar
            m3 = apply_m3_delta(
                sdir,
                delta,
                space_id=space_id,
                allow_official_canon=allow_official_canon,
                backup_static=backup_static,
                backups_root=backups_root,
                skip_backup=pre_backup_done,
                embed_fn=embed_fn,
                embed_url=embed_url,
                colab_threshold=colab_threshold,
            )
            summary["m3"] = {k: v for k, v in m3.items() if k != "manifest"}
    finally:
        if started_sidecar:
            _sidecar("stop")
    return summary


def run_elmo_diff(
    snapshot: Path,
    ledger: Path,
    staging: Path,
    report: Path,
    *,
    source_name: str = "elmolibrary",
) -> dict[str, Any]:
    """严格只读：快照 -> 差量审计 -> 报告 -> 写 staging 待审提案（不写主库）。"""
    from gfl_compiler.ingest import (
        diff_elmo_candidates,
        load_elmo_snapshot_candidates,
        stage_elmo_diff_proposals,
        write_elmo_review_report,
    )

    candidates = load_elmo_snapshot_candidates(Path(snapshot))
    rep = diff_elmo_candidates(Path(ledger), candidates, source_name=source_name)
    rpt_path = write_elmo_review_report(rep, Path(report))
    stats = stage_elmo_diff_proposals(Path(staging), rep)
    return {
        "command": "elmo-diff",
        "candidates": len(candidates),
        "counts": rep.counts,
        "blocked": len(rep.blocked),
        "report_path": str(rpt_path),
        "staging_db": str(staging),
        "staged": stats,
    }


def run_export_readable(
    out: Path,
    *,
    space_id: str = "private_notes",
    cartridge_dir: Path | None = None,
    spaces_config: Path | None = None,
) -> dict[str, Any]:
    from gfl_compiler.ingest import export_readable_markdown

    sdir = resolve_cartridge_dir(space_id, cartridge_dir=cartridge_dir, spaces_config=spaces_config)
    res = export_readable_markdown(sdir, Path(out))
    return {"command": "export-readable", "space_id": space_id, "cartridge_dir": str(sdir), **res}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="WO-13 增量更新总控 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_in = sub.add_parser("inbox", help="本地多格式投递入库")
    p_in.add_argument("--path", type=Path, required=True)
    p_in.add_argument("--space", default="private_notes")
    p_in.add_argument("--cartridge-dir", type=Path, default=None)
    p_in.add_argument("--spaces-config", type=Path, default=None)
    p_in.add_argument("--dry-run", action="store_true")
    p_in.add_argument("--allow-official-canon", action="store_true")
    p_in.add_argument("--backup-static", action="store_true")
    p_in.add_argument("--skip-embed", action="store_true")
    p_in.add_argument("--auto-sidecar", action="store_true")
    p_in.add_argument("--embed-url", default=DEFAULT_EMBED_URL)
    p_in.add_argument("--colab-threshold", type=int, default=5000)
    p_in.add_argument("--force", action="store_true", help="跳过规范指纹短路，强制重投全部文档")

    p_el = sub.add_parser("elmo-diff", help="艾莫号图书馆严格只读差量审计")
    p_el.add_argument("--snapshot", type=Path, required=True)
    p_el.add_argument("--ledger", type=Path, required=True)
    p_el.add_argument("--staging", type=Path, required=True)
    p_el.add_argument("--report", type=Path, required=True)
    p_el.add_argument("--source-name", default="elmolibrary")

    p_ex = sub.add_parser("export-readable", help="导出动态空间为可读 Markdown")
    p_ex.add_argument("--space", default="private_notes")
    p_ex.add_argument("--cartridge-dir", type=Path, default=None)
    p_ex.add_argument("--spaces-config", type=Path, default=None)
    p_ex.add_argument("--out", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "inbox":
            result = run_inbox(
                args.path,
                space_id=args.space,
                cartridge_dir=args.cartridge_dir,
                spaces_config=args.spaces_config,
                dry_run=args.dry_run,
                allow_official_canon=args.allow_official_canon,
                backup_static=args.backup_static,
                skip_embed=args.skip_embed,
                auto_sidecar=args.auto_sidecar,
                embed_url=args.embed_url,
                colab_threshold=args.colab_threshold,
                force=args.force,
            )
        elif args.command == "elmo-diff":
            result = run_elmo_diff(
                args.snapshot,
                args.ledger,
                args.staging,
                args.report,
                source_name=args.source_name,
            )
        else:
            result = run_export_readable(
                args.out,
                space_id=args.space,
                cartridge_dir=args.cartridge_dir,
                spaces_config=args.spaces_config,
            )
    except PermissionError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
