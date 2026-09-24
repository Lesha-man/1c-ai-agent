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
        "planner-evidence-contract.allowed_evidence",
        "Copy those evidence_id values verbatim",
        "context segment names",
        "Each mutating resource must cite at least one allowed evidence item",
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


def test_planner_policy_surfaces_exact_managed_form_execution_contract() -> None:
    policy = _planner_context._SYSTEM_POLICY

    for required in (
        "exactly one evidence-backed mutating configuration-target",
        "first dump_objects only with mutates=true",
        "load_changes only with mutates=true",
        "exactly two required acceptance criteria",
        "one Designer criterion and one Enterprise criterion",
        "exactly two verification steps",
        "Designer uses check_configuration",
        "Enterprise uses run_test",
        "no source/static/database acceptance criteria",
        "derive the parent object target <type>.<object>",
        "include assert-field-usable targeting exactly <control>",
        '"acceptance" object with exactly `name`, `preconditions`, `steps`, and',
        '"kind":"open-object-create-form"',
        '"kind":"assert-field-usable"',
        "never emit those placeholder literals",
        "do not navigate away before the field assertion",
    ):
        assert required in policy
