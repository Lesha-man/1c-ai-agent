from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum


class ResourceLimitMode(StrEnum):
    """Choose whether bounded phase limits fail strictly or yield at safe boundaries."""

    STRICT = "strict"
    GRACEFUL = "graceful"


_RESOURCE_LIMIT_MODE: ContextVar[ResourceLimitMode] = ContextVar(
    "onec_agent_resource_limit_mode",
    default=ResourceLimitMode.STRICT,
)

_SOFT_RESOURCE_LIMIT_PREFIXES = (
    "planner model-turn budget exhausted",
    "planner source follow-up call budget exhausted",
    "planner source follow-up evidence budget exhausted",
    "planner official documentation lookup budget exhausted",
    "planner semantic correction budget exhausted",
    "repair model-turn budget exhausted",
    "repair loop time budget exhausted",
    "verification-only rerun budget exhausted",
    "attempt budget exhausted",
    "runtime cycle budget exhausted",
)


def current_resource_limit_mode() -> ResourceLimitMode:
    return _RESOURCE_LIMIT_MODE.get()


def graceful_resource_limits_enabled() -> bool:
    return current_resource_limit_mode() is ResourceLimitMode.GRACEFUL


def is_soft_resource_limit_reason(reason: str) -> bool:
    normalized = reason.strip().casefold()
    return any(
        normalized.startswith(prefix.casefold()) for prefix in _SOFT_RESOURCE_LIMIT_PREFIXES
    )


@contextmanager
def resource_limit_mode(mode: ResourceLimitMode) -> Iterator[None]:
    if not isinstance(mode, ResourceLimitMode):
        raise TypeError("mode must be a ResourceLimitMode")
    token = _RESOURCE_LIMIT_MODE.set(mode)
    try:
        yield
    finally:
        _RESOURCE_LIMIT_MODE.reset(token)


__all__ = [
    "ResourceLimitMode",
    "current_resource_limit_mode",
    "graceful_resource_limits_enabled",
    "is_soft_resource_limit_reason",
    "resource_limit_mode",
]
