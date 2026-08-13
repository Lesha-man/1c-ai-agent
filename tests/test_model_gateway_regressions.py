from __future__ import annotations

import json

import pytest

from tools.model import (
    ContextBudget,
    ContextSegment,
    ContextSegmentKind,
    JsonSchema,
    JsonType,
    ModelContractError,
    ModelFailureKind,
    ModelRequest,
    ToolSchema,
)
from tools.onec import CapabilityName, MutationEffect


def test_total_input_budget_counts_tool_and_output_schemas() -> None:
    tool = ToolSchema(
        name=CapabilityName.CHECK_CONFIGURATION,
        description="Run a bounded configuration check.",
        arguments=JsonSchema(JsonType.OBJECT, max_properties=0),
        mutation_effect=MutationEffect.READ_ONLY,
    )
    output_schema = JsonSchema(JsonType.OBJECT, max_properties=0)
    tool_chars = len(
        json.dumps(
            tool.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    output_chars = len(
        json.dumps(
            output_schema.to_json_schema(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    context_chars = 1
    total_budget = max(tool_chars + context_chars, output_chars + context_chars) + 1
    assert total_budget < context_chars + tool_chars + output_chars

    with pytest.raises(ModelContractError) as captured:
        ModelRequest(
            request_id="aggregate-budget",
            segments=(
                ContextSegment("goal", ContextSegmentKind.USER_GOAL, "g"),
            ),
            tools=(tool,),
            output_schema=output_schema,
            budget=ContextBudget(
                max_total_chars=total_budget,
                max_segment_chars=total_budget,
                max_tool_schema_chars=tool_chars + 1,
                max_output_schema_chars=output_chars + 1,
            ),
        )

    assert captured.value.kind is ModelFailureKind.CONTEXT_LIMIT
    assert "total input budget" in str(captured.value)
