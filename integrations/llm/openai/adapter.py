from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from time import monotonic
from typing import Any, Protocol, cast

from openai import OpenAIError

from tools.model import (
    DEFAULT_MODEL_CONTROLS,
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

OPENAI_SDK_VERSION = "2.48.0"
_MAX_MODEL_ID_CHARS = 256
_MAX_API_KEY_ENV_CHARS = 128
_MAX_REASONING_EFFORT_CHARS = 32
_MAX_PROVIDER_OUTPUT_ITEMS = 64
_MAX_PROVIDER_CONTENT_ITEMS = 64
_STRUCTURED_VALUE_FIELD = "value"
_RETRYABLE_FAILURES = frozenset(
    {ModelFailureKind.RATE_LIMIT, ModelFailureKind.TIMEOUT, ModelFailureKind.UNAVAILABLE}
)
_ALLOWED_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
_CACHE_STABLE_SEGMENT_KINDS = frozenset(
    {ContextSegmentKind.SYSTEM_POLICY, ContextSegmentKind.SELECTED_SKILL}
)
_CACHE_IDENTITY_VERSION = 1


class _ResponsesResource(Protocol):
    async def create(self, **kwargs: Any) -> object: ...


class _AsyncOpenAIClient(Protocol):
    @property
    def responses(self) -> _ResponsesResource: ...

    async def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class OpenAIResponsesSettings:
    model: str
    api_key_env: str = "OPENAI_API_KEY"
    store: bool = False
    reasoning_effort: str | None = None
    max_output_tokens: int = 4096
    max_transport_retries: int = 2
    retry_backoff_seconds: float = 0.25

    def __post_init__(self) -> None:
        model = self.model.strip()
        if not model or len(model) > _MAX_MODEL_ID_CHARS:
            raise ValueError("OpenAI model must be a non-empty bounded model ID")
        api_key_env = self.api_key_env.strip()
        if (
            not api_key_env
            or len(api_key_env) > _MAX_API_KEY_ENV_CHARS
            or any(char.isspace() for char in api_key_env)
            or "=" in api_key_env
            or "\x00" in api_key_env
        ):
            raise ValueError("OpenAI API-key environment name is invalid")
        if not isinstance(self.store, bool):
            raise TypeError("OpenAI store must be a boolean")
        reasoning_effort = self.reasoning_effort
        if reasoning_effort is not None:
            reasoning_effort = reasoning_effort.strip().lower()
            if (
                not reasoning_effort
                or len(reasoning_effort) > _MAX_REASONING_EFFORT_CHARS
                or reasoning_effort not in _ALLOWED_REASONING_EFFORTS
            ):
                raise ValueError("unsupported OpenAI reasoning effort")
        if isinstance(self.max_output_tokens, bool) or not isinstance(self.max_output_tokens, int):
            raise TypeError("max_output_tokens must be an integer")
        if self.max_output_tokens <= 0:
            raise ValueError("max_output_tokens must be positive")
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
        object.__setattr__(self, "reasoning_effort", reasoning_effort)


@dataclass(frozen=True, slots=True)
class OpenAIConfigurationProvenance:
    provider: str
    sdk_version: str
    model: str
    store: bool
    reasoning_effort: str | None
    max_output_tokens: int
    max_transport_retries: int


class OpenAIResponsesModel:
    """OpenAI Responses API adapter behind the provider-neutral model gateway."""

    def __init__(
        self,
        settings: OpenAIResponsesSettings,
        *,
        environ: Mapping[str, str] | None = None,
        client: _AsyncOpenAIClient | None = None,
    ) -> None:
        self._settings = settings
        self._closed = False
        self._owns_client = client is None
        if client is not None:
            self._client = client
            return
        environment = {} if environ is None else dict(environ)
        if environ is None:
            import os

            environment = dict(os.environ)
        api_key = environment.get(settings.api_key_env, "").strip()
        if not api_key:
            raise ValueError(f"OpenAI credential is missing from {settings.api_key_env}")
        self._client = _build_client(api_key)

    def provenance(self) -> OpenAIConfigurationProvenance:
        return OpenAIConfigurationProvenance(
            provider="openai-responses",
            sdk_version=OPENAI_SDK_VERSION,
            model=self._settings.model,
            store=self._settings.store,
            reasoning_effort=self._settings.reasoning_effort,
            max_output_tokens=self._settings.max_output_tokens,
            max_transport_retries=self._settings.max_transport_retries,
        )

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        if not isinstance(request, ModelRequest):
            raise TypeError("OpenAI request must be a ModelRequest")
        if not isinstance(controls, ModelControls):
            raise TypeError("OpenAI controls must be ModelControls")
        started = monotonic()
        if self._closed:
            return ModelTurnResult.failed(
                kind=ModelFailureKind.CONFIGURATION,
                message="OpenAI model adapter is closed",
                duration_seconds=0.0,
            )
        deadline = monotonic() + controls.effective_timeout_seconds()
        if deadline <= monotonic():
            return ModelTurnResult.failed(
                kind=ModelFailureKind.TIMEOUT,
                message="OpenAI model deadline elapsed before invocation",
                duration_seconds=0.0,
            )
        payload = _build_request_payload(request, self._settings)
        attempts = self._settings.max_transport_retries + 1
        for attempt in range(attempts):
            remaining = deadline - monotonic()
            if remaining <= 0:
                return ModelTurnResult.failed(
                    kind=ModelFailureKind.TIMEOUT,
                    message="OpenAI model invocation exceeded its timeout/deadline",
                    duration_seconds=monotonic() - started,
                )
            try:
                async with asyncio.timeout(remaining):
                    response = await self._client.responses.create(
                        **cast(dict[str, Any], payload),
                        timeout=remaining,
                    )
                try:
                    result = _normalize_provider_response(request, response)
                except _ProviderShapeError:
                    result = ModelTurnResult.failed(
                        kind=ModelFailureKind.MALFORMED_OUTPUT,
                        message="OpenAI response shape was invalid",
                        duration_seconds=0.0,
                    )
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                result = ModelTurnResult.failed(
                    kind=ModelFailureKind.TIMEOUT,
                    message="OpenAI model invocation exceeded its timeout/deadline",
                    duration_seconds=0.0,
                )
            except OpenAIError as exc:
                result = _normalize_provider_exception(exc)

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
                    message="OpenAI model retry budget exhausted by deadline",
                    duration_seconds=monotonic() - started,
                )
            await asyncio.sleep(delay)
        raise AssertionError("OpenAI retry loop exhausted without a result")

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._owns_client:
            await self._client.close()


