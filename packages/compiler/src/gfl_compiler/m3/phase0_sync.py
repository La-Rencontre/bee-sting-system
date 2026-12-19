"""Phase 0：同步 tag_registry 语义新键至底账库并升级 enrichments.db Schema。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from gfl_compiler.db.sqlite_store import (
    init_enrichments_db,
    init_ledger_db,
    load_tag_registry,
    open_ledger_readonly,
)

REPO_ROOT = Path(__file__).resolve().parents[5]


def run_phase0_sync(*, repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    """不重跑 M1 建库，直接同步 tag_registry 至 ledger.db / index_p1.db 并升级 enrichments.db。"""
    reg_yaml = repo_root / "config" / "tag_registry.yaml"
    ledger_path = repo_root / "data" / "ledger.db"
    index_path = repo_root / "data" / "derived" / "index_p1.db"
    enrich_path = repo_root / "data" / "enrichments" / "enrichments.db"

    lconn = init_ledger_db(ledger_path, recreate=False)
    try:
        loaded_ledger = load_tag_registry(lconn, reg_yaml)
    finally:
        lconn.close()

    with open_ledger_readonly(ledger_path) as lro:
        reg_rows = lro.execute(
            """
            SELECT tag_name, namespace, display_name_cn, description_cn,
                   value_type, ui_priority, default_value_json,
                   searchable, display_mode, deprecated_alias, status,
                   llm_handling_rule, disclosure_required, allowed_values_json
            FROM tag_registry
            """
        ).fetchall()

    iconn = sqlite3.connect(str(index_path))
    try:
        idx_cols = {
            str(r[1]) for r in iconn.execute("PRAGMA table_info(tag_registry)").fetchall()
        }
        for col_name, col_decl in (
            ("llm_handling_rule", "TEXT NOT NULL DEFAULT ''"),
            ("disclosure_required", "INTEGER NOT NULL DEFAULT 0"),
            ("allowed_values_json", "TEXT NOT NULL DEFAULT '[]'"),
        ):
            if idx_cols and col_name not in idx_cols:
                iconn.execute(f"ALTER TABLE tag_registry ADD COLUMN {col_name} {col_decl}")
        iconn.executemany(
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
            reg_rows,
        )
        iconn.commit()
    finally:
        iconn.close()

    econn = init_enrichments_db(enrich_path, recreate=False)
    econn.close()
    return {
        "ledger_tag_registry_count": loaded_ledger,
        "index_p1_tag_registry_count": len(reg_rows),
        "enrichments_db_ready": enrich_path.exists(),
    }


def main() -> None:
    """CLI 入口：执行 Phase 0 微修同步。"""
    print(json.dumps(run_phase0_sync(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
