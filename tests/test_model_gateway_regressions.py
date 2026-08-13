from __future__ import annotations

import json
from collections.abc import Callable
from typing import cast

import pytest

from integrations.llm import ScriptedStep
from tools.model import (
    ContextBudget,
    ContextSegment,
    ContextSegmentKind,
    JsonSchema,
    JsonType,
    ModelContractError,
    ModelControls,
    ModelFailureKind,
    ModelFinishReason,
    ModelRequest,
    ModelStatus,
    ModelTurnResult,
    ModelUsage,
    RawModelResponse,
    ToolCallIntent,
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
            segments=(ContextSegment("goal", ContextSegmentKind.USER_GOAL, "g"),),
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


@pytest.mark.parametrize(
    "factory",
    [
        lambda: ContextBudget(max_total_chars=cast(int, True)),
        lambda: ModelControls(timeout_seconds=cast(float, True)),
        lambda: ModelUsage(input_tokens=cast(int, True)),
        lambda: JsonSchema(JsonType.STRING, max_length=cast(int, True)),
        lambda: ScriptedStep(
            response=RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json="{}",
            ),
            delay_seconds=cast(float, True),
        ),
    ],
)
def test_boolean_values_cannot_masquerade_as_numeric_contract_fields(
    factory: Callable[[], object],
) -> None:
    with pytest.raises(TypeError):
        factory()


@pytest.mark.parametrize(
    "factory",
    [
        lambda: JsonSchema(cast(JsonType, "object")),
        lambda: ContextSegment(
            "goal",
            cast(ContextSegmentKind, "user-goal"),
            "Goal",
        ),
        lambda: ToolSchema(
            name=cast(CapabilityName, "read_text"),
            description="Read",
            arguments=JsonSchema(JsonType.OBJECT, max_properties=0),
            mutation_effect=MutationEffect.READ_ONLY,
        ),
        lambda: RawModelResponse(cast(ModelFinishReason, "stop")),
    ],
)
def test_runtime_enum_fields_reject_raw_strings(factory: Callable[[], object]) -> None:
    with pytest.raises(TypeError):
        factory()


def test_direct_tool_call_intent_requires_strict_object_json() -> None:
    with pytest.raises(ValueError, match="strict JSON"):
        ToolCallIntent("call-1", CapabilityName.READ_TEXT, "{")
    with pytest.raises(TypeError, match="must be an object"):
        ToolCallIntent("call-1", CapabilityName.READ_TEXT, "[]")

    intent = ToolCallIntent(
        "call-1",
        CapabilityName.READ_TEXT,
        '{ "path" : "module.bsl" }',
    )
    assert intent.arguments_json == '{"path":"module.bsl"}'


def test_successful_model_result_requires_consistent_finish_reason() -> None:
    with pytest.raises(ValueError, match="requires a finish_reason"):
        ModelTurnResult(
            status=ModelStatus.SUCCEEDED,
            duration_seconds=0.0,
            structured_output_json="{}",
        )
    with pytest.raises(ValueError, match="failure finish_reason"):
        ModelTurnResult(
            status=ModelStatus.SUCCEEDED,
            duration_seconds=0.0,
            finish_reason=ModelFinishReason.REFUSAL,
            structured_output_json="{}",
        )
    with pytest.raises(ValueError, match="requires at least one tool call"):
        ModelTurnResult(
            status=ModelStatus.SUCCEEDED,
            duration_seconds=0.0,
            finish_reason=ModelFinishReason.TOOL_CALLS,
            structured_output_json="{}",
        )


def test_direct_structured_result_rejects_non_strict_json() -> None:
    with pytest.raises(ValueError, match="strict JSON"):
        ModelTurnResult(
            status=ModelStatus.SUCCEEDED,
            duration_seconds=0.0,
            finish_reason=ModelFinishReason.STOP,
            structured_output_json='{"ok":true,"ok":false}',
        )
