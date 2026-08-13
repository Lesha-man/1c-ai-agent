from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable
from typing import cast

import pytest

import integrations.llm.scripted as scripted_module
from integrations.llm import ScriptedModel, ScriptedStep
from tools.model import (
    ContextBudget,
    ContextSegment,
    ContextSegmentKind,
    JsonProperty,
    JsonSchema,
    JsonType,
    ModelContractError,
    ModelControls,
    ModelFailureKind,
    ModelFinishReason,
    ModelRequest,
    ModelTurnResult,
    ModelUsage,
    RawModelResponse,
    RawToolCall,
    ToolCallIntent,
    ToolSchema,
    normalize_response,
    semantic_tool_schemas,
)
from tools.onec import Capability, CapabilityManifest, CapabilityName, MutationEffect


def _check_tool() -> ToolSchema:
    manifest = CapabilityManifest(
        (
            Capability(
                CapabilityName.CHECK_CONFIGURATION,
                True,
                MutationEffect.READ_ONLY,
                False,
                False,
                True,
            ),
        )
    )
    return semantic_tool_schemas(manifest)[0]


def test_total_input_budget_counts_tool_and_output_schemas() -> None:
    tool = _check_tool()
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
        lambda: RawModelResponse(cast(ModelFinishReason, "stop")),
    ],
)
def test_runtime_enum_fields_reject_raw_strings(factory: Callable[[], object]) -> None:
    with pytest.raises(TypeError):
        factory()


def test_tool_schema_is_opaque_and_canonical_factory_owned() -> None:
    with pytest.raises(TypeError, match="semantic_tool_schemas"):
        ToolSchema(
            name=CapabilityName.CHECK_CONFIGURATION,
            description="weaker adapter schema",
            arguments=JsonSchema(JsonType.OBJECT, max_properties=0),
            mutation_effect=MutationEffect.READ_ONLY,
        )

    tool = _check_tool()
    assert tool.name is CapabilityName.CHECK_CONFIGURATION
    assert tool.arguments.to_json_schema() == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
        "maxProperties": 0,
    }


def test_tool_call_intent_and_success_result_are_normalizer_owned() -> None:
    with pytest.raises(TypeError, match="normalize_response"):
        ToolCallIntent(
            "call-1",
            CapabilityName.CHECK_CONFIGURATION,
            '{"native_escape":true}',
        )
    with pytest.raises(TypeError, match="normalize_response"):
        ModelTurnResult(duration_seconds=0.0)


def test_integer_schema_keeps_bounds_exact_above_float_precision() -> None:
    exact_maximum = 9_007_199_254_740_992
    schema = JsonSchema(JsonType.INTEGER, maximum=exact_maximum)

    schema.validate(exact_maximum)
    with pytest.raises(ValueError, match="maximum"):
        schema.validate(exact_maximum + 1)


def test_fractional_json_numbers_keep_decimal_precision_and_sign() -> None:
    number = JsonSchema(JsonType.NUMBER, maximum=9_007_199_254_740_992)
    schema = JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("number", number),),
        max_properties=1,
    )
    request = ModelRequest(
        request_id="decimal-precision",
        segments=(ContextSegment("goal", ContextSegmentKind.USER_GOAL, "Validate number"),),
        output_schema=schema,
    )
    out_of_range = normalize_response(
        request,
        RawModelResponse(
            ModelFinishReason.STOP,
            structured_output_json='{"number":9007199254740992.5}',
        ),
        duration_seconds=0.0,
    )
    assert out_of_range.failure is not None
    assert out_of_range.failure.kind is ModelFailureKind.MALFORMED_OUTPUT

    negative = JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("number", JsonSchema(JsonType.NUMBER, minimum=0)),),
        max_properties=1,
    )
    negative_request = ModelRequest(
        request_id="decimal-underflow",
        segments=(ContextSegment("goal", ContextSegmentKind.USER_GOAL, "Validate sign"),),
        output_schema=negative,
    )
    underflow = normalize_response(
        negative_request,
        RawModelResponse(ModelFinishReason.STOP, structured_output_json='{"number":-1e-10000}'),
        duration_seconds=0.0,
    )
    assert underflow.failure is not None
    assert underflow.failure.kind is ModelFailureKind.MALFORMED_OUTPUT


