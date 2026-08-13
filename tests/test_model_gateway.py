from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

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
    ModelFailure,
    ModelFailureKind,
    ModelFinishReason,
    ModelRequest,
    ModelRetryability,
    ModelUsage,
    RawModelResponse,
    RawToolCall,
    semantic_tool_schemas,
)
from tools.onec import Capability, CapabilityManifest, CapabilityName, MutationEffect


def _segments(goal: str = "Fix the validation") -> tuple[ContextSegment, ...]:
    return (
        ContextSegment("policy", ContextSegmentKind.SYSTEM_POLICY, "Use internal tools only."),
        ContextSegment("skill", ContextSegmentKind.SELECTED_SKILL, "Inspect before changing."),
        ContextSegment("task", ContextSegmentKind.TASK_STATE, '{"status":"planning"}'),
        ContextSegment("evidence", ContextSegmentKind.TOOL_EVIDENCE, "search found Document.Order"),
        ContextSegment("goal", ContextSegmentKind.USER_GOAL, goal),
    )


def _manifest() -> CapabilityManifest:
    return CapabilityManifest(
        (
            Capability(
                CapabilityName.SEARCH_CODE, True, MutationEffect.READ_ONLY, True, False, True
            ),
            Capability(CapabilityName.READ_TEXT, True, MutationEffect.READ_ONLY, True, False, True),
            Capability(CapabilityName.WRITE_TEXT, True, MutationEffect.WORKSPACE, True, True, True),
            Capability(
                CapabilityName.UPDATE_DATABASE,
                False,
                MutationEffect.INFOBASE,
                False,
                True,
                True,
                unavailable_reason="not configured",
            ),
        )
    )


def _request(*, output_schema: JsonSchema | None = None) -> ModelRequest:
    return ModelRequest(
        request_id="request-1",
        segments=_segments(),
        tools=semantic_tool_schemas(_manifest()),
        output_schema=output_schema,
    )


def test_semantic_tool_schemas_include_only_available_repository_capabilities() -> None:
    tools = semantic_tool_schemas(_manifest())

    assert [tool.name for tool in tools] == [
        CapabilityName.READ_TEXT,
        CapabilityName.SEARCH_CODE,
        CapabilityName.WRITE_TEXT,
    ]
    assert all(tool.name is not CapabilityName.UPDATE_DATABASE for tool in tools)
    effects = {tool.name: tool.mutation_effect for tool in tools}
    assert effects[CapabilityName.WRITE_TEXT] is MutationEffect.WORKSPACE


def test_model_request_keeps_context_segments_distinct_and_bounded() -> None:
    request = _request()

    assert [item.kind for item in request.segments] == [
        ContextSegmentKind.SYSTEM_POLICY,
        ContextSegmentKind.SELECTED_SKILL,
        ContextSegmentKind.TASK_STATE,
        ContextSegmentKind.TOOL_EVIDENCE,
        ContextSegmentKind.USER_GOAL,
    ]

    with pytest.raises(ModelContractError) as captured:
        ModelRequest(
            request_id="too-large",
            segments=_segments("x" * 11),
            budget=ContextBudget(max_total_chars=10, max_segment_chars=20),
        )
    assert captured.value.kind is ModelFailureKind.CONTEXT_LIMIT


def test_model_request_requires_one_explicit_user_goal() -> None:
    with pytest.raises(ModelContractError, match="exactly one user-goal"):
        ModelRequest(
            request_id="missing-goal",
            segments=(ContextSegment("policy", ContextSegmentKind.SYSTEM_POLICY, "policy"),),
        )


def test_tool_calls_are_validated_and_canonicalized_before_exposure() -> None:
    request = _request()
    response = RawModelResponse(
        finish_reason=ModelFinishReason.TOOL_CALLS,
        tool_calls=(
            RawToolCall(
                call_id="call-1",
                name=CapabilityName.READ_TEXT.value,
                arguments_json='{ "path" : "src/module.bsl" }',
            ),
        ),
    )
    model = ScriptedModel((ScriptedStep(response=response, expected_request=request),))

    result = asyncio.run(model.invoke(request))

    assert result.succeeded
    assert result.tool_calls[0].name is CapabilityName.READ_TEXT
    assert result.tool_calls[0].arguments_json == '{"path":"src/module.bsl"}'
    assert result.tool_calls[0].arguments() == {"path": "src/module.bsl"}


