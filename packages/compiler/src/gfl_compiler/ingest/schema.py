"""WO-13 统一增量入库契约与双档位 Pydantic v2 校验模型（重导出自 gfl_engine.ingest.schema）。"""

from gfl_engine.ingest.schema import (
    _MUTATION_KEYS,
    _VOLATILE_DOC_META_KEYS,
    FLEXIBLE_DOC_TYPES,
    STRICT_DOC_TYPES,
    TAG_NAME_RE,
    DeltaManifest,
    IngestBatch,
    IngestDelta,
    IngestMutation,
    IngestSection,
    IngestTagAssertion,
    IngestUnit,
    MediaAttachment,
    compute_document_fingerprint,
    hash_canonical_document_payload,
    mutation_from_proposal_payload,
)

__all__ = [
    "FLEXIBLE_DOC_TYPES",
    "STRICT_DOC_TYPES",
    "TAG_NAME_RE",
    "_MUTATION_KEYS",
    "_VOLATILE_DOC_META_KEYS",
    "DeltaManifest",
    "IngestBatch",
    "IngestDelta",
    "IngestMutation",
    "IngestSection",
    "IngestTagAssertion",
    "IngestUnit",
    "MediaAttachment",
    "compute_document_fingerprint",
    "hash_canonical_document_payload",
    "mutation_from_proposal_payload",
]
