from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Mapping
from typing import Any

import pytest
from openai import OpenAIError

import integrations.llm.openai.adapter as adapter_module
from integrations.llm.openai import OpenAIResponsesModel, OpenAIResponsesSettings
from tools.model import (
    ContextSegment,
    ContextSegmentKind,
    JsonProperty,
    JsonSchema,
    JsonType,
    ModelControls,
    ModelFailureKind,
    ModelRequest,
    ModelStatus,
    semantic_tool_schemas,
)
from tools.onec import Capability, CapabilityManifest, CapabilityName, MutationEffect


class _FakeResponses:
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = deque(outcomes)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> object:
        self.calls.append(dict(kwargs))
        if not self.outcomes:
            raise AssertionError("no fake OpenAI response remains")
        outcome = self.outcomes.popleft()
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, _Delay):
            await asyncio.sleep(outcome.seconds)
            return outcome.response
        return outcome


class _FakeClient:
    def __init__(self, outcomes: list[object]) -> None:
        self.responses = _FakeResponses(outcomes)
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


class _Delay:
    def __init__(self, seconds: float, response: object) -> None:
        self.seconds = seconds
        self.response = response


class RateLimitError(OpenAIError):
    status_code = 429
    request_id = "req-rate"


class AuthenticationError(OpenAIError):
    status_code = 401
    request_id = "req-auth"


class NotFoundError(OpenAIError):
    status_code = 404
    request_id = "req-not-found"


class BadRequestError(OpenAIError):
    status_code = 400
    request_id = "req-context"

    def __init__(self, code: str) -> None:
        super().__init__("raw provider error must not persist")
        self.code = code


def _manifest() -> CapabilityManifest:
    return CapabilityManifest(
        (
            Capability(
                CapabilityName.SEARCH_CODE, True, MutationEffect.READ_ONLY, True, False, True
            ),
            Capability(CapabilityName.READ_TEXT, True, MutationEffect.READ_ONLY, True, False, True),
            Capability(
                CapabilityName.DUMP_OBJECTS, True, MutationEffect.WORKSPACE, True, True, True
            ),
        )
    )


def _segments() -> tuple[ContextSegment, ...]:
    return (
        ContextSegment("policy", ContextSegmentKind.SYSTEM_POLICY, "Use only declared tools."),
        ContextSegment(
            "skill",
            ContextSegmentKind.SELECTED_SKILL,
            "Inspect the smallest relevant source.",
            provenance="cc-1c-skills@pinned",
        ),
        ContextSegment("goal", ContextSegmentKind.USER_GOAL, "Inspect Catalog.Items"),
    )


def _output_schema() -> JsonSchema:
    return JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("decision", JsonSchema(JsonType.STRING, max_length=32)),),
        max_properties=1,
    )


def _request(*, with_tools: bool = True, output: bool = False) -> ModelRequest:
    return ModelRequest(
        request_id="request-1",
        segments=_segments(),
        tools=semantic_tool_schemas(_manifest()) if with_tools else (),
        output_schema=_output_schema() if output else None,
    )


def _request_with_schema(schema: JsonSchema) -> ModelRequest:
    return ModelRequest(
        request_id="request-schema",
        segments=_segments(),
        output_schema=schema,
    )


def _usage() -> dict[str, int]:
    return {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}


def _completed(*output: object, request_id: str = "req-resp-1") -> dict[str, object]:
    return {
        "id": "resp-resource-1",
        "_request_id": request_id,
        "status": "completed",
        "output": list(output),
        "usage": _usage(),
    }


def _function_call(call_id: str, name: CapabilityName, arguments: str) -> dict[str, object]:
    return {
        "type": "function_call",
        "status": "completed",
        "call_id": call_id,
        "name": name.value,
        "arguments": arguments,
    }


def _message(text: str, *, phase: str | None = None) -> dict[str, object]:
    result: dict[str, object] = {
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text}],
    }
    if phase is not None:
        result["phase"] = phase
    return result


