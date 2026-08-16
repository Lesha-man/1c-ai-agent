from __future__ import annotations

import asyncio
import importlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from time import monotonic
from typing import Any, Protocol, cast

from openai import OpenAIError

from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ContextSegment,
    ContextSegmentKind,
    JsonSchema,
    JsonType,
    ModelControls,
    ModelFailureKind,
    ModelFinishReason,
    ModelRequest,
    ModelTurnResult,
    ModelUsage,
    RawModelResponse,
    RawToolCall,
    normalize_response,
)

DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_CLIENT_SDK_VERSION = "2.48.0"
_MAX_MODEL_ID_CHARS = 256
_MAX_API_KEY_ENV_CHARS = 128
_MAX_PROVIDER_CHOICES = 4
_MAX_PROVIDER_TOOL_CALLS = 64
_MAX_PROVIDER_REASONING_CHARS = 262_144
_STRUCTURED_VALUE_FIELD = "value"
_ALLOWED_REASONING_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})
_RETRYABLE_FAILURES = frozenset(
    {ModelFailureKind.RATE_LIMIT, ModelFailureKind.TIMEOUT, ModelFailureKind.UNAVAILABLE}
)


class _ChatCompletionsResource(Protocol):
    async def create(self, **kwargs: Any) -> object: ...


class _ChatResource(Protocol):
    @property
    def completions(self) -> _ChatCompletionsResource: ...


class _AsyncDeepSeekClient(Protocol):
    @property
    def chat(self) -> _ChatResource: ...

    async def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class DeepSeekChatSettings:
    model: str
    api_key_env: str = "DEEPSEEK_API_KEY"
    reasoning_effort: str | None = None
    max_tokens: int = 4096
    max_transport_retries: int = 2
    retry_backoff_seconds: float = 0.25

    def __post_init__(self) -> None:
        model = self.model.strip()
        if not model or len(model) > _MAX_MODEL_ID_CHARS:
            raise ValueError("DeepSeek model must be a non-empty bounded model ID")
        api_key_env = self.api_key_env.strip()
        if (
            not api_key_env
            or len(api_key_env) > _MAX_API_KEY_ENV_CHARS
            or any(char.isspace() for char in api_key_env)
            or "=" in api_key_env
            or "\x00" in api_key_env
        ):
            raise ValueError("DeepSeek API-key environment name is invalid")
        effort = self.reasoning_effort
        if effort is not None:
            effort = effort.strip().casefold()
            if not effort or effort not in _ALLOWED_REASONING_EFFORTS:
                raise ValueError("unsupported DeepSeek reasoning effort")
        if isinstance(self.max_tokens, bool) or not isinstance(self.max_tokens, int):
            raise TypeError("max_tokens must be an integer")
        if self.max_tokens <= 0:
            raise ValueError("max_tokens must be positive")
        if isinstance(self.max_transport_retries, bool) or not isinstance(
            self.max_transport_retries, int
        ):
            raise TypeError("max_transport_retries must be an integer")
        if self.max_transport_retries < 0 or self.max_transport_retries > 8:
            raise ValueError("max_transport_retries must be between 0 and 8")
        if isinstance(self.retry_backoff_seconds, bool) or not isinstance(
            self.retry_backoff_seconds, (int, float)
        ):
            raise TypeError("retry_backoff_seconds must be a number")
        if (
            not isfinite(float(self.retry_backoff_seconds))
            or self.retry_backoff_seconds < 0
            or self.retry_backoff_seconds > 30
        ):
            raise ValueError("retry_backoff_seconds must be finite and between 0 and 30")
        if self.max_transport_retries and self.retry_backoff_seconds == 0:
            raise ValueError("retry_backoff_seconds must be positive when retries are enabled")
        object.__setattr__(self, "model", model)
        object.__setattr__(self, "api_key_env", api_key_env)
        object.__setattr__(self, "reasoning_effort", effort)


@dataclass(frozen=True, slots=True)
class DeepSeekConfigurationProvenance:
    provider: str
    sdk_version: str
    model: str
    transport: str
    thinking: str
    reasoning_effort: str | None
    max_tokens: int
    max_transport_retries: int


