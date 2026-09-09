from __future__ import annotations

from dataclasses import replace

from tests.golden.benchmark import TaskBenchmarkRecord, aggregate_records
from tests.golden.test_benchmark import _record


def _zero_turn_record() -> TaskBenchmarkRecord:
    return replace(
        _record("zero-turn"),
        planner_model_turns=0,
        model_turns=0,
        model_input_tokens=None,
        model_output_tokens=None,
        model_total_tokens=None,
        model_cached_input_tokens=None,
        model_cache_write_tokens=None,
        model_reasoning_output_tokens=None,
    )


def test_cache_aggregate_ignores_zero_turn_task_for_completeness() -> None:
    aggregate = aggregate_records((_record("known"), _zero_turn_record()))

    usage = aggregate["model_usage"]
    assert isinstance(usage, dict)
    assert usage["input_tokens"] == 100
    assert usage["cached_input_tokens"] == 60
    assert usage["cache_write_tokens"] == 20
    assert usage["cache_read_ratio"] == 0.6
    assert usage["output_tokens"] == 50
    assert usage["reasoning_output_tokens"] == 30
    assert usage["total_tokens"] == 150


def test_cache_aggregate_does_not_fabricate_usage_for_only_zero_turn_tasks() -> None:
    aggregate = aggregate_records((_zero_turn_record(),))

    usage = aggregate["model_usage"]
    assert isinstance(usage, dict)
    assert usage["input_tokens"] is None
    assert usage["cached_input_tokens"] is None
    assert usage["cache_write_tokens"] is None
    assert usage["cache_read_ratio"] is None
    assert usage["output_tokens"] is None
    assert usage["reasoning_output_tokens"] is None
    assert usage["total_tokens"] is None
