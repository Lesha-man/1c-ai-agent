from __future__ import annotations

import asyncio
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
    ModelFailureKind,
    ModelRequest,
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
        return outcome


class _FakeClient:
    def __init__(self, outcomes: list[object]) -> None:
        self.chat = SimpleNamespace(completions=_FakeCompletions(outcomes))

    async def close(self) -> None:
        return None


class _ProviderError(OpenAIError):
    def __init__(self, status_code: int) -> None:
        super().__init__("private provider detail")
        self.status_code = status_code
        self.code = None
        self.request_id = "deepseek-regression-request"


def _manifest() -> CapabilityManifest:
    return CapabilityManifest(
        (
            Capability(CapabilityName.READ_TEXT, True, MutationEffect.READ_ONLY, True, False, True),
        )
    )


def _schema() -> JsonSchema:
    return JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("decision", JsonSchema(JsonType.STRING, max_length=16)),),
        max_properties=1,
    )


def _base_segments() -> tuple[ContextSegment, ...]:
    return (
        ContextSegment("policy", ContextSegmentKind.SYSTEM_POLICY, "Use declared tools only."),
        ContextSegment("goal", ContextSegmentKind.USER_GOAL, "Inspect the relevant source."),
    )


def _request(
    request_id: str,
    *,
    segments: tuple[ContextSegment, ...] | None = None,
) -> ModelRequest:
    return ModelRequest(
        request_id=request_id,
        segments=_base_segments() if segments is None else segments,
        tools=semantic_tool_schemas(_manifest()),
        output_schema=_schema(),
    )


def _completion(
    *,
    finish_reason: str = "stop",
    content: str | None = '{"decision":"continue"}',
    reasoning_content: str | None = None,
    tool_calls: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    message: dict[str, object] = {"role": "assistant", "content": content}
    if reasoning_content is not None:
        message["reasoning_content"] = reasoning_content
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "id": "deepseek-regression-response",
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason,
                "message": message,
            }
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
    }


def _tool_call() -> dict[str, object]:
    return {
        "id": "call-1",
        "type": "function",
        "function": {
            "name": CapabilityName.READ_TEXT.value,
            "arguments": '{"path":"module.bsl"}',
        },
    }


@pytest.mark.asyncio
async def test_thinking_tool_continuation_is_transient_provider_state() -> None:
    hidden = "private chain of thought"
    fake = _FakeClient(
        [
            _completion(
                finish_reason="tool_calls",
                content="I will inspect it.",
                reasoning_content=hidden,
                tool_calls=[_tool_call()],
            ),
            _completion(),
            _completion(),
        ]
    )
    model = DeepSeekChatModel(
        DeepSeekChatSettings(
            "deepseek-v4-pro",
            reasoning_effort="high",
            max_transport_retries=0,
        ),
        client=fake,
    )

    first = await model.invoke(_request("deepseek-turn-1"))
    assert first.succeeded
    assert [call.call_id for call in first.tool_calls] == ["call-1"]
    assert hidden not in repr(first)

    followup = ContextSegment(
        "tool-result",
        ContextSegmentKind.TOOL_EVIDENCE,
        '{"status":"success","snapshot":{"path":"module.bsl"}}',
        "read_text:module.bsl",
    )
    second = await model.invoke(
        _request("deepseek-turn-2", segments=(*_base_segments(), followup))
    )
    assert second.succeeded
    assert hidden not in repr(second)

    messages = fake.chat.completions.calls[1]["messages"]
    assert isinstance(messages, list)
    assistant = next(item for item in messages if item.get("role") == "assistant")
    assert assistant["reasoning_content"] == hidden
    assert assistant["tool_calls"] == [
        {
            "id": "call-1",
            "type": "function",
            "function": {
                "name": CapabilityName.READ_TEXT.value,
                "arguments": '{"path":"module.bsl"}',
            },
        }
    ]
    tool_message = next(item for item in messages if item.get("role") == "tool")
    assert tool_message == {
        "role": "tool",
        "tool_call_id": "call-1",
        "content": '{"status":"success","snapshot":{"path":"module.bsl"}}',
    }

    third = await model.invoke(_request("unrelated-request"))
    assert third.succeeded
    assert hidden not in repr(fake.chat.completions.calls[2]["messages"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured", "provider_value"),
    [("low", "high"), ("medium", "high"), ("high", "high"), ("xhigh", "max"), ("max", "max")],
)
async def test_reasoning_effort_compatibility_aliases(
    configured: str,
    provider_value: str,
) -> None:
    fake = _FakeClient([_completion()])
    model = DeepSeekChatModel(
        DeepSeekChatSettings(
            "deepseek-v4-pro",
            reasoning_effort=configured,
            max_transport_retries=0,
        ),
        client=fake,
    )

    await model.invoke(_request("reasoning-alias"))

    assert fake.chat.completions.calls[0]["reasoning_effort"] == provider_value
    assert model.provenance().reasoning_effort == provider_value


@pytest.mark.asyncio
async def test_cancellation_during_retry_backoff_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeClient([_ProviderError(429), _completion()])
    model = DeepSeekChatModel(
        DeepSeekChatSettings(
            "deepseek-v4-pro",
            max_transport_retries=1,
            retry_backoff_seconds=0.01,
        ),
        client=fake,
    )

    async def cancel_sleep(_delay: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(adapter_module.asyncio, "sleep", cancel_sleep)

    with pytest.raises(asyncio.CancelledError):
        await model.invoke(_request("cancel-retry"))

    assert len(fake.chat.completions.calls) == 1


def test_reasoning_content_is_bounded_before_transient_retention() -> None:
    request = _request("reasoning-bound")
    response = _completion(
        finish_reason="tool_calls",
        content=None,
        reasoning_content="r" * (adapter_module._MAX_PROVIDER_REASONING_CHARS + 1),
        tool_calls=[_tool_call()],
    )

    result = adapter_module._normalize_provider_response(request, response)

    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT
