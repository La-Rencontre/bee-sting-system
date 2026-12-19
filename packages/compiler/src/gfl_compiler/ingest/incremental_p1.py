"""WO-13 增量底层写入与局部 index_p1.db 投影引擎（重导出自 gfl_engine.ingest.incremental_p1）。"""

from gfl_engine.ingest.incremental_p1 import (
    REPO_ROOT,
    CartridgeLockedError,
    _compute_live_document_fingerprint,
    _delete_doc_projection,
    _ensure_ledger_schema_compat,
    _insert_sections_and_units,
    _probe_db_unlocked,
    _refresh_stored_document_fingerprint,
    _reproject_single_doc,
    _store_media_attachment,
    _upsert_tag_assertions,
    apply_ledger_and_p1_delta,
    compute_stored_document_fingerprint,
    resolve_space_ledger_path,
)

__all__ = [
    "REPO_ROOT",
    "CartridgeLockedError",
    "_compute_live_document_fingerprint",
    "_delete_doc_projection",
    "_ensure_ledger_schema_compat",
    "_insert_sections_and_units",
    "_probe_db_unlocked",
    "_refresh_stored_document_fingerprint",
    "_reproject_single_doc",
    "_store_media_attachment",
    "_upsert_tag_assertions",
    "apply_ledger_and_p1_delta",
    "compute_stored_document_fingerprint",
    "resolve_space_ledger_path",
]
