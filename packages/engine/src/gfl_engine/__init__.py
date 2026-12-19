"""《少女前线》核心只读检索引擎（零编译重依赖、零 MCP 协议依赖）。"""

from gfl_engine.embedder import EmbedderClient
from gfl_engine.envelope import (
    AdjacentPointer,
    BonusSignals,
    PayloadHit,
    QuarantineSample,
    QuarantineSignal,
    RetconAlert,
    SearchEnvelope,
    compact_bonus_signals,
    estimate_tokens,
)
from gfl_engine.equivalences import EntityEquivalenceMap
from gfl_engine.glossary import GlossaryIndex
from gfl_engine.inference_config import (
    EmbedderEndpointConfig,
    InferenceConfig,
    RerankerEndpointConfig,
    RuntimeInferenceConfig,
    find_llama_server,
    is_local_url,
    load_inference_config,
)
from gfl_engine.pillars.pillar2_vector import (
    INTENT_VIEW_WEIGHTS,
    PillarTwoVectorEngine,
    resolve_view_weights,
)
from gfl_engine.pillars.pillar3_graph import PillarThreeGraphEngine
from gfl_engine.pillars.script_index import PillarOneEngine
from gfl_engine.reranker import CrossSpaceReranker
from gfl_engine.space_registry import MultiSpaceEngine, SpaceConfig, SpaceRegistry
from gfl_engine.sqlite_uri import open_sqlite_readonly, to_readonly_sqlite_uri

__version__ = "0.1.0"

__all__ = [
    "INTENT_VIEW_WEIGHTS",
    "AdjacentPointer",
    "BonusSignals",
    "CrossSpaceReranker",
    "EmbedderClient",
    "EmbedderEndpointConfig",
    "EntityEquivalenceMap",
    "GlossaryIndex",
    "InferenceConfig",
    "MultiSpaceEngine",
    "PayloadHit",
    "PillarOneEngine",
    "PillarThreeGraphEngine",
    "PillarTwoVectorEngine",
    "QuarantineSample",
    "QuarantineSignal",
    "RerankerEndpointConfig",
    "RetconAlert",
    "RuntimeInferenceConfig",
    "SearchEnvelope",
    "SpaceConfig",
    "SpaceRegistry",
    "__version__",
    "compact_bonus_signals",
    "estimate_tokens",
    "find_llama_server",
    "is_local_url",
    "load_inference_config",
    "open_sqlite_readonly",
    "resolve_view_weights",
    "to_readonly_sqlite_uri",
]
