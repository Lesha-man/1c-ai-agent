from __future__ import annotations

from dataclasses import replace
from typing import cast

from tests.golden.benchmark import TaskBenchmarkRecord
from tests.realistic.benchmark import (
    RealisticBenchmarkReport,
    RealisticDiscoveryMetrics,
    RealisticTaskRecord,
    follow_up_candidates,
    performance_cliffs,
)


def _record(
    *,
    passed: bool = False,
    changed_resources: tuple[str, ...] = ("CommonModules/Git/Ext/Module.bsl",),
    unrelated_change_count: int = 0,
    failure_reasons: tuple[str, ...] | None = None,
) -> TaskBenchmarkRecord:
    if failure_reasons is None:
        failure_reasons = () if passed else ("oracle mismatch",)
    return TaskBenchmarkRecord(
        task_id="task-one",
        family="localized-bug",
        outcome="verified-pass" if passed else "failed",
        terminal_state="completed" if passed else "blocked",
        verified_pass=passed,
        first_attempt_pass=passed,
        recovery_pass=False,
        attempts=1,
        retries=0,
        planner_model_turns=1,
        model_turns=1,
        model_input_tokens=10,
        model_output_tokens=5,
        model_total_tokens=15,
        model_cost_usd=None,
        discovered_resources=("CommonModule.Git",),
        changed_resources=changed_resources,
        unrelated_change_count=unrelated_change_count,
        full_configuration_round_trips=1,
        dump_operations=1,
        full_dump_operations=1,
        load_operations=0,
        full_load_operations=0,
        designer_operations=1,
        database_update_operations=0,
        enterprise_operations=0,
        dump_seconds=1.0,
        load_seconds=0.0,
        designer_seconds=130.0,
        database_update_seconds=0.0,
        enterprise_seconds=0.0,
        wall_seconds=4.0,
        independent_verification_seconds=2.0,
        cleanup_succeeded=True,
        human_interventions=0,
        protected_repository_intact=True,
        failure_category="none" if passed else "product-bug",
        failure_reasons=failure_reasons,
    )


def _report_model_usage(records: tuple[TaskBenchmarkRecord, ...]) -> dict[str, object]:
    discovery = RealisticDiscoveryMetrics(2, 1, 1, 100, 25, False)
    report = RealisticBenchmarkReport(
        benchmark_id="realistic-test",
        benchmark_version="v1",
        product_commit="a" * 40,
        platform_version="8.3.27.1",
        source={"repository": "owner-real-cf", "revision": "b" * 64},
        model={},
        controls={},
        tasks=tuple(RealisticTaskRecord(record, discovery, 1, ()) for record in records),
        harness_gates={"test": True},
        follow_up_candidates=(),
    )
    aggregate = cast(dict[str, object], report.to_dict()["aggregate"])
    return cast(dict[str, object], aggregate["model_usage"])


def test_performance_cliffs_surface_expensive_realistic_paths() -> None:
    discovery = RealisticDiscoveryMetrics(120, 3, 8, 600_000, 150_000, True)
    cliffs = performance_cliffs(
        _record(),
        discovery,
        {
            "full_configuration_round_trips": 1,
            "discovery_candidate_count": 100,
            "discovery_context_bytes": 524_288,
            "designer_seconds": 120.0,
            "enterprise_seconds": 120.0,
        },
    )
    assert set(cliffs) == {
        "full-configuration-round-trip",
        "broad-discovery-candidate-set",
        "large-discovery-context",
        "discovery-truncated",
        "slow-designer-verification",
    }


def test_follow_up_candidates_include_only_failed_tasks() -> None:
    discovery = RealisticDiscoveryMetrics(2, 1, 1, 100, 25, False)
    failed = RealisticTaskRecord(_record(), discovery, 1, ())
    passed = RealisticTaskRecord(_record(passed=True), discovery, 1, ())
    candidates = follow_up_candidates((failed, passed))
    assert len(candidates) == 1
    assert candidates[0]["task_id"] == "task-one"
    assert candidates[0]["category"] == "product-bug"


def test_realistic_aggregate_reuses_complete_cache_usage_semantics() -> None:
    first = replace(
        _record(passed=True),
        model_input_tokens=100,
        model_cached_input_tokens=60,
        model_cache_write_tokens=10,
        model_output_tokens=20,
        model_reasoning_output_tokens=5,
        model_total_tokens=120,
    )
    second = replace(
        _record(passed=True),
        task_id="task-two",
        model_input_tokens=50,
        model_cached_input_tokens=20,
        model_cache_write_tokens=5,
        model_output_tokens=10,
        model_reasoning_output_tokens=2,
        model_total_tokens=60,
    )

    assert _report_model_usage((first, second)) == {
        "input_tokens": 150,
        "cached_input_tokens": 80,
        "cache_write_tokens": 15,
        "cache_read_ratio": 80 / 150,
        "output_tokens": 30,
        "reasoning_output_tokens": 7,
        "total_tokens": 180,
        "cost_usd": None,
    }


def test_realistic_aggregate_keeps_incomplete_cache_usage_unknown() -> None:
    complete = replace(
        _record(passed=True),
        model_input_tokens=100,
        model_cached_input_tokens=60,
        model_cache_write_tokens=10,
        model_output_tokens=20,
        model_reasoning_output_tokens=5,
        model_total_tokens=120,
    )
    incomplete = replace(
        _record(passed=True),
        task_id="task-two",
        model_input_tokens=50,
        model_cached_input_tokens=None,
        model_cache_write_tokens=None,
        model_output_tokens=10,
        model_reasoning_output_tokens=None,
        model_total_tokens=60,
    )

    assert _report_model_usage((complete, incomplete)) == {
        "input_tokens": 150,
        "cached_input_tokens": None,
        "cache_write_tokens": None,
        "cache_read_ratio": None,
        "output_tokens": 30,
        "reasoning_output_tokens": None,
        "total_tokens": 180,
        "cost_usd": None,
    }


def test_unavailable_workspace_snapshot_does_not_report_every_source_path_changed() -> None:
    discovery = RealisticDiscoveryMetrics(2, 1, 1, 100, 25, False)
    fake_changes = tuple(f"Catalogs/Catalog{i}.xml" for i in range(30_164))
    record = _record(
        changed_resources=fake_changes,
        unrelated_change_count=len(fake_changes),
        failure_reasons=(
            "source files missing: Catalogs/Catalog0.xml, Catalogs/Catalog1.xml",
            "realistic task end-to-end wall-time budget exhausted before workspace snapshot",
            "realistic task end-to-end wall-time budget exhausted",
        ),
    )
    task = RealisticTaskRecord(record, discovery, len(fake_changes), ())

    payload = task.to_dict()
    candidates = follow_up_candidates((task,))
    reported_changes = payload["changed_resources"]
    reported_reasons = payload["failure_reasons"]
    candidate_reasons = candidates[0]["reasons"]

    assert reported_changes == []
    assert payload["unrelated_change_count"] == 0
    assert payload["change_surface_count"] == 0
    assert payload["changed_resources_truncated"] is False
    assert payload["workspace_snapshot"] == {
        "status": "not_available",
        "reason": "deadline_exhausted",
    }
    assert isinstance(reported_reasons, list)
    assert not any(str(reason).startswith("source files missing:") for reason in reported_reasons)
    assert isinstance(candidate_reasons, list)
    assert not any(str(reason).startswith("source files missing:") for reason in candidate_reasons)


def test_available_workspace_snapshot_caps_reported_paths_but_preserves_total() -> None:
    discovery = RealisticDiscoveryMetrics(2, 1, 1, 100, 25, False)
    changes = tuple(f"Catalogs/Catalog{i}.xml" for i in range(120))
    task = RealisticTaskRecord(
        _record(changed_resources=changes, unrelated_change_count=17),
        discovery,
        len(changes),
        (),
    )

    payload = task.to_dict()
    reported_changes = payload["changed_resources"]

    assert isinstance(reported_changes, list)
    assert len(reported_changes) == 100
    assert reported_changes == list(changes[:100])
    assert payload["unrelated_change_count"] == 17
    assert payload["change_surface_count"] == 120
    assert payload["changed_resources_truncated"] is True
    assert payload["workspace_snapshot"] == {"status": "available", "reason": None}
