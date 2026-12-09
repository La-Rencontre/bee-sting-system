"""M3 全云端无人值守编译平面（Phase 0 同步 / 遥测预算守护 / Stage 1–4 编排）。"""

from __future__ import annotations

__all__ = ["BudgetGuard", "LiveStatusBoard"]


def __getattr__(name: str) -> object:
    if name in {"BudgetGuard", "LiveStatusBoard"}:
        from gfl_compiler.m3 import telemetry

        return getattr(telemetry, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