def test_unknown_native_or_undeclared_tool_fails_without_partial_output() -> None:
    output_schema = JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("decision", JsonSchema(JsonType.STRING, max_length=32)),),
    )
    request = _request(output_schema=output_schema)
    response = RawModelResponse(
        finish_reason=ModelFinishReason.TOOL_CALLS,
        structured_output_json='{"decision":"looks good"}',
        tool_calls=(RawToolCall("call-1", "mcp.call_tool", "{}"),),
    )
    model = ScriptedModel((ScriptedStep(response=response),))

    result = asyncio.run(model.invoke(request))

    assert not result.succeeded
    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT
    assert result.structured_output_json is None
    assert result.tool_calls == ()


def test_malformed_and_oversized_tool_arguments_fail_safely() -> None:
    request = _request()
    extra_field = RawModelResponse(
        finish_reason=ModelFinishReason.TOOL_CALLS,
        tool_calls=(
            RawToolCall("call-1", CapabilityName.READ_TEXT.value, '{"path":"x","native_tool":"x"}'),
        ),
    )
    oversized = RawModelResponse(
        finish_reason=ModelFinishReason.TOOL_CALLS,
        tool_calls=(
            RawToolCall(
                "call-2",
                CapabilityName.SEARCH_CODE.value,
                '{"query":"' + ("x" * 9000) + '"}',
            ),
        ),
    )

    for response in (extra_field, oversized):
        result = asyncio.run(ScriptedModel((ScriptedStep(response=response),)).invoke(request))
        assert result.failure is not None
        assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT


def test_structured_output_uses_declared_strict_schema() -> None:
    output_schema = JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("decision", JsonSchema(JsonType.STRING, max_length=16)),),
    )
    request = _request(output_schema=output_schema)
    good = RawModelResponse(
        finish_reason=ModelFinishReason.STOP,
        structured_output_json='{ "decision" : "continue" }',
    )
    bad = RawModelResponse(
        finish_reason=ModelFinishReason.STOP,
        structured_output_json='{"decision":"continue","extra":true}',
    )

    good_result = asyncio.run(ScriptedModel((ScriptedStep(response=good),)).invoke(request))
    bad_result = asyncio.run(ScriptedModel((ScriptedStep(response=bad),)).invoke(request))

    assert good_result.structured_output_json == '{"decision":"continue"}'
    assert bad_result.failure is not None
    assert bad_result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT


def test_refusal_length_and_scripted_failure_are_distinguishable() -> None:
    request = _request()
    refusal = asyncio.run(
        ScriptedModel((ScriptedStep(response=RawModelResponse(ModelFinishReason.REFUSAL)),)).invoke(
            request
        )
    )
    length = asyncio.run(
        ScriptedModel((ScriptedStep(response=RawModelResponse(ModelFinishReason.LENGTH)),)).invoke(
            request
        )
    )
    rate_limit = asyncio.run(
        ScriptedModel(
            (
                ScriptedStep(
                    failure=ModelFailure(
                        ModelFailureKind.RATE_LIMIT,
                        "quota window exhausted",
                        ModelRetryability.AFTER_DELAY,
                    )
                ),
            )
        ).invoke(request)
    )

    assert refusal.failure is not None and refusal.failure.kind is ModelFailureKind.REFUSAL
    assert length.failure is not None and length.failure.kind is ModelFailureKind.CONTEXT_LIMIT
    assert rate_limit.failure is not None and rate_limit.failure.kind is ModelFailureKind.RATE_LIMIT


@pytest.mark.asyncio
async def test_scripted_model_reproduces_multiple_turns_and_records_requests() -> None:
    first = _request()
    second = ModelRequest(
        request_id="request-2",
        segments=_segments("Second goal"),
        tools=semantic_tool_schemas(_manifest()),
    )
    model = ScriptedModel(
        (
            ScriptedStep(
                expected_request=first,
                response=RawModelResponse(
                    ModelFinishReason.TOOL_CALLS,
                    tool_calls=(
                        RawToolCall("c1", CapabilityName.READ_TEXT.value, '{"path":"a.bsl"}'),
                    ),
                ),
            ),
            ScriptedStep(
                expected_request=second,
                failure=ModelFailure.normalized(ModelFailureKind.UNAVAILABLE, "provider offline"),
            ),
        )
    )

    assert (await model.invoke(first)).succeeded
    assert (await model.invoke(second)).failure is not None
    assert model.received_requests == (first, second)
    assert model.remaining_steps == 0