@dataclass(frozen=True, slots=True)
class _PendingToolContinuation:
    request: ModelRequest
    messages: tuple[dict[str, object], ...]
    call_ids: tuple[str, ...]


class DeepSeekChatModel:
    """DeepSeek OpenAI-format Chat Completions adapter behind ModelGateway."""

    def __init__(
        self,
        settings: DeepSeekChatSettings,
        *,
        environ: Mapping[str, str] | None = None,
        client: _AsyncDeepSeekClient | None = None,
    ) -> None:
        self._settings = settings
        self._closed = False
        self._owns_client = client is None
        self._operation_lock = asyncio.Lock()
        self._pending_continuation: _PendingToolContinuation | None = None
        if client is not None:
            self._client = client
            return
        environment = dict(os.environ if environ is None else environ)
        api_key = environment.get(settings.api_key_env, "").strip()
        if not api_key:
            raise ValueError(f"DeepSeek credential is missing from {settings.api_key_env}")
        self._client = _build_client(api_key)

    def provenance(self) -> DeepSeekConfigurationProvenance:
        effort = self._settings.reasoning_effort
        return DeepSeekConfigurationProvenance(
            provider="deepseek-chat-completions",
            sdk_version=f"openai-sdk/{DEEPSEEK_CLIENT_SDK_VERSION}",
            model=self._settings.model,
            transport="direct",
            thinking="enabled" if effort not in {None, "none"} else "disabled",
            reasoning_effort=None if effort in {None, "none"} else _provider_effort(effort),
            max_tokens=self._settings.max_tokens,
            max_transport_retries=self._settings.max_transport_retries,
        )

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        if not isinstance(request, ModelRequest):
            raise TypeError("DeepSeek request must be a ModelRequest")
        if not isinstance(controls, ModelControls):
            raise TypeError("DeepSeek controls must be ModelControls")
        async with self._operation_lock:
            return await self._invoke_locked(request, controls)

    async def _invoke_locked(
        self,
        request: ModelRequest,
        controls: ModelControls,
    ) -> ModelTurnResult:
        started = monotonic()
        if self._closed:
            return ModelTurnResult.failed(
                kind=ModelFailureKind.CONFIGURATION,
                message="DeepSeek model adapter is closed",
                duration_seconds=0.0,
            )
        deadline = monotonic() + controls.effective_timeout_seconds()
        if deadline <= monotonic():
            return ModelTurnResult.failed(
                kind=ModelFailureKind.TIMEOUT,
                message="DeepSeek model deadline elapsed before invocation",
                duration_seconds=0.0,
            )

        continuation_messages = None
        if self._pending_continuation is not None:
            continuation_messages = _continuation_messages(self._pending_continuation, request)
            if continuation_messages is None:
                self._pending_continuation = None
        payload = _build_request_payload(
            request,
            self._settings,
            messages=continuation_messages,
        )
        attempts = self._settings.max_transport_retries + 1
        for attempt in range(attempts):
            remaining = deadline - monotonic()
            if remaining <= 0:
                return ModelTurnResult.failed(
                    kind=ModelFailureKind.TIMEOUT,
                    message="DeepSeek model invocation exceeded its timeout/deadline",
                    duration_seconds=monotonic() - started,
                )
            response: object | None = None
            try:
                async with asyncio.timeout(remaining):
                    response = await self._client.chat.completions.create(
                        **cast(dict[str, Any], payload),
                        timeout=remaining,
                    )
                try:
                    result = _normalize_provider_response(request, response)
                except _ProviderShapeError:
                    result = ModelTurnResult.failed(
                        kind=ModelFailureKind.MALFORMED_OUTPUT,
                        message="DeepSeek response shape was invalid",
                        duration_seconds=0.0,
                    )
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                result = ModelTurnResult.failed(
                    kind=ModelFailureKind.TIMEOUT,
                    message="DeepSeek model invocation exceeded its timeout/deadline",
                    duration_seconds=0.0,
                )
            except OpenAIError as exc:
                result = _normalize_provider_exception(exc)

            if result.succeeded and result.finish_reason is ModelFinishReason.TOOL_CALLS:
                if response is None:
                    raise AssertionError("successful DeepSeek tool turn lost provider response")
                assistant_message = _validated_assistant_tool_message(response, result)
                sent_messages = _payload_messages(payload)
                self._pending_continuation = _PendingToolContinuation(
                    request=request,
                    messages=tuple([*sent_messages, assistant_message]),
                    call_ids=tuple(call.call_id for call in result.tool_calls),
                )
            elif result.succeeded:
                self._pending_continuation = None

            if (
                result.failure is None
                or result.failure.kind not in _RETRYABLE_FAILURES
                or attempt + 1 >= attempts
            ):
                return result.with_duration(monotonic() - started)
            delay = self._settings.retry_backoff_seconds * (2**attempt)
            remaining = deadline - monotonic()
            if remaining <= delay:
                return ModelTurnResult.failed(
                    kind=ModelFailureKind.TIMEOUT,
                    message="DeepSeek model retry budget exhausted by deadline",
                    duration_seconds=monotonic() - started,
                )
            await asyncio.sleep(delay)
        raise AssertionError("DeepSeek retry loop exhausted without a result")

    async def close(self) -> None:
        async with self._operation_lock:
            if self._closed:
                return
            self._pending_continuation = None
            self._closed = True
            if self._owns_client:
                await self._client.close()


