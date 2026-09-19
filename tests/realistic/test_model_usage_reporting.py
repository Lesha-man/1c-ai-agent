from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from integrations.local_runtime_config import LocalRuntimeConfig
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


def _config() -> LocalRuntimeConfig:
    return cast(LocalRuntimeConfig, cast(Any, SimpleNamespace(schema_version=1)))


def _telemetry(
    usage: tuple[int | None, int | None, int | None, float | None],
    cache_usage: tuple[int | None, int | None, int | None],
) -> SessionTelemetry:
    return cast(
        SessionTelemetry,
        cast(Any, SimpleNamespace(model=_ModelTelemetry(usage, cache_usage))),
    )


def test_realistic_task_model_usage_preserves_cache_details() -> None:
    assert _task_model_usage_kwargs(
        _config(), _telemetry((120, 30, 150, 0.0125), (80, 12, 7)), {}
    ) == {
        "model_input_tokens": 120,
        "model_output_tokens": 30,
        "model_total_tokens": 150,
        "model_cost_usd": 0.0125,
        "model_cached_input_tokens": 80,
        "model_cache_write_tokens": 12,
        "model_reasoning_output_tokens": 7,
        "model_stages": None,
    }


def test_realistic_task_model_usage_preserves_unknown_cache_details() -> None:
    assert _task_model_usage_kwargs(
        _config(), _telemetry((120, 30, 150, None), (None, None, None)), {}
    ) == {
        "model_input_tokens": 120,
        "model_output_tokens": 30,
        "model_total_tokens": 150,
        "model_cost_usd": None,
        "model_cached_input_tokens": None,
        "model_cache_write_tokens": None,
        "model_reasoning_output_tokens": None,
        "model_stages": None,
    }


def test_realistic_task_model_usage_preserves_reported_stage_cache_details() -> None:
    stages = {
        "planning": {
            "provider": "openai-responses",
            "model": "gpt-5.6-terra",
            "input_tokens": 120,
            "cached_input_tokens": 80,
            "cache_write_tokens": 12,
            "cache_read_ratio": 80 / 120,
            "output_tokens": 30,
            "reasoning_output_tokens": 7,
        }
    }

    payload = _task_model_usage_kwargs(
        _config(),
        _telemetry((120, 30, 150, None), (80, 12, 7)),
        {"model_stages": stages},
    )

    assert payload["model_stages"] == stages


def test_realistic_task_model_usage_preserves_planner_follow_up_telemetry() -> None:
    follow_up = {
        "schema_version": 1,
        "model_turns": 1,
        "follow_up_calls": 1,
        "source_follow_up_calls": 1,
        "source_follow_up_by_capability": {
            "search_code": 0,
            "read_text": 1,
            "inspect_metadata": 0,
            "read_only_query": 0,
            "read_event_log": 0,
        },
        "documentation_follow_up_calls": 0,
    }
    stages = {
        "planning": {
            "provider": "openai-responses",
            "model": "gpt-5.6-terra",
            "turns": 1,
            "input_tokens": 120,
            "output_tokens": 30,
            "total_tokens": 150,
            "follow_up": follow_up,
        }
    }

    payload = _task_model_usage_kwargs(
        _config(),
        _telemetry((120, 30, 150, None), (None, None, None)),
        {"model_stages": stages},
    )

    assert payload["model_stages"] == stages
    reported = payload["model_stages"]
    assert isinstance(reported, dict)
    planning = reported["planning"]
    assert isinstance(planning, dict)
    assert planning["follow_up"] == follow_up