@pytest.mark.asyncio
async def test_deadline_timeout_is_normalized_without_background_tasks() -> None:
    request = _request()
    model = ScriptedModel(
        (
            ScriptedStep(
                response=RawModelResponse(
                    ModelFinishReason.TOOL_CALLS,
                    tool_calls=(RawToolCall("c1", CapabilityName.READ_TEXT.value, '{"path":"a"}'),),
                ),
                delay_seconds=0.2,
            ),
        )
    )
    controls = ModelControls(timeout_seconds=0.01)

    result = await model.invoke(request, controls)

    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.TIMEOUT
    assert model.remaining_steps == 0


@pytest.mark.asyncio
async def test_task_cancellation_propagates_and_leaves_no_model_worker() -> None:
    request = _request()
    model = ScriptedModel(
        (
            ScriptedStep(
                response=RawModelResponse(
                    ModelFinishReason.TOOL_CALLS,
                    tool_calls=(RawToolCall("c1", CapabilityName.READ_TEXT.value, '{"path":"a"}'),),
                ),
                delay_seconds=30,
            ),
        )
    )
    before = set(asyncio.all_tasks())
    task = asyncio.create_task(model.invoke(request))
    await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)

    assert set(asyncio.all_tasks()) <= before


def test_deadline_already_elapsed_returns_timeout() -> None:
    request = _request()
    response = RawModelResponse(
        ModelFinishReason.TOOL_CALLS,
        tool_calls=(RawToolCall("c1", CapabilityName.READ_TEXT.value, '{"path":"a"}'),),
    )
    model = ScriptedModel((ScriptedStep(response=response),))
    controls = ModelControls(
        timeout_seconds=None,
        deadline=datetime.now(UTC) - timedelta(seconds=1),
    )

    result = asyncio.run(model.invoke(request, controls))

    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.TIMEOUT


def test_semantically_invalid_repository_tool_arguments_are_rejected() -> None:
    request = _request()
    for raw_call in (
        RawToolCall("c-path", CapabilityName.READ_TEXT.value, '{"path":"../secret.txt"}'),
        RawToolCall("c-query", CapabilityName.SEARCH_CODE.value, '{"query":"   "}'),
    ):
        result = asyncio.run(
            ScriptedModel(
                (
                    ScriptedStep(
                        response=RawModelResponse(
                            ModelFinishReason.TOOL_CALLS, tool_calls=(raw_call,)
                        )
                    ),
                )
            ).invoke(request)
        )
        assert result.failure is not None
        assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT


def test_output_schema_itself_is_bounded() -> None:
    output_schema = JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("decision", JsonSchema(JsonType.STRING, description="x" * 50)),),
    )
    with pytest.raises(ModelContractError) as captured:
        ModelRequest(
            request_id="schema-too-large",
            segments=_segments(),
            output_schema=output_schema,
            budget=ContextBudget(max_output_schema_chars=20),
        )
    assert captured.value.kind is ModelFailureKind.CONTEXT_LIMIT


def test_duplicate_json_keys_are_rejected_in_tool_arguments() -> None:
    request = _request()
    response = RawModelResponse(
        ModelFinishReason.TOOL_CALLS,
        tool_calls=(
            RawToolCall(
                "c1",
                CapabilityName.READ_TEXT.value,
                '{"path":"a.bsl","path":"b.bsl"}',
            ),
        ),
    )

    result = asyncio.run(ScriptedModel((ScriptedStep(response=response),)).invoke(request))

    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT


def test_context_budget_counts_segment_provenance() -> None:
    segments = list(_segments("Goal"))
    skill = segments[1]
    segments[1] = ContextSegment(
        skill.segment_id,
        skill.kind,
        skill.content,
        provenance="p" * 20,
    )

    with pytest.raises(ModelContractError) as captured:
        ModelRequest(
            request_id="provenance-budget",
            segments=tuple(segments),
            budget=ContextBudget(max_total_chars=45, max_segment_chars=64),
        )

    assert captured.value.kind is ModelFailureKind.CONTEXT_LIMIT


def test_model_usage_rejects_inconsistent_total_tokens() -> None:
    with pytest.raises(ValueError, match="total_tokens"):
        ModelUsage(input_tokens=10, output_tokens=5, total_tokens=14)

    assert ModelUsage(input_tokens=10, output_tokens=5, total_tokens=15).total_tokens == 15