def _build_client(api_key: str) -> _AsyncDeepSeekClient:
    openai = importlib.import_module("openai")
    version = getattr(openai, "__version__", None)
    if version != DEEPSEEK_CLIENT_SDK_VERSION:
        raise RuntimeError(
            "DeepSeek client SDK version mismatch: "
            f"expected {DEEPSEEK_CLIENT_SDK_VERSION}, got {version!r}"
        )
    client_type = getattr(openai, "AsyncOpenAI", None)
    http_client_type = getattr(openai, "DefaultAsyncHttpxClient", None)
    if client_type is None or http_client_type is None:
        raise RuntimeError("pinned SDK does not expose the required async DeepSeek client")
    try:
        http_client = http_client_type(trust_env=False)
        return cast(
            _AsyncDeepSeekClient,
            client_type(
                api_key=api_key,
                base_url=DEEPSEEK_BASE_URL,
                max_retries=0,
                http_client=http_client,
            ),
        )
    except Exception:  # noqa: BLE001 - SDK constructor errors may echo credentials
        raise ValueError("DeepSeek direct transport could not be constructed") from None


def _build_request_payload(
    request: ModelRequest,
    settings: DeepSeekChatSettings,
    *,
    messages: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    provider_messages = _base_messages(request) if messages is None else messages

    tools: list[dict[str, object]] = []
    for tool in request.tools:
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": tool.name.value,
                    "description": tool.description,
                    "parameters": tool.arguments.to_json_schema(
                        max_expansion_chars=request.budget.max_tool_schema_chars
                    ),
                },
            }
        )

    payload: dict[str, object] = {
        "model": settings.model,
        "messages": provider_messages,
        "stream": False,
        "max_tokens": settings.max_tokens,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if request.output_schema is not None:
        payload["response_format"] = {"type": "json_object"}
    effort = settings.reasoning_effort
    if effort in {None, "none"}:
        payload["extra_body"] = {"thinking": {"type": "disabled"}}
    else:
        payload["extra_body"] = {"thinking": {"type": "enabled"}}
        payload["reasoning_effort"] = _provider_effort(effort)
    return payload


def _base_messages(request: ModelRequest) -> list[dict[str, object]]:
    messages: list[dict[str, object]] = []
    if request.output_schema is not None:
        provider_schema = _provider_output_schema(request.output_schema, request)
        serialized = json.dumps(
            provider_schema,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        messages.append(
            {
                "role": "system",
                "content": (
                    "Return only JSON. The final JSON value must satisfy this JSON Schema exactly: "
                    f"{serialized}"
                ),
            }
        )
    for segment in request.segments:
        role = "system" if segment.kind is ContextSegmentKind.SYSTEM_POLICY else "user"
        provenance = f"\nprovenance: {segment.provenance}" if segment.provenance else ""
        messages.append(
            {
                "role": role,
                "content": (
                    f"[{segment.kind.value}:{segment.segment_id}]{provenance}\n{segment.content}"
                ),
            }
        )
    return messages


def _continuation_messages(
    pending: _PendingToolContinuation,
    request: ModelRequest,
) -> list[dict[str, object]] | None:
    previous = pending.request
    if (
        request.tools != previous.tools
        or request.output_schema != previous.output_schema
        or request.budget != previous.budget
        or request.schema_version != previous.schema_version
    ):
        return None
    prefix_size = len(previous.segments)
    if request.segments[:prefix_size] != previous.segments:
        return None
    followups = request.segments[prefix_size:]
    if len(followups) != len(pending.call_ids):
        return None
    if any(segment.kind is not ContextSegmentKind.TOOL_EVIDENCE for segment in followups):
        return None

    messages = [dict(item) for item in pending.messages]
    for call_id, segment in zip(pending.call_ids, followups, strict=True):
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": segment.content,
            }
        )
    return messages