def test_schema_depth_is_rejected_before_recursive_serialization() -> None:
    schema = JsonSchema(JsonType.STRING, max_length=1)
    for _ in range(12):
        schema = JsonSchema(JsonType.ARRAY, items=schema, max_items=1)
    schema.to_json_schema()

    with pytest.raises(ValueError, match="maximum nesting depth"):
        JsonSchema(JsonType.ARRAY, items=schema, max_items=1)


def test_branching_schema_expansion_is_bounded_before_materialization() -> None:
    schema = JsonSchema(JsonType.STRING, max_length=1)
    for depth in range(6):
        schema = JsonSchema(
            JsonType.OBJECT,
            properties=tuple(
                JsonProperty(f"p{depth}_{index}", schema) for index in range(8)
            ),
            max_properties=8,
        )

    with pytest.raises(ModelContractError) as captured:
        ModelRequest(
            request_id="branching-schema",
            segments=(ContextSegment("goal", ContextSegmentKind.USER_GOAL, "Bound schema"),),
            output_schema=schema,
            budget=ContextBudget(max_output_schema_chars=32_768),
        )

    assert captured.value.kind is ModelFailureKind.CONTEXT_LIMIT
    assert "expansion" in str(captured.value)


def test_model_request_requires_a_possible_output_channel() -> None:
    with pytest.raises(ModelContractError) as captured:
        ModelRequest(
            request_id="no-output-channel",
            segments=(ContextSegment("goal", ContextSegmentKind.USER_GOAL, "Do work"),),
        )

    assert captured.value.kind is ModelFailureKind.CONFIGURATION
    assert "at least one tool or a structured output schema" in str(captured.value)


@pytest.mark.asyncio
async def test_scripted_deadline_waits_for_owned_normalization_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = ModelRequest(
        request_id="slow-normalization",
        segments=(ContextSegment("goal", ContextSegmentKind.USER_GOAL, "Goal"),),
        output_schema=JsonSchema(JsonType.OBJECT, max_properties=0),
    )
    response = RawModelResponse(
        ModelFinishReason.STOP,
        structured_output_json="{}",
    )
    original = normalize_response
    finished = threading.Event()

    def slow_normalize(
        request_arg: ModelRequest,
        response_arg: RawModelResponse,
        *,
        duration_seconds: float,
    ) -> ModelTurnResult:
        try:
            time.sleep(0.05)
            return original(
                request_arg,
                response_arg,
                duration_seconds=duration_seconds,
            )
        finally:
            finished.set()

    monkeypatch.setattr(scripted_module, "normalize_response", slow_normalize)
    model = ScriptedModel((ScriptedStep(response=response),))

    started = time.monotonic()
    result = await model.invoke(request, ModelControls(timeout_seconds=0.01))

    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.TIMEOUT
    assert finished.is_set()
    assert time.monotonic() - started >= 0.04


@pytest.mark.asyncio
async def test_scripted_cancellation_waits_for_owned_normalization_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = ModelRequest(
        request_id="cancel-normalization",
        segments=(ContextSegment("goal", ContextSegmentKind.USER_GOAL, "Goal"),),
        output_schema=JsonSchema(JsonType.OBJECT, max_properties=0),
    )
    response = RawModelResponse(ModelFinishReason.STOP, structured_output_json="{}")
    original = normalize_response
    started = threading.Event()
    finished = threading.Event()

    def slow_normalize(
        request_arg: ModelRequest,
        response_arg: RawModelResponse,
        *,
        duration_seconds: float,
    ) -> ModelTurnResult:
        started.set()
        try:
            time.sleep(0.05)
            return original(
                request_arg,
                response_arg,
                duration_seconds=duration_seconds,
            )
        finally:
            finished.set()

    monkeypatch.setattr(scripted_module, "normalize_response", slow_normalize)
    task = asyncio.create_task(ScriptedModel((ScriptedStep(response=response),)).invoke(request))
    while not started.is_set():
        await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert finished.is_set()


def test_raw_model_json_inputs_have_a_hard_bound() -> None:
    oversized = "x" * 262_145
    with pytest.raises(ValueError, match="contract bound"):
        RawToolCall("call-1", CapabilityName.READ_TEXT.value, oversized)
    with pytest.raises(ValueError, match="contract bound"):
        RawModelResponse(
            ModelFinishReason.STOP,
            structured_output_json=oversized,
        )
