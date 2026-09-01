from __future__ import annotations

from agent import _planner_context


def test_planner_policy_surfaces_exact_plan_identity_contract() -> None:
    policy = _planner_context._SYSTEM_POLICY

    for required in (
        "schema_version=1",
        "plan_id=task-state.expected_plan_id",
        "revision=task-state.next_plan_revision",
        "task_id=task-state.task_id",
        "task_goal=task-state.goal",
        "Never infer, recompute, rewrite, translate, normalize, or summarize these identity values",
    ):
        assert required in policy


def test_planner_policy_surfaces_exact_provenance_contract() -> None:
    policy = _planner_context._SYSTEM_POLICY

    for required in (
        "provenance_ids and resource evidence_ids",
        "exact evidence_id values",
        "exact follow-up segment IDs",
        "Never invent, rename, summarize, or derive evidence IDs",
        "Each mutating resource must cite at least one visible evidence item",
    ):
        assert required in policy


def test_planner_policy_surfaces_structural_metadata_invariants() -> None:
    policy = _planner_context._SYSTEM_POLICY

    for required in (
        "change_class=metadata",
        "expected_mutation=configuration-change",
        "exactly one mutating configuration-target",
        "dump_objects",
        "partial load_changes",
        "required Designer and database acceptance criteria",
        "check_configuration and update_database",
    ):
        assert required in policy