def _payload_messages(payload: Mapping[str, object]) -> list[dict[str, object]]:
    value = payload.get("messages")
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise AssertionError("DeepSeek payload messages lost their internal shape")
    return [dict(item) for item in value]


def _validated_assistant_tool_message(
    response: object,
    result: ModelTurnResult,
) -> dict[str, object]:
    choices = _field(response, "choices", None)
    if not isinstance(choices, list) or len(choices) != 1:
        raise AssertionError("validated DeepSeek tool turn lost its single choice")
    message = _field(choices[0], "message", None)
    if message is None:
        raise AssertionError("validated DeepSeek tool turn lost its assistant message")
    content = _field(message, "content", None)
    reasoning = _field(message, "reasoning_content", None)
    assistant: dict[str, object] = {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {
                "id": call.call_id,
                "type": "function",
                "function": {
                    "name": call.name.value,
                    "arguments": call.arguments_json,
                },
            }
            for call in result.tool_calls
        ],
    }
    if reasoning is not None:
        assistant["reasoning_content"] = reasoning
    return assistant


def _provider_effort(value: str) -> str:
    if value in {"low", "medium"}:
        return "high"
    if value == "xhigh":
        return "max"
    return value


def _provider_output_schema(schema: JsonSchema, request: ModelRequest) -> dict[str, object]:
    provider_schema = schema.to_json_schema(
        max_expansion_chars=request.budget.max_output_schema_chars
    )
    if schema.type is JsonType.OBJECT:
        return provider_schema
    return {
        "type": "object",
        "properties": {_STRUCTURED_VALUE_FIELD: provider_schema},
        "required": [_STRUCTURED_VALUE_FIELD],
        "additionalProperties": False,
    }