def _build_client(api_key: str) -> _AsyncOpenAIClient:
    openai = importlib.import_module("openai")
    version = getattr(openai, "__version__", None)
    if version != OPENAI_SDK_VERSION:
        raise RuntimeError(
            f"OpenAI SDK version mismatch: expected {OPENAI_SDK_VERSION}, got {version!r}"
        )
    client_type = getattr(openai, "AsyncOpenAI", None)
    if client_type is None:
        raise RuntimeError("pinned OpenAI SDK does not expose AsyncOpenAI")
    return cast(_AsyncOpenAIClient, client_type(api_key=api_key, max_retries=0))


def _drop_unsupported_openai_schema_keywords(value: object) -> None:
    if isinstance(value, dict):
        value.pop("maxProperties", None)
        for item in value.values():
            _drop_unsupported_openai_schema_keywords(item)
    elif isinstance(value, list):
        for item in value:
            _drop_unsupported_openai_schema_keywords(item)


def _project_openai_strict_output_schema(schema: JsonSchema, value: dict[str, object]) -> None:
    """Represent repository-optional output fields as required nullable provider fields.

    OpenAI strict Structured Outputs requires every object property to appear in
    ``required``. The repository contract intentionally has optional properties, so the
    provider projection makes those fields nullable while response normalization removes
    only the synthetic nulls before the provider-neutral schema validates the payload.
    """

    if schema.type is JsonType.OBJECT:
        properties = value.get("properties")
        if not isinstance(properties, dict):
            raise TypeError("OpenAI output schema projection lost object properties")
        value["required"] = [item.name for item in schema.properties]
        for item in schema.properties:
            projected = properties.get(item.name)
            if not isinstance(projected, dict):
                raise TypeError("OpenAI output schema projection lost a property")
            _project_openai_strict_output_schema(item.schema, projected)
            if not item.required:
                _make_openai_nullable(projected)
        return
    if schema.type is JsonType.ARRAY:
        if schema.items is None:
            raise RuntimeError("OpenAI output schema projection lost array items")
        items = value.get("items")
        if not isinstance(items, dict):
            raise TypeError("OpenAI output schema projection lost array items")
        _project_openai_strict_output_schema(schema.items, items)


