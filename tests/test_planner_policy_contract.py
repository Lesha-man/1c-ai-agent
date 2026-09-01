from __future__ import annotations

from agent import _planner_context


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