def _normalize_provider_response(request: ModelRequest, response: object) -> ModelTurnResult:
    provider_id = _bounded_provider_id(
        _optional_string_field(response, "_request_id") or _optional_string_field(response, "id")
    )
    usage = _normalize_usage(_field(response, "usage", None))
    choices = _field(response, "choices", None)
    if not isinstance(choices, list) or not choices or len(choices) > _MAX_PROVIDER_CHOICES:
        return _malformed(usage, provider_id, "DeepSeek response choices shape was invalid")
    if len(choices) != 1:
        return _malformed(usage, provider_id, "DeepSeek returned multiple completion choices")
    choice = choices[0]
    index = _field(choice, "index", None)
    if index != 0:
        return _malformed(usage, provider_id, "DeepSeek response choice index was invalid")
    finish = _string_field(choice, "finish_reason")
    if finish == "insufficient_system_resource":
        return ModelTurnResult.failed(
            kind=ModelFailureKind.UNAVAILABLE,
            message="DeepSeek inference resources were unavailable",
            duration_seconds=0.0,
            finish_reason=ModelFinishReason.ERROR,
            usage=usage,
            provider_request_id=provider_id,
        )
    finish_reason = {
        "stop": ModelFinishReason.STOP,
        "length": ModelFinishReason.LENGTH,
        "content_filter": ModelFinishReason.REFUSAL,
        "tool_calls": ModelFinishReason.TOOL_CALLS,
    }.get(finish)
    if finish_reason is None:
        return _malformed(usage, provider_id, "DeepSeek returned an unknown finish reason")

    message = _field(choice, "message", None)
    if message is None or _string_field(message, "role") != "assistant":
        return _malformed(usage, provider_id, "DeepSeek response message role was invalid")
    reasoning = _field(message, "reasoning_content", None)
    if reasoning is not None:
        if not isinstance(reasoning, str):
            return _malformed(usage, provider_id, "DeepSeek reasoning content shape was invalid")
        if len(reasoning) > _MAX_PROVIDER_REASONING_CHARS:
            return _malformed(usage, provider_id, "DeepSeek reasoning content exceeded its bound")

    raw_calls = _field(message, "tool_calls", None)
    if raw_calls is None:
        raw_calls = []
    if not isinstance(raw_calls, list) or len(raw_calls) > _MAX_PROVIDER_TOOL_CALLS:
        return _malformed(usage, provider_id, "DeepSeek tool-call shape exceeded its bound")
    tool_calls: list[RawToolCall] = []
    for raw in raw_calls:
        if _string_field(raw, "type") != "function":
            return _malformed(usage, provider_id, "DeepSeek returned a non-function tool call")
        function = _field(raw, "function", None)
        if function is None:
            return _malformed(
                usage, provider_id, "DeepSeek function call was missing function data"
            )
        try:
            tool_calls.append(
                RawToolCall(
                    call_id=_string_field(raw, "id"),
                    name=_string_field(function, "name"),
                    arguments_json=_string_field(function, "arguments"),
                )
            )
        except (TypeError, ValueError, _ProviderShapeError):
            return _malformed(usage, provider_id, "DeepSeek function-call shape was invalid")

    if finish_reason is ModelFinishReason.TOOL_CALLS and not tool_calls:
        return _malformed(usage, provider_id, "DeepSeek tool-call finish had no tool calls")
    if finish_reason is not ModelFinishReason.TOOL_CALLS and tool_calls:
        return _malformed(
            usage, provider_id, "DeepSeek emitted tool calls under another finish reason"
        )

    content = _field(message, "content", None)
    if content is not None:
        if not isinstance(content, str):
            return _malformed(usage, provider_id, "DeepSeek message content shape was invalid")
        if len(content) > request.budget.max_structured_output_chars:
            return _malformed(usage, provider_id, "DeepSeek message content exceeded its bound")
    structured: str | None = None
    if finish_reason is ModelFinishReason.STOP:
        if request.output_schema is None:
            return _malformed(
                usage,
                provider_id,
                "DeepSeek returned text without a declared structured-output schema",
            )
        if not isinstance(content, str) or not content.strip():
            return _malformed(usage, provider_id, "DeepSeek structured output was empty")
        structured = content
        if request.output_schema.type is not JsonType.OBJECT:
            try:
                structured = _unwrap_structured_output(content)
            except (TypeError, ValueError, json.JSONDecodeError):
                return _malformed(
                    usage,
                    provider_id,
                    "DeepSeek wrapped structured output was invalid",
                )

    try:
        raw_response = RawModelResponse(
            finish_reason=finish_reason,
            structured_output_json=structured,
            tool_calls=tuple(tool_calls),
            usage=usage,
            provider_request_id=provider_id,
        )
    except (TypeError, ValueError):
        return _malformed(usage, provider_id, "DeepSeek response fields exceeded contract bounds")
    return normalize_response(request, raw_response, duration_seconds=0.0)


def _unwrap_structured_output(payload: str) -> str:
    value = json.loads(
        payload, object_pairs_hook=_strict_json_object, parse_constant=_reject_constant
    )
    if not isinstance(value, dict) or set(value) != {_STRUCTURED_VALUE_FIELD}:
        raise ValueError("wrapped output must contain exactly one value")
    return json.dumps(
        value[_STRUCTURED_VALUE_FIELD],
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _strict_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key is not allowed")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant is not allowed: {value}")


