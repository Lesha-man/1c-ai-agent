from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from tests.golden.instrumentation import SessionTelemetry
from tests.realistic.runner import _task_model_usage_kwargs


class _ModelTelemetry:
    def __init__(
        self,
        usage: tuple[int | None, int | None, int | None, float | None],
        cache_usage: tuple[int | None, int | None, int | None],
    ) -> None:
        self._usage = usage
        self._cache_usage = cache_usage

    def usage(self) -> tuple[int | None, int | None, int | None, float | None]:
        return self._usage

    def cache_usage(self) -> tuple[int | None, int | None, int | None]:
        return self._cache_usage


def _telemetry(
    usage: tuple[int | None, int | None, int | None, float | None],
    cache_usage: tuple[int | None, int | None, int | None],
) -> SessionTelemetry:
    return cast(SessionTelemetry, cast(Any, SimpleNamespace(model=_ModelTelemetry(usage, cache_usage))))


def test_realistic_task_model_usage_preserves_cache_details() -> None:
    assert _task_model_usage_kwargs(
        _telemetry((120, 30, 150, 0.0125), (80, 12, 7))
    ) == {
        "model_input_tokens": 120,
        "model_output_tokens": 30,
        "model_total_tokens": 150,
        "model_cost_usd": 0.0125,
        "model_cached_input_tokens": 80,
        "model_cache_write_tokens": 12,
        "model_reasoning_output_tokens": 7,
    }


def test_realistic_task_model_usage_preserves_unknown_cache_details() -> None:
    assert _task_model_usage_kwargs(
        _telemetry((120, 30, 150, None), (None, None, None))
    ) == {
        "model_input_tokens": 120,
        "model_output_tokens": 30,
        "model_total_tokens": 150,
        "model_cost_usd": None,
        "model_cached_input_tokens": None,
        "model_cache_write_tokens": None,
        "model_reasoning_output_tokens": None,
    }
