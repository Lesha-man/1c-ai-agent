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