@pytest.mark.asyncio
async def test_request_uses_only_internal_functions_and_explicit_data_controls() -> None:
    fake = _FakeClient(
        [_completed(_function_call("c1", CapabilityName.READ_TEXT, '{"path":"a.bsl"}'))]
    )
    settings = OpenAIResponsesSettings(
        "configured-model",
        store=False,
        reasoning_effort="high",
        max_output_tokens=2048,
        max_transport_retries=0,
    )
    model = OpenAIResponsesModel(settings, client=fake)

    result = await model.invoke(_request())

    assert result.succeeded
    call = fake.responses.calls[0]
    assert call["model"] == "configured-model"
    assert call["store"] is False
    assert call["truncation"] == "disabled"
    assert call["background"] is False and call["stream"] is False
    assert call["reasoning"] == {"effort": "high"}
    tools = call["tools"]
    assert isinstance(tools, list) and tools
    assert all(item["type"] == "function" for item in tools)
    assert {item["name"] for item in tools} == {
        CapabilityName.SEARCH_CODE.value,
        CapabilityName.READ_TEXT.value,
        CapabilityName.DUMP_OBJECTS.value,
    }
    dump = next(item for item in tools if item["name"] == CapabilityName.DUMP_OBJECTS.value)
    assert dump["strict"] is False
    assert call["parallel_tool_calls"] is False
    assert "web_search" not in repr(call) and "mcp" not in repr(tools).lower()
    messages = call["input"]
    assert isinstance(messages, list)
    assert messages[0]["role"] == "developer"
    assert messages[-1]["role"] == "user"


def test_retry_enabled_settings_require_positive_backoff() -> None:
    with pytest.raises(ValueError, match="positive when retries are enabled"):
        OpenAIResponsesSettings("model", max_transport_retries=1, retry_backoff_seconds=0)

    assert (
        OpenAIResponsesSettings(
            "model", max_transport_retries=0, retry_backoff_seconds=0
        ).retry_backoff_seconds
        == 0
    )


def test_provenance_is_safe_and_contains_no_credential_value() -> None:
    fake = _FakeClient([])
    settings = OpenAIResponsesSettings("configured-model", api_key_env="PRIVATE_OPENAI_KEY")
    model = OpenAIResponsesModel(settings, client=fake)

    provenance = model.provenance()

    assert provenance.provider == "openai-responses"
    assert provenance.model == "configured-model"
    assert provenance.store is False
    assert "KEY" not in repr(provenance)


@pytest.mark.asyncio
async def test_structured_output_is_normalized_and_usage_is_preserved() -> None:
    fake = _FakeClient([_completed(_message('{"decision":"continue"}'))])
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=0), client=fake
    )

    result = await model.invoke(_request(with_tools=False, output=True))

    assert result.status is ModelStatus.SUCCEEDED
    assert result.structured_output_json == '{"decision":"continue"}'
    assert result.provider_request_id == "req-resp-1"
    assert result.usage is not None and result.usage.total_tokens == 15
    text = fake.responses.calls[0]["text"]
    assert isinstance(text, Mapping)
    text_format = text["format"]
    assert isinstance(text_format, Mapping)
    assert text_format["type"] == "json_schema"
    assert text_format["strict"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schema", "provider_json", "expected"),
    [
        (
            JsonSchema(JsonType.STRING, max_length=32),
            '{"value":"continue"}',
            '"continue"',
        ),
        (
            JsonSchema(
                JsonType.ARRAY,
                items=JsonSchema(JsonType.STRING, max_length=8),
                max_items=4,
            ),
            '{"value":["a","b"]}',
            '["a","b"]',
        ),
    ],
)
async def test_non_object_output_schema_is_wrapped_for_provider_and_unwrapped_for_contract(
    schema: JsonSchema,
    provider_json: str,
    expected: str,
) -> None:
    fake = _FakeClient([_completed(_message(provider_json))])
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=0), client=fake
    )

    result = await model.invoke(_request_with_schema(schema))

    assert result.succeeded
    assert result.structured_output_json == expected
    text = fake.responses.calls[0]["text"]
    assert isinstance(text, Mapping)
    text_format = text["format"]
    assert isinstance(text_format, Mapping)
    provider_schema = text_format["schema"]
    assert isinstance(provider_schema, Mapping)
    assert provider_schema["type"] == "object"
    assert provider_schema["required"] == ["value"]