def _normalize_provider_exception(exc: OpenAIError) -> ModelTurnResult:
    class_name = type(exc).__name__
    status_code = getattr(exc, "status_code", None)
    code = getattr(exc, "code", None)
    request_id = getattr(exc, "request_id", None)
    provider_id = _bounded_provider_id(request_id if isinstance(request_id, str) else None)
    if class_name in {"AuthenticationError", "PermissionDeniedError"} or status_code in {401, 403}:
        kind = ModelFailureKind.AUTHENTICATION
    elif status_code == 402:
        kind = ModelFailureKind.CONFIGURATION
    elif class_name == "RateLimitError" or status_code == 429:
        kind = ModelFailureKind.RATE_LIMIT
    elif class_name in {"APITimeoutError", "TimeoutException"}:
        kind = ModelFailureKind.TIMEOUT
    elif class_name == "APIResponseValidationError":
        kind = ModelFailureKind.MALFORMED_OUTPUT
    elif class_name == "NotFoundError" or status_code == 404:
        kind = ModelFailureKind.CONFIGURATION
    elif class_name == "BadRequestError" or status_code in {400, 422}:
        code_text = code if isinstance(code, str) else ""
        kind = (
            ModelFailureKind.CONTEXT_LIMIT
            if "context" in code_text.casefold()
            else ModelFailureKind.CONFIGURATION
        )
    elif class_name in {"APIConnectionError", "InternalServerError", "ConflictError"} or (
        isinstance(status_code, int) and status_code >= 500
    ):
        kind = ModelFailureKind.UNAVAILABLE
    else:
        kind = ModelFailureKind.UNKNOWN
    return ModelTurnResult.failed(
        kind=kind,
        message=f"DeepSeek request failed ({kind.value})",
        duration_seconds=0.0,
        provider_request_id=provider_id,
    )


def _normalize_usage(value: object) -> ModelUsage | None:
    if value is None:
        return None
    try:
        input_tokens = _non_negative_int_field(value, "prompt_tokens")
        output_tokens = _non_negative_int_field(value, "completion_tokens")
        total_tokens = _non_negative_int_field(value, "total_tokens")
        return ModelUsage(input_tokens, output_tokens, total_tokens)
    except (TypeError, ValueError):
        raise _ProviderShapeError("DeepSeek usage shape was invalid") from None


def _malformed(
    usage: ModelUsage | None,
    provider_id: str | None,
    message: str,
) -> ModelTurnResult:
    return ModelTurnResult.failed(
        kind=ModelFailureKind.MALFORMED_OUTPUT,
        message=message,
        duration_seconds=0.0,
        usage=usage,
        provider_request_id=provider_id,
    )


def _bounded_provider_id(value: str | None) -> str | None:
    if value is None or not value:
        return None
    return value[:512]


class _ProviderShapeError(ValueError):
    pass


def _field(value: object, name: str, default: object) -> object:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return cast(object, getattr(value, name, default))


def _string_field(value: object, name: str) -> str:
    item = _field(value, name, None)
    if not isinstance(item, str) or not item:
        raise _ProviderShapeError(f"DeepSeek field {name} must be a non-empty string")
    return item


def _optional_string_field(value: object, name: str) -> str | None:
    item = _field(value, name, None)
    if item is None:
        return None
    if not isinstance(item, str) or not item:
        raise _ProviderShapeError(f"DeepSeek field {name} must be a string when present")
    return item


def _non_negative_int_field(value: object, name: str) -> int:
    item = _field(value, name, None)
    if isinstance(item, bool) or not isinstance(item, int) or item < 0:
        raise _ProviderShapeError(f"DeepSeek field {name} must be a non-negative integer")
    return item


__all__ = [
    "DEEPSEEK_BASE_URL",
    "DEEPSEEK_CLIENT_SDK_VERSION",
    "DeepSeekChatModel",
    "DeepSeekChatSettings",
    "DeepSeekConfigurationProvenance",
]
