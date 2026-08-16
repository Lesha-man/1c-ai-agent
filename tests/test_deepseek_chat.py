from __future__ import annotations

import asyncio
import importlib
from collections import deque
from types import SimpleNamespace
from typing import Any

import pytest
from openai import OpenAIError

import integrations.llm.deepseek.adapter as adapter_module
from integrations.llm.deepseek import DeepSeekChatModel, DeepSeekChatSettings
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


class _FakeCompletions:
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = deque(outcomes)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> object:
        self.calls.append(dict(kwargs))
        if not self.outcomes:
            raise AssertionError("no fake DeepSeek response remains")
        outcome = self.outcomes.popleft()
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, _Delay):
            await asyncio.sleep(outcome.seconds)
            return outcome.response
        return outcome


class _FakeClient:
    def __init__(self, outcomes: list[object]) -> None:
        self.chat = SimpleNamespace(completions=_FakeCompletions(outcomes))
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


class _Delay:
    def __init__(self, seconds: float, response: object) -> None:
        self.seconds = seconds
        self.response = response


class _ProviderError(OpenAIError):
    def __init__(self, status_code: int, *, code: str | None = None) -> None:
        super().__init__("raw DeepSeek provider detail must not persist")
        self.status_code = status_code
        self.code = code
        self.request_id = "deepseek-error-request"


def _manifest() -> CapabilityManifest:
    return CapabilityManifest(
        (
            Capability(CapabilityName.READ_TEXT, True, MutationEffect.READ_ONLY, True, False, True),
            Capability(
                CapabilityName.SEARCH_CODE,
                True,
                MutationEffect.READ_ONLY,
                True,
                False,
                True,
            ),
        )
    )


def _segments() -> tuple[ContextSegment, ...]:
    return (
        ContextSegment("policy", ContextSegmentKind.SYSTEM_POLICY, "Use declared tools only."),
        ContextSegment("goal", ContextSegmentKind.USER_GOAL, "Inspect the relevant source."),
    )


def _schema() -> JsonSchema:
    return JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("decision", JsonSchema(JsonType.STRING, max_length=16)),),
        max_properties=1,
    )


def _request(*, tools: bool = False, output: bool = True) -> ModelRequest:
    return ModelRequest(
        request_id="deepseek-request",
        segments=_segments(),
        tools=semantic_tool_schemas(_manifest()) if tools else (),
        output_schema=_schema() if output else None,
    )


def _completion(
    *,
    finish_reason: str = "stop",
    content: str | None = '{"decision":"continue"}',
    tool_calls: list[dict[str, object]] | None = None,
    reasoning_content: object | None = None,
    usage: object | None = None,
) -> dict[str, object]:
    message: dict[str, object] = {
        "role": "assistant",
        "content": content,
    }
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    if reasoning_content is not None:
        message["reasoning_content"] = reasoning_content
    return {
        "id": "deepseek-request-id",
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason,
                "message": message,
            }
        ],
        "usage": usage
        or {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
        },
    }


def _tool_call(call_id: str, name: CapabilityName, arguments: str) -> dict[str, object]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name.value, "arguments": arguments},
    }


@pytest.mark.asyncio
async def test_structured_request_uses_json_mode_and_explicit_thinking_policy() -> None:
    fake = _FakeClient([_completion()])
    model = DeepSeekChatModel(
        DeepSeekChatSettings(
            "deepseek-v4-pro",
            reasoning_effort="medium",
            max_transport_retries=0,
        ),
        client=fake,
    )

    result = await model.invoke(_request())

    assert result.status is ModelStatus.SUCCEEDED
    assert result.structured_output_json == '{"decision":"continue"}'
    assert result.usage is not None and result.usage.total_tokens == 15
    call = fake.chat.completions.calls[0]
    assert call["model"] == "deepseek-v4-pro"
    assert call["stream"] is False
    assert call["response_format"] == {"type": "json_object"}
    assert call["extra_body"] == {"thinking": {"type": "enabled"}}
    assert call["reasoning_effort"] == "high"
    messages = call["messages"]
    assert isinstance(messages, list)
    assert "JSON Schema" in messages[0]["content"]
    assert messages[1]["role"] == "system"


@pytest.mark.asyncio
async def test_default_reasoning_policy_disables_thinking_explicitly() -> None:
    fake = _FakeClient([_completion()])
    model = DeepSeekChatModel(
        DeepSeekChatSettings("deepseek-v4-flash", max_transport_retries=0),
        client=fake,
    )

    await model.invoke(_request())

    call = fake.chat.completions.calls[0]
    assert call["extra_body"] == {"thinking": {"type": "disabled"}}
    assert "reasoning_effort" not in call
    provenance = model.provenance()
    assert provenance.thinking == "disabled"
    assert provenance.transport == "direct"
    assert "KEY" not in repr(provenance)


