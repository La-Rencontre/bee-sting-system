"""WO-13 统一增量入库、建表 DDL 与 CRUD 运行时包（无 gfl_compiler 依赖）。"""

from gfl_engine.ingest.hash_contract import (
    HASH_CONTRACT_VERSION,
    build_chunk_vector_texts,
    compute_graph_node_hash,
    compute_tree_node_hash,
    compute_unified_embed_hash,
)
from gfl_engine.ingest.incremental_m3 import (
    apply_m3_delta,
    checkpoint_and_rebuild_manifest,
    create_rolling_backup,
    export_readable_markdown,
    has_missing_vectors,
)
from gfl_engine.ingest.incremental_p1 import (
    CartridgeLockedError,
    apply_ledger_and_p1_delta,
    compute_stored_document_fingerprint,
    resolve_space_ledger_path,
)
from gfl_engine.ingest.schema import (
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
    mutation_from_proposal_payload,
)
from gfl_engine.ingest.space_schema import (
    INDEX_P1_SCHEMA_SQL,
    LEDGER_SCHEMA_SQL,
    ensure_space_initialized,
    init_index_p1_db,
    init_ledger_db,
)

__all__ = [
    "FLEXIBLE_DOC_TYPES",
    "HASH_CONTRACT_VERSION",
    "INDEX_P1_SCHEMA_SQL",
    "LEDGER_SCHEMA_SQL",
    "STRICT_DOC_TYPES",
    "CartridgeLockedError",
    "DeltaManifest",
    "IngestBatch",
    "IngestDelta",
    "IngestMutation",
    "IngestSection",
    "IngestTagAssertion",
    "IngestUnit",
    "MediaAttachment",
    "apply_ledger_and_p1_delta",
    "apply_m3_delta",
    "build_chunk_vector_texts",
    "checkpoint_and_rebuild_manifest",
    "compute_document_fingerprint",
    "compute_graph_node_hash",
    "compute_stored_document_fingerprint",
    "compute_tree_node_hash",
    "compute_unified_embed_hash",
    "create_rolling_backup",
    "ensure_space_initialized",
    "export_readable_markdown",
    "has_missing_vectors",
    "init_index_p1_db",
    "init_ledger_db",
    "mutation_from_proposal_payload",
    "resolve_space_ledger_path",
]
