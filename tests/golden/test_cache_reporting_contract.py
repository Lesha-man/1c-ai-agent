from __future__ import annotations

from dataclasses import replace

import pytest

from tests.golden.test_benchmark import _record


def test_task_cache_usage_serializes_complete_details() -> None:
    usage = _record("cache-contract").to_dict()["model_usage"]

    assert usage == {
        "input_tokens": 100,
        "cached_input_tokens": 60,
        "cache_write_tokens": 20,
        "cache_read_ratio": 0.6,
        "output_tokens": 50,
        "reasoning_output_tokens": 30,
        "total_tokens": 150,
        "cost_usd": None,
    }


def test_task_cache_usage_serializes_unknown_details_without_fabricating_zero() -> None:
    usage = _record(
        "cache-unknown",
        cached_input_tokens=None,
        cache_write_tokens=None,
        reasoning_output_tokens=None,
    ).to_dict()["model_usage"]

    assert isinstance(usage, dict)
    assert usage["cached_input_tokens"] is None
    assert usage["cache_write_tokens"] is None
    assert usage["cache_read_ratio"] is None
    assert usage["reasoning_output_tokens"] is None


@pytest.mark.parametrize(
    ("field", "value", "message"),
    (
        ("model_cached_input_tokens", 101, "model_cached_input_tokens"),
        ("model_cache_write_tokens", 101, "model_cache_write_tokens"),
        ("model_reasoning_output_tokens", 51, "model_reasoning_output_tokens"),
    ),
)
def test_task_cache_usage_rejects_impossible_token_relationships(
    field: str,
    value: int,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        replace(_record("cache-invalid"), **{field: value})