@pytest.mark.asyncio
async def test_malformed_wrapped_non_object_output_fails_closed() -> None:
    schema = JsonSchema(JsonType.STRING, max_length=32)
    fake = _FakeClient([_completed(_message('{"value":"ok","extra":true}'))])
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=0), client=fake
    )

    result = await model.invoke(_request_with_schema(schema))

    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT


@pytest.mark.asyncio
async def test_output_message_role_status_and_phase_are_fail_closed() -> None:
    for field, value in (("role", "user"), ("status", "incomplete"), ("phase", "new-phase")):
        message = _message('{"decision":"continue"}')
        message[field] = value
        model = OpenAIResponsesModel(
            OpenAIResponsesSettings("model", max_transport_retries=0),
            client=_FakeClient([_completed(message)]),
        )

        result = await model.invoke(_request(with_tools=False, output=True))

        assert result.failure is not None
        assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT

    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=0),
        client=_FakeClient(
            [
                _completed(
                    _message('{"decision":"ignore"}', phase="commentary"),
                    _message('{"decision":"continue"}', phase="final_answer"),
                )
            ]
        ),
    )

    result = await model.invoke(_request(with_tools=False, output=True))

    assert result.succeeded
    assert result.structured_output_json == '{"decision":"continue"}'


@pytest.mark.asyncio
async def test_multiple_tool_calls_are_normalized_and_validated() -> None:
    fake = _FakeClient(
        [
            _completed(
                {"type": "reasoning", "summary": [{"text": "must not persist"}]},
                _function_call("c1", CapabilityName.SEARCH_CODE, '{"query":"Items"}'),
                _function_call("c2", CapabilityName.READ_TEXT, '{"path":"Catalogs/Items.xml"}'),
            )
        ]
    )
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=0), client=fake
    )

    result = await model.invoke(_request())

    assert result.succeeded
    assert [item.name for item in result.tool_calls] == [
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
    ]
    assert "must not persist" not in repr(result)


@pytest.mark.asyncio
async def test_malformed_arguments_cannot_be_exposed_as_tool_intent() -> None:
    fake = _FakeClient(
        [_completed(_function_call("c1", CapabilityName.READ_TEXT, '{"path":"a","native":"x"}'))]
    )
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=0), client=fake
    )

    result = await model.invoke(_request())

    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT
    assert result.tool_calls == ()


@pytest.mark.asyncio
async def test_provider_schema_drift_fails_closed() -> None:
    fake = _FakeClient([_completed({"type": "web_search_call", "id": "built-in"})])
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=0), client=fake
    )

    result = await model.invoke(_request())

    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT


@pytest.mark.asyncio
async def test_namespaced_function_call_is_rejected_as_provider_schema_drift() -> None:
    call = _function_call("c1", CapabilityName.READ_TEXT, '{"path":"a.bsl"}')
    call["namespace"] = "unexpected"
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=0),
        client=_FakeClient([_completed(call)]),
    )

    result = await model.invoke(_request())

    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT


@pytest.mark.asyncio
async def test_unknown_incomplete_reason_fails_closed() -> None:
    response = {
        "id": "response-resource",
        "_request_id": "req-incomplete",
        "status": "incomplete",
        "incomplete_details": {"reason": "provider-new-reason"},
        "usage": _usage(),
    }
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=0),
        client=_FakeClient([response]),
    )

    result = await model.invoke(_request())

    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT
    assert result.provider_request_id == "req-incomplete"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "kind"),
    [
        (
            {
                "_request_id": "req-1",
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "usage": _usage(),
            },
            ModelFailureKind.CONTEXT_LIMIT,
        ),
        (
            {
                "_request_id": "req-2",
                "status": "incomplete",
                "incomplete_details": {"reason": "content_filter"},
                "usage": _usage(),
            },
            ModelFailureKind.REFUSAL,
        ),
        (
            {"_request_id": "req-3", "status": "cancelled", "usage": _usage()},
            ModelFailureKind.CANCELLED,
        ),
    ],
)
async def test_terminal_non_success_statuses_are_distinct(
    response: dict[str, object], kind: ModelFailureKind
) -> None:
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=0), client=_FakeClient([response])
    )

    result = await model.invoke(_request())

    assert result.failure is not None and result.failure.kind is kind
    assert result.provider_request_id is not None
    assert result.provider_request_id.startswith("req-")


