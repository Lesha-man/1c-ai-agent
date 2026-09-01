from __future__ import annotations

from types import SimpleNamespace

from tests.golden import _planner_reason_detail_class, _safe_diagnostic_enum_value


def test_luna_metadata_diagnostic_enum_values_are_allowlisted() -> None:
    secret = "SENSITIVE-NATIVE-DIAGNOSTIC"

    assert _safe_diagnostic_enum_value(None) == "none"
    assert _safe_diagnostic_enum_value(SimpleNamespace(value=secret)) == "other"
    assert secret not in _safe_diagnostic_enum_value(SimpleNamespace(value=secret))

    for value in (
        "failed",
        "timeout",
        "mutated",
        "after_reconciliation",
        "blocked",
        "write_text",
        "dump_objects",
        "load_changes",
    ):
        assert _safe_diagnostic_enum_value(SimpleNamespace(value=value)) == value


def test_luna_planner_shape_reason_details_are_value_free() -> None:
    prefix = "planner semantic validation failed: "
    cases = {
        "resource IDs must not contain duplicates": "duplicate-field",
        "plan resources must be within the bounded size": "plan-bounds",
        "resource discovery_step_id must reference a plan step": "step-binding",
        "step kind must be a PlanStepKind": "step-kind",
        "executable plan requires an implementation step": "missing-implementation",
        "replanning must preserve existing acceptance criterion IDs": "replanning-criteria",
    }

    for reason, expected in cases.items():
        assert _planner_reason_detail_class(prefix + reason) == expected
