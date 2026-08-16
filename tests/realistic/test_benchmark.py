from __future__ import annotations

from tests.golden.benchmark import TaskBenchmarkRecord
from tests.realistic.benchmark import (
    RealisticDiscoveryMetrics,
    RealisticTaskRecord,
    follow_up_candidates,
    performance_cliffs,
)


def _record(*, passed: bool = False) -> TaskBenchmarkRecord:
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
        changed_resources=("CommonModules/Git/Ext/Module.bsl",),
        unrelated_change_count=0,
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
        failure_reasons=() if passed else ("oracle mismatch",),
    )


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