def _make_openai_nullable(value: dict[str, object]) -> None:
    kind = value.get("type")
    if kind == JsonType.NULL.value:
        return
    if isinstance(kind, str):
        value["type"] = [kind, JsonType.NULL.value]
    elif isinstance(kind, list) and all(isinstance(item, str) for item in kind):
        if JsonType.NULL.value not in kind:
            value["type"] = [*kind, JsonType.NULL.value]
    else:
        raise TypeError("OpenAI output schema projection has an invalid type")

    enum_values = value.get("enum")
    if enum_values is not None:
        if not isinstance(enum_values, list):
            raise TypeError("OpenAI output schema projection has an invalid enum")
        if None not in enum_values:
            value["enum"] = [*enum_values, None]


def _build_request_payload(
    request: ModelRequest,
    settings: OpenAIResponsesSettings,
) -> dict[str, object]:
    messages: list[dict[str, str]] = []
    for segment in request.segments:
        role = "developer" if segment.kind is ContextSegmentKind.SYSTEM_POLICY else "user"
        provenance = f"\nprovenance: {segment.provenance}" if segment.provenance else ""
        messages.append(
            {
                "role": role,
                "content": (
                    f"[{segment.kind.value}:{segment.segment_id}]{provenance}\n{segment.content}"
                ),
            }
        )
    tools: list[dict[str, object]] = []
    for tool in request.tools:
        parameters = tool.arguments.to_json_schema(
            max_expansion_chars=request.budget.max_tool_schema_chars
        )
        _drop_unsupported_openai_schema_keywords(parameters)
        tools.append(
            {
                "type": "function",
                "name": tool.name.value,
                "description": tool.description,
                "parameters": parameters,
                "strict": _supports_openai_strict(tool.arguments),
            }
        )
    payload: dict[str, object] = {
        "model": settings.model,
        "input": messages,
        "store": settings.store,
        "background": False,
        "stream": False,
        "truncation": "disabled",
        "max_output_tokens": settings.max_output_tokens,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
        payload["parallel_tool_calls"] = not any(bool(item["strict"]) for item in tools)
    if request.output_schema is not None:
        schema, strict = _provider_output_schema(request.output_schema, request)
        payload["text"] = {
            "format": {
                "type": "json_schema",
                "name": "onec_agent_output",
                "schema": schema,
                "strict": strict,
            }
        }
    if settings.reasoning_effort is not None:
        payload["reasoning"] = {"effort": settings.reasoning_effort}
    payload["prompt_cache_key"] = _prompt_cache_key(
        request,
        settings,
        tools=tools,
        output_config=payload.get("text"),
    )
    return payload


def _prompt_cache_key(
    request: ModelRequest,
    settings: OpenAIResponsesSettings,
    *,
    tools: list[dict[str, object]],
    output_config: object | None,
) -> str:
    stable_prefix: list[dict[str, object]] = []
    for segment in request.segments:
        if segment.kind not in _CACHE_STABLE_SEGMENT_KINDS and not segment.cache_stable:
            break
        stable_prefix.append(
            {
                "segment_id": segment.segment_id,
                "kind": segment.kind.value,
                "content": segment.content,
                "provenance": segment.provenance,
            }
        )
    identity = {
        "version": _CACHE_IDENTITY_VERSION,
        "provider": "openai-responses",
        "model": settings.model,
        "api_key_env": settings.api_key_env,
        "store": settings.store,
        "reasoning_effort": settings.reasoning_effort,
        "max_output_tokens": settings.max_output_tokens,
        "stable_prefix": stable_prefix,
        "tools": tools,
        "output": output_config,
    }
    encoded = json.dumps(
        identity,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _provider_output_schema(
    schema: JsonSchema,
    request: ModelRequest,
) -> tuple[dict[str, object], bool]:
    provider_schema = schema.to_json_schema(
        max_expansion_chars=request.budget.max_output_schema_chars
    )
    _drop_unsupported_openai_schema_keywords(provider_schema)
    _project_openai_strict_output_schema(schema, provider_schema)
    if schema.type is JsonType.OBJECT:
        return provider_schema, True
    wrapped = {
        "type": "object",
        "properties": {_STRUCTURED_VALUE_FIELD: provider_schema},
        "required": [_STRUCTURED_VALUE_FIELD],
        "additionalProperties": False,
    }
    return wrapped, True


def _supports_openai_strict(schema: JsonSchema) -> bool:
    stack = [schema]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if current.type is JsonType.OBJECT and any(
            not item.required for item in current.properties
        ):
            return False
        stack.extend(item.schema for item in current.properties)
        if current.items is not None:
            stack.append(current.items)
    return True


def _normalize_provider_response(request: ModelRequest, response: object) -> ModelTurnResult:
    status = _string_field(response, "status")
    provider_id = _bounded_provider_id(_optional_string_field(response, "_request_id"))
    usage = _normalize_usage(_field(response, "usage", None))
    if status == "cancelled":
        return ModelTurnResult.failed(
            kind=ModelFailureKind.CANCELLED,
            message="OpenAI response was cancelled",
            duration_seconds=0.0,
            finish_reason=ModelFinishReason.CANCELLED,
            usage=usage,
            provider_request_id=provider_id,
        )
    if status == "incomplete":
        details = _field(response, "incomplete_details", None)
        reason = _optional_string_field(details, "reason") if details is not None else None
        if reason == "max_output_tokens":
            finish = ModelFinishReason.LENGTH
        elif reason == "content_filter":
            finish = ModelFinishReason.REFUSAL
        else:
            return _malformed(
                usage,
                provider_id,
                "OpenAI incomplete response had an unknown reason",
            )
        raw = RawModelResponse(
            finish_reason=finish,
            usage=usage,
            provider_request_id=provider_id,
        )
        return normalize_response(request, raw, duration_seconds=0.0)
    if status == "failed":
        return _normalize_failed_response(response, usage, provider_id)
    if status != "completed":
        return ModelTurnResult.failed(
            kind=ModelFailureKind.MALFORMED_OUTPUT,
            message="OpenAI Responses API returned a non-terminal or unknown status",
            duration_seconds=0.0,
            usage=usage,
            provider_request_id=provider_id,
        )

    output = _field(response, "output", None)
    if not isinstance(output, list) or len(output) > _MAX_PROVIDER_OUTPUT_ITEMS:
        return _malformed(usage, provider_id, "OpenAI response output shape exceeded its bound")
    tool_calls: list[RawToolCall] = []
    output_text: list[str] = []
    refusal = False
    for item in output:
        item_type = _optional_string_field(item, "type")
        if item_type == "reasoning":
            continue
        if item_type == "function_call":
            status_value = _optional_string_field(item, "status")
            if status_value not in {None, "completed"}:
                return _malformed(usage, provider_id, "OpenAI function call was incomplete")
            if _optional_string_field(item, "namespace") is not None:
                return _malformed(
                    usage,
                    provider_id,
                    "OpenAI function call used an unexpected namespace",
                )
            try:
                tool_calls.append(
                    RawToolCall(
                        call_id=_string_field(item, "call_id"),
                        name=_string_field(item, "name"),
                        arguments_json=_string_field(item, "arguments"),
                    )
                )
            except (TypeError, ValueError):
                return _malformed(usage, provider_id, "OpenAI function-call shape was invalid")
            continue
        if item_type == "message":
            role = _optional_string_field(item, "role")
            message_status = _optional_string_field(item, "status")
            phase = _optional_string_field(item, "phase")
            if role != "assistant" or message_status != "completed":
                return _malformed(
                    usage, provider_id, "OpenAI output message role/status was invalid"
                )
            if phase not in {None, "commentary", "final_answer"}:
                return _malformed(usage, provider_id, "OpenAI output message phase was invalid")
            if phase == "commentary":
                continue
            content = _field(item, "content", None)
            if not isinstance(content, list) or len(content) > _MAX_PROVIDER_CONTENT_ITEMS:
                return _malformed(usage, provider_id, "OpenAI message content shape was invalid")
            for part in content:
                part_type = _optional_string_field(part, "type")
                if part_type == "output_text":
                    text = _field(part, "text", None)
                    if not isinstance(text, str):
                        return _malformed(
                            usage, provider_id, "OpenAI output_text shape was invalid"
                        )
                    output_text.append(text)
                elif part_type == "refusal":
                    refusal = True
                else:
                    return _malformed(
                        usage, provider_id, "OpenAI message contained unknown content"
                    )
            continue
        return _malformed(usage, provider_id, "OpenAI response contained an undeclared tool/item")

    if refusal:
        raw = RawModelResponse(
            ModelFinishReason.REFUSAL,
            usage=usage,
            provider_request_id=provider_id,
        )
        return normalize_response(request, raw, duration_seconds=0.0)
    structured: str | None = None
    if output_text:
        if request.output_schema is None:
            return _malformed(
                usage,
                provider_id,
                "OpenAI returned text without a declared structured-output schema",
            )
        structured = "".join(output_text)
        if len(structured) > request.budget.max_structured_output_chars:
            return _malformed(usage, provider_id, "OpenAI structured output exceeded its bound")
        try:
            structured = _normalize_structured_output(request.output_schema, structured)
        except (TypeError, ValueError):
            return _malformed(
                usage,
                provider_id,
                "OpenAI structured output was invalid",
            )
    finish = ModelFinishReason.TOOL_CALLS if tool_calls else ModelFinishReason.STOP
    try:
        raw = RawModelResponse(
            finish_reason=finish,
            structured_output_json=structured,
            tool_calls=tuple(tool_calls),
            usage=usage,
            provider_request_id=provider_id,
        )
    except (TypeError, ValueError):
        return _malformed(usage, provider_id, "OpenAI response fields exceeded contract bounds")
    return normalize_response(request, raw, duration_seconds=0.0)


def _normalize_structured_output(schema: JsonSchema, payload: str) -> str:
    value = json.loads(
        payload,
        parse_constant=_reject_json_constant,
        object_pairs_hook=_strict_json_object,
    )
    if schema.type is not JsonType.OBJECT:
        if not isinstance(value, dict) or set(value) != {_STRUCTURED_VALUE_FIELD}:
            raise ValueError("wrapped structured output must contain exactly one value field")
        value = value[_STRUCTURED_VALUE_FIELD]
    value = _strip_openai_optional_nulls(schema, value)
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _strip_openai_optional_nulls(schema: JsonSchema, value: object) -> object:
    if schema.type is JsonType.OBJECT and isinstance(value, dict):
        properties = {item.name: item for item in schema.properties}
        normalized: dict[str, object] = {}
        for name, item_value in value.items():
            property_contract = properties.get(name)
            if property_contract is None:
                normalized[name] = item_value
                continue
            if item_value is None and not property_contract.required:
                continue
            normalized[name] = _strip_openai_optional_nulls(
                property_contract.schema,
                item_value,
            )
        return normalized
    if schema.type is JsonType.ARRAY and isinstance(value, list) and schema.items is not None:
        return [_strip_openai_optional_nulls(schema.items, item) for item in value]
    return value


def _strict_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key is not allowed: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant is not allowed: {value}")


def _normalize_failed_response(
    response: object,
    usage: ModelUsage | None,
    provider_id: str | None,
) -> ModelTurnResult:
    error = _field(response, "error", None)
    code = _optional_string_field(error, "code") if error is not None else None
    if isinstance(code, str) and "context" in code.lower():
        kind = ModelFailureKind.CONTEXT_LIMIT
    else:
        kind = (
            {
                "rate_limit_exceeded": ModelFailureKind.RATE_LIMIT,
                "server_error": ModelFailureKind.UNAVAILABLE,
                "invalid_prompt": ModelFailureKind.CONFIGURATION,
            }.get(code, ModelFailureKind.UNKNOWN)
            if code is not None
            else ModelFailureKind.UNKNOWN
        )
    return ModelTurnResult.failed(
        kind=kind,
        message=f"OpenAI response failed ({kind.value})",
        duration_seconds=0.0,
        usage=usage,
        provider_request_id=provider_id,
    )


def _normalize_provider_exception(exc: OpenAIError) -> ModelTurnResult:
    class_name = type(exc).__name__
    code = getattr(exc, "code", None)
    status_code = getattr(exc, "status_code", None)
    request_id = getattr(exc, "request_id", None)
    provider_id = _bounded_provider_id(request_id if isinstance(request_id, str) else None)
    if class_name in {"AuthenticationError", "PermissionDeniedError"} or status_code in {401, 403}:
        kind = ModelFailureKind.AUTHENTICATION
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
            if "context" in code_text.lower()
            else ModelFailureKind.CONFIGURATION
        )
    elif class_name in {
        "APIConnectionError",
        "InternalServerError",
        "ConflictError",
    } or (isinstance(status_code, int) and status_code >= 500):
        kind = ModelFailureKind.UNAVAILABLE
    else:
        kind = ModelFailureKind.UNKNOWN
    return ModelTurnResult.failed(
        kind=kind,
        message=f"OpenAI request failed ({kind.value})",
        duration_seconds=0.0,
        provider_request_id=provider_id,
    )


def _bounded_provider_id(value: str | None) -> str | None:
    if value is None or not value:
        return None
    return value[:512]


def _normalize_usage(value: object) -> ModelUsage | None:
    if value is None:
        return None
    try:
        input_tokens = _non_negative_int_field(value, "input_tokens")
        output_tokens = _non_negative_int_field(value, "output_tokens")
        total_tokens = _non_negative_int_field(value, "total_tokens")
        input_details = _field(value, "input_tokens_details", None)
        output_details = _field(value, "output_tokens_details", None)
        cached_input_tokens = (
            _optional_non_negative_int_field(input_details, "cached_tokens")
            if input_details is not None
            else None
        )
        cache_write_tokens = (
            _optional_non_negative_int_field(input_details, "cache_write_tokens")
            if input_details is not None
            else None
        )
        reasoning_output_tokens = (
            _optional_non_negative_int_field(output_details, "reasoning_tokens")
            if output_details is not None
            else None
        )
        return ModelUsage(
            input_tokens,
            output_tokens,
            total_tokens,
            cached_input_tokens=cached_input_tokens,
            cache_write_tokens=cache_write_tokens,
            reasoning_output_tokens=reasoning_output_tokens,
        )
    except (TypeError, ValueError):
        raise _ProviderShapeError("OpenAI usage shape was invalid") from None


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


class _ProviderShapeError(ValueError):
    pass


def _field(value: object, name: str, default: object) -> object:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return cast(object, getattr(value, name, default))


def _string_field(value: object, name: str) -> str:
    item = _field(value, name, None)
    if not isinstance(item, str) or not item:
        raise _ProviderShapeError(f"OpenAI field {name} must be a non-empty string")
    return item


def _optional_string_field(value: object, name: str) -> str | None:
    item = _field(value, name, None)
    if item is None:
        return None
    if not isinstance(item, str) or not item:
        raise _ProviderShapeError(f"OpenAI field {name} must be a string when present")
    return item


def _non_negative_int_field(value: object, name: str) -> int:
    item = _field(value, name, None)
    if isinstance(item, bool) or not isinstance(item, int) or item < 0:
        raise _ProviderShapeError(f"OpenAI field {name} must be a non-negative integer")
    return item


def _optional_non_negative_int_field(value: object, name: str) -> int | None:
    item = _field(value, name, None)
    if item is None:
        return None
    if isinstance(item, bool) or not isinstance(item, int) or item < 0:
        raise _ProviderShapeError(
            f"OpenAI field {name} must be a non-negative integer when present"
        )
    return item
