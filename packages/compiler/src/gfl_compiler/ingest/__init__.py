"""WO-13 统一增量入库与 CRUD 核心引擎包。"""

from gfl_compiler.ingest.adapters import load_inbox_mutations, mutation_from_proposal_payload
from gfl_compiler.ingest.elmo_diff_adapter import (
    ElmoDiffReport,
    ElmoDocDiff,
    diff_elmo_candidates,
    load_elmo_snapshot_candidates,
    stage_elmo_diff_proposals,
    write_elmo_review_report,
)
from gfl_compiler.ingest.incremental_m3 import (
    apply_m3_delta,
    checkpoint_and_rebuild_manifest,
    create_rolling_backup,
    export_readable_markdown,
    has_missing_vectors,
)
from gfl_compiler.ingest.incremental_p1 import (
    CartridgeLockedError,
    apply_ledger_and_p1_delta,
    compute_stored_document_fingerprint,
    resolve_space_ledger_path,
)
from gfl_compiler.ingest.schema import (
    FLEXIBLE_DOC_TYPES,
    STRICT_DOC_TYPES,
    DeltaManifest,
    IngestBatch,
    IngestDelta,
    IngestMutation,
    IngestSection,
    IngestTagAssertion,
    IngestUnit,
    MediaAttachment,
    compute_document_fingerprint,
)

__all__ = [
    "FLEXIBLE_DOC_TYPES",
    "STRICT_DOC_TYPES",
    "CartridgeLockedError",
    "DeltaManifest",
    "ElmoDiffReport",
    "ElmoDocDiff",
    "IngestBatch",
    "IngestDelta",
    "IngestMutation",
    "IngestSection",
    "IngestTagAssertion",
    "IngestUnit",
    "MediaAttachment",
    "apply_ledger_and_p1_delta",
    "apply_m3_delta",
    "checkpoint_and_rebuild_manifest",
    "compute_document_fingerprint",
    "compute_stored_document_fingerprint",
    "create_rolling_backup",
    "diff_elmo_candidates",
    "export_readable_markdown",
    "has_missing_vectors",
    "load_elmo_snapshot_candidates",
    "load_inbox_mutations",
    "mutation_from_proposal_payload",
    "resolve_space_ledger_path",
    "stage_elmo_diff_proposals",
    "write_elmo_review_report",
]
