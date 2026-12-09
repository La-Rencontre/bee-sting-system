"""M1 全源静态原矿无损提取与独立底账建库总编排 CLI。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import yaml

from gfl_compiler.db.sqlite_store import (
    WarningLogger,
    init_enrichments_db,
    init_ledger_db,
    init_staging_db,
    load_known_retcons,
    load_tag_registry,
    upsert_tag_assertion,
)
from gfl_compiler.extractors.cf_clean_md import extract_cf_clean_md
from gfl_compiler.extractors.elmo_extras import extract_elmo_extras
from gfl_compiler.extractors.elmo_records import extract_elmo_records
from gfl_compiler.extractors.elmo_scripts import extract_elmo_scripts
from gfl_compiler.extractors.leaks_zip import extract_leaks_zip
from gfl_compiler.extractors.media_captions import extract_media_captions
from gfl_compiler.extractors.official_docx import extract_official_docx
from gfl_compiler.extractors.timeline_refs import extract_timeline_refs

REPO_ROOT = Path(__file__).resolve().parents[4]


def _resolve_source(sources: dict[str, Any], key: str) -> Path:
    if key not in sources:
        raise KeyError(f"配置文件缺少必需只读原矿键: {key}")
    path = Path(str(sources[key]))
    if not path.exists():
        raise FileNotFoundError(f"只读原矿路径不存在 ({key}): {path}")
    return path


def build_m1_ledger(
    *,
    config_path: Path,
    ledger_path: Path,
    staging_path: Path,
    recreate: bool = True,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    """根据 sources.local.yaml 构建不可变 ledger.db 与隔离 staging.db。"""
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    sources = cfg.get("sources") or {}

    excluded_names = {
        str(e.get("name", ""))
        for e in (cfg.get("excluded_sources") or [])
        if e.get("status") == "EXCLUDED"
    }

    elmo_data_dir = _resolve_source(sources, "elmo_site_data_dir")
    artbook_v1_en_docx = _resolve_source(sources, "artbook_v1_en_docx")
    artbook_v2_en_zip = _resolve_source(sources, "artbook_v2_en_zip")
    bakery_girl_en_docx = _resolve_source(sources, "bakery_girl_en_docx")
    leaks_zip_path = _resolve_source(sources, "leaks_zip")
    timeline_cleaned_json = _resolve_source(sources, "timeline_cleaned_json")

    warnings = WarningLogger(repo_root / "data" / "etl_warnings.jsonl", reset=recreate)
    ledger_conn = init_ledger_db(ledger_path, recreate=recreate)
    staging_conn = init_staging_db(staging_path, recreate=recreate)
    staging_conn.close()

    try:
        rec_stats = extract_elmo_records(
            ledger_conn,
            elmo_data_dir=elmo_data_dir,
            seed_alias_path=repo_root / "config" / "alias_map.json",
            generated_alias_path=repo_root / "config" / "alias_map.generated.json",
            jieba_dict_path=repo_root / "config" / "jieba_gfl_dict.txt",
            warnings=warnings,
        )
        alias_map = rec_stats.pop("unambiguous_alias_map")

        extras_stats = extract_elmo_extras(
            ledger_conn,
            elmo_data_dir=elmo_data_dir,
            alias_map=alias_map,
            warnings=warnings,
        )

        script_stats = extract_elmo_scripts(
            ledger_conn,
            elmo_data_dir=elmo_data_dir,
            unambiguous_alias_map=alias_map,
            warnings=warnings,
        )

        docx_stats = extract_official_docx(
            ledger_conn,
            artbook_v1_en_docx=artbook_v1_en_docx,
            artbook_v2_en_zip=artbook_v2_en_zip,
            bakery_girl_en_docx=bakery_girl_en_docx,
            warnings=warnings,
        )

        leaks_stats = extract_leaks_zip(
            ledger_conn,
            leaks_zip_path=leaks_zip_path,
            review_md_path=repo_root / "docs" / "leak_families_review.md",
            warnings=warnings,
        )

        timeline_stats = extract_timeline_refs(
            ledger_conn,
            elmo_timeline_js=elmo_data_dir / "timeline.js",
            cleaned_timeline_json=timeline_cleaned_json,
            warnings=warnings,
        )

        cf_clean_stats = extract_cf_clean_md(
            ledger_conn,
            intermediate_dir=repo_root / "data" / "intermediate",
            warnings=warnings,
        )

        media_cap_stats = extract_media_captions(
            ledger_conn,
            captions_json_path=repo_root / "data" / "intermediate" / "leak_maps_captions.json",
            warnings=warnings,
        )

        retcon_count = load_known_retcons(ledger_conn, repo_root / "config" / "known_retcons.yaml")
        tag_registry_count = load_tag_registry(
            ledger_conn, repo_root / "config" / "tag_registry.yaml"
        )
        enrich_conn = init_enrichments_db(
            repo_root / "data" / "enrichments" / "enrichments.db", recreate=False
        )
        enrich_conn.close()

        # 为已知 retcon 关联与 canonical_cluster_id 生成初始语义断言
        for old_rid, new_rid, topic in ledger_conn.execute(
            "SELECT old_record_id, new_record_id, topic FROM retcon_links"
        ).fetchall():
            for rid in (old_rid, new_rid):
                if rid:
                    upsert_tag_assertion(
                        ledger_conn,
                        assertion_id=f"assert:retcon:{rid}:core.has_retcon",
                        target_table="raw_units",
                        target_id=str(rid),
                        tag_name="core.has_retcon",
                        tag_value=True,
                        source="known_retcons",
                        priority=75,
                        reason=str(topic),
                    )
        for c_doc_id, cluster_id in ledger_conn.execute(
            """
            SELECT doc_id, canonical_cluster_id FROM documents
            WHERE canonical_cluster_id IS NOT NULL
            """
        ).fetchall():
            upsert_tag_assertion(
                ledger_conn,
                assertion_id=f"assert:doc:{c_doc_id}:core.canonical_cluster_id",
                target_table="documents",
                target_id=str(c_doc_id),
                tag_name="core.canonical_cluster_id",
                tag_value=str(cluster_id),
                source="ledger_builder",
                priority=55,
            )
        ledger_conn.commit()

        doc_summary = ledger_conn.execute(
            """
            SELECT work, doc_type, canon_tier, COUNT(*), SUM(is_primary_in_family)
            FROM documents
            GROUP BY work, doc_type, canon_tier
            ORDER BY canon_tier, work, doc_type
            """
        ).fetchall()
        unit_summary = ledger_conn.execute(
            """
            SELECT d.work, d.doc_type, u.canon_tier, COUNT(*), SUM(u.index_in_rag)
            FROM raw_units u
            JOIN documents d ON u.doc_id = d.doc_id
            GROUP BY d.work, d.doc_type, u.canon_tier
            ORDER BY u.canon_tier, d.work, d.doc_type
            """
        ).fetchall()
        sec_total = ledger_conn.execute("SELECT COUNT(*) FROM sections").fetchone()[0]
        doc_total = ledger_conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        unit_total = ledger_conn.execute("SELECT COUNT(*) FROM raw_units").fetchone()[0]
    finally:
        ledger_conn.close()

    stats = {
        "excluded_sources_respected": sorted(excluded_names),
        "elmo_records": rec_stats,
        "elmo_extras": extras_stats,
        "elmo_scripts": script_stats,
        "official_docx": docx_stats,
        "leaks_zip": leaks_stats,
        "timeline_refs": timeline_stats,
        "cf_clean_md": cf_clean_stats,
        "media_captions": media_cap_stats,
        "known_retcons_loaded": retcon_count,
        "tag_registry_loaded": tag_registry_count,
        "warnings_logged": warnings.count,
        "db_totals": {
            "documents": doc_total,
            "sections": sec_total,
            "raw_units": unit_total,
            "documents_breakdown": [
                {
                    "work": r[0],
                    "doc_type": r[1],
                    "canon_tier": r[2],
                    "doc_count": r[3],
                    "primary_count": r[4],
                }
                for r in doc_summary
            ],
            "raw_units_breakdown": [
                {
                    "work": r[0],
                    "doc_type": r[1],
                    "canon_tier": r[2],
                    "unit_count": r[3],
                    "rag_indexed_count": r[4],
                }
                for r in unit_summary
            ],
        },
    }
    stats_path = repo_root / "data" / "wo03_build_stats.json"
    stats_path.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    return stats


def main() -> None:
    """命令行入口：构建完整 M1 ledger.db 与 staging.db。"""
    parser = argparse.ArgumentParser(description="M1 全量静态原矿无损提取与独立底账建库")
    parser.add_argument(
        "--config",
        type=Path,
        default=REPO_ROOT / "config" / "sources.local.yaml",
        help="只读静态原矿 YAML 配置文件路径",
    )
    parser.add_argument(
        "--ledger",
        type=Path,
        default=REPO_ROOT / "data" / "ledger.db",
        help="输出不可变底账 ledger.db 路径",
    )
    parser.add_argument(
        "--staging",
        type=Path,
        default=REPO_ROOT / "data" / "staging.db",
        help="输出隔离提案库 staging.db 路径",
    )
    parser.add_argument(
        "--recreate",
        action="store_true",
        help="若目标库已存在则删除重建",
    )
    args = parser.parse_args()

    stats = build_m1_ledger(
        config_path=args.config,
        ledger_path=args.ledger,
        staging_path=args.staging,
        recreate=args.recreate,
    )
    print(json.dumps(stats["db_totals"], ensure_ascii=False, indent=2))
    print(f"ETL warnings logged: {stats['warnings_logged']}")


if __name__ == "__main__":
    main()