@pytest.mark.asyncio
async def test_tool_calls_are_semantic_and_reasoning_content_is_not_exposed() -> None:
    fake = _FakeClient(
        [
            _completion(
                finish_reason="tool_calls",
                content="I will inspect it.",
                reasoning_content="private chain of thought",
                tool_calls=[
                    _tool_call("call-1", CapabilityName.READ_TEXT, '{"path":"module.bsl"}')
                ],
            )
        ]
    )
    model = DeepSeekChatModel(
        DeepSeekChatSettings("deepseek-v4-pro", reasoning_effort="high", max_transport_retries=0),
        client=fake,
    )

    result = await model.invoke(_request(tools=True, output=False))

    assert result.succeeded
    assert [item.name for item in result.tool_calls] == [CapabilityName.READ_TEXT]
    assert result.tool_calls[0].arguments() == {"path": "module.bsl"}
    assert "private chain of thought" not in repr(result)
    call = fake.chat.completions.calls[0]
    tools = call["tools"]
    assert isinstance(tools, list)
    assert all(item["type"] == "function" for item in tools)
    assert all("function" in item for item in tools)
    assert "OPENAI_PROXY_URL" not in repr(call)


@pytest.mark.asyncio
async def test_malformed_tool_arguments_and_pseudo_tool_text_fail_closed() -> None:
    malformed = _FakeClient(
        [
            _completion(
                finish_reason="tool_calls",
                content=None,
                tool_calls=[
                    _tool_call(
                        "call-1",
                        CapabilityName.READ_TEXT,
                        '{"path":"module.bsl","native":"forbidden"}',
                    )
                ],
            )
        ]
    )
    model = DeepSeekChatModel(
        DeepSeekChatSettings("deepseek-v4-pro", max_transport_retries=0),
        client=malformed,
    )

    result = await model.invoke(_request(tools=True, output=False))
    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT
    assert result.tool_calls == ()

    pseudo = _FakeClient([_completion(content='{"tool":"read_text"}')])
    model = DeepSeekChatModel(
        DeepSeekChatSettings("deepseek-v4-pro", max_transport_retries=0),
        client=pseudo,
    )
    result = await model.invoke(_request(tools=True, output=False))
    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT


@pytest.mark.asyncio
async def test_application_schema_validation_rejects_provider_valid_wrong_json() -> None:
    fake = _FakeClient([_completion(content='{"decision":7}')])
    model = DeepSeekChatModel(
        DeepSeekChatSettings("deepseek-v4-pro", max_transport_retries=0),
        client=fake,
    )

    result = await model.invoke(_request())

    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("finish_reason", "kind"),
    [
        ("length", ModelFailureKind.CONTEXT_LIMIT),
        ("content_filter", ModelFailureKind.REFUSAL),
        ("insufficient_system_resource", ModelFailureKind.UNAVAILABLE),
    ],
)
async def test_non_success_finish_reasons_are_normalized(
    finish_reason: str,
    kind: ModelFailureKind,
) -> None:
    fake = _FakeClient([_completion(finish_reason=finish_reason, content=None)])
    model = DeepSeekChatModel(
        DeepSeekChatSettings("deepseek-v4-pro", max_transport_retries=0),
        client=fake,
    )

    result = await model.invoke(_request())

    assert result.failure is not None
    assert result.failure.kind is kind


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "kind"),
    [
        (401, ModelFailureKind.AUTHENTICATION),
        (402, ModelFailureKind.CONFIGURATION),
        (429, ModelFailureKind.RATE_LIMIT),
        (500, ModelFailureKind.UNAVAILABLE),
        (503, ModelFailureKind.UNAVAILABLE),
    ],
)
async def test_provider_errors_are_bounded_and_mapped(
    status_code: int,
    kind: ModelFailureKind,
) -> None:
    fake = _FakeClient([_ProviderError(status_code)])
    model = DeepSeekChatModel(
        DeepSeekChatSettings("deepseek-v4-pro", max_transport_retries=0),
        client=fake,
    )

    result = await model.invoke(_request())

    assert result.failure is not None
    assert result.failure.kind is kind
    assert "raw DeepSeek provider detail" not in result.failure.message


@pytest.mark.asyncio
async def test_timeout_is_normalized_without_late_success() -> None:
    fake = _FakeClient([_Delay(0.1, _completion())])
    model = DeepSeekChatModel(
        DeepSeekChatSettings("deepseek-v4-pro", max_transport_retries=0),
        client=fake,
    )

    result = await model.invoke(_request(), ModelControls(timeout_seconds=0.01))

    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.TIMEOUT


def test_reasoning_settings_reject_unsupported_effort() -> None:
    with pytest.raises(ValueError, match="DeepSeek reasoning effort"):
        DeepSeekChatSettings("deepseek-v4-pro", reasoning_effort="minimal")


@pytest.mark.asyncio
async def test_direct_client_builder_disables_ambient_proxy_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_http: list[dict[str, Any]] = []
    seen_client: list[dict[str, Any]] = []

    class FakeHttpClient:
        pass

    class FakeClient(_FakeClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__([])
            seen_client.append(dict(kwargs))

    def http_client_type(**kwargs: Any) -> FakeHttpClient:
        seen_http.append(dict(kwargs))
        return FakeHttpClient()

    fake_module = SimpleNamespace(
        __version__=adapter_module.DEEPSEEK_CLIENT_SDK_VERSION,
        AsyncOpenAI=FakeClient,
        DefaultAsyncHttpxClient=http_client_type,
    )
    monkeypatch.setattr(importlib, "import_module", lambda name: fake_module)

    client = adapter_module._build_client("private-deepseek-key")
    await client.close()

    assert seen_http == [{"trust_env": False}]
    assert len(seen_client) == 1
    assert seen_client[0]["base_url"] == adapter_module.DEEPSEEK_BASE_URL
    assert seen_client[0]["max_retries"] == 0
    assert seen_client[0]["api_key"] == "private-deepseek-key"
