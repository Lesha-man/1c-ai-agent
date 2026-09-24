from __future__ import annotations

from agent._planner_schema import planner_output_schema
from tools.model import JsonSchema


def _property(schema: JsonSchema, name: str) -> JsonSchema:
    return next(item.schema for item in schema.properties if item.name == name)


def test_final_plan_schema_excludes_unresolved_discovery_steps() -> None:
    root = planner_output_schema()
    plan = _property(root, "plan")
    steps = _property(plan, "implementation_steps")
    assert steps.items is not None
    kind = _property(steps.items, "kind")

    assert kind.enum_values == ("implementation",)


def test_final_plan_schema_exposes_only_runtime_executable_verification_kinds() -> None:
    root = planner_output_schema()
    plan = _property(root, "plan")
    expected = ("designer", "database", "enterprise")

    verifications = _property(plan, "verification_steps")
    assert verifications.items is not None
    verification_kind = _property(verifications.items, "kind")

    criteria = _property(plan, "acceptance_criteria")
    assert criteria.items is not None
    criterion_kind = _property(criteria.items, "verification_kind")

    assert verification_kind.enum_values == expected
    assert criterion_kind.enum_values == expected


def test_enterprise_acceptance_schema_describes_conditional_requirement() -> None:
    root = planner_output_schema()
    plan = _property(root, "plan")
    verifications = _property(plan, "verification_steps")
    assert verifications.items is not None
    acceptance = _property(verifications.items, "acceptance")

    assert "Required when verification kind is enterprise" in acceptance.description
    assert "omit for designer/database" in acceptance.description
