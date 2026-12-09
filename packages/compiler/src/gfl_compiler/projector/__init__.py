"""M2 派生索引与三维目录投影器包。"""

from __future__ import annotations

__all__ = ["project_index_p1"]


def __getattr__(name: str) -> object:
    if name == "project_index_p1":
        from gfl_compiler.projector.projector_p1 import project_index_p1

        return project_index_p1
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