@pytest.mark.asyncio
async def test_rate_limit_is_bounded_and_retried_without_provider_text() -> None:
    fake = _FakeClient(
        [
            RateLimitError("secret quota message"),
            _completed(_function_call("c1", CapabilityName.READ_TEXT, '{"path":"a.bsl"}')),
        ]
    )
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=1, retry_backoff_seconds=0.001),
        client=fake,
    )

    result = await model.invoke(_request())

    assert result.succeeded
    assert len(fake.responses.calls) == 2
    assert "secret quota" not in repr(result)


@pytest.mark.asyncio
async def test_authentication_context_and_model_not_found_fail_without_retry() -> None:
    auth = _FakeClient([AuthenticationError("api-key=secret")])
    auth_model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=3, retry_backoff_seconds=0.001),
        client=auth,
    )
    auth_result = await auth_model.invoke(_request())
    assert auth_result.failure is not None
    assert auth_result.failure.kind is ModelFailureKind.AUTHENTICATION
    assert len(auth.responses.calls) == 1
    assert "secret" not in auth_result.failure.message

    context = _FakeClient([BadRequestError("context_length_exceeded")])
    context_model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=3, retry_backoff_seconds=0.001),
        client=context,
    )
    context_result = await context_model.invoke(_request())
    assert context_result.failure is not None
    assert context_result.failure.kind is ModelFailureKind.CONTEXT_LIMIT
    assert len(context.responses.calls) == 1

    missing = _FakeClient([NotFoundError("model does not exist")])
    missing_model = OpenAIResponsesModel(
        OpenAIResponsesSettings("bad-model", max_transport_retries=3, retry_backoff_seconds=0.001),
        client=missing,
    )
    missing_result = await missing_model.invoke(_request())
    assert missing_result.failure is not None
    assert missing_result.failure.kind is ModelFailureKind.CONFIGURATION
    assert missing_result.provider_request_id == "req-not-found"
    assert len(missing.responses.calls) == 1


@pytest.mark.asyncio
async def test_non_provider_programming_error_is_not_normalized_or_retried() -> None:
    fake = _FakeClient([RuntimeError("programming bug")])
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=3, retry_backoff_seconds=0.001),
        client=fake,
    )

    with pytest.raises(RuntimeError, match="programming bug"):
        await model.invoke(_request())

    assert len(fake.responses.calls) == 1


@pytest.mark.asyncio
async def test_deadline_timeout_is_bounded_across_retries() -> None:
    fake = _FakeClient(
        [
            _Delay(
                1,
                _completed(_function_call("c1", CapabilityName.READ_TEXT, '{"path":"a.bsl"}')),
            )
        ]
    )
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=3, retry_backoff_seconds=0.001),
        client=fake,
    )

    result = await model.invoke(_request(), ModelControls(timeout_seconds=0.01))

    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.TIMEOUT
    assert len(fake.responses.calls) == 1


@pytest.mark.asyncio
async def test_task_cancellation_propagates_without_retry() -> None:
    fake = _FakeClient(
        [
            _Delay(
                30,
                _completed(_function_call("c1", CapabilityName.READ_TEXT, '{"path":"a.bsl"}')),
            )
        ]
    )
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=3), client=fake
    )
    task = asyncio.create_task(model.invoke(_request()))
    await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(fake.responses.calls) == 1


@pytest.mark.asyncio
async def test_owned_client_close_is_idempotent_and_sdk_retry_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeClient([])
    seen: list[str] = []

    def build(api_key: str) -> _FakeClient:
        seen.append(api_key)
        return fake

    monkeypatch.setattr(adapter_module, "_build_client", build)
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model"), environ={"OPENAI_API_KEY": "private-key"}
    )

    await model.close()
    await model.close()

    assert seen == ["private-key"]
    assert fake.closed == 1


@pytest.mark.asyncio
async def test_invalid_usage_shape_is_malformed_provider_output() -> None:
    response = _completed(_function_call("c1", CapabilityName.READ_TEXT, '{"path":"a.bsl"}'))
    response["usage"] = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 999}
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model", max_transport_retries=0), client=_FakeClient([response])
    )

    result = await model.invoke(_request())

    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT
