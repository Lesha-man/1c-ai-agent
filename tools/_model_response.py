from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from ._model_base import (
    _DEFAULT_RETRYABILITY,
    MAX_FAILURE_MESSAGE_CHARS,
    MAX_IDENTIFIER_CHARS,
    MAX_MODEL_JSON_CHARS,
    MAX_PROVIDER_REQUEST_ID_CHARS,
    MODEL_GATEWAY_SCHEMA_VERSION,
    ModelFailureKind,
    ModelRetryability,
    _require_enum,
    _require_identifier,
    _require_non_negative_int,
    _require_non_negative_number,
    _require_positive_int,
    _require_text,
)
from ._model_json import (
    JsonValidationError,
    _canonical_json,
    _reject_json_constant,
    _strict_json_object,
)
from ._model_request import DEFAULT_MODEL_CONTROLS, ModelControls, ModelRequest
from .onec import CapabilityName, ConfigurationTarget, SourcePath, TestScenarioId
from .runtime_diagnostics import (
    event_log_request_from_arguments,
    read_only_query_request_from_arguments,
)


@dataclass(frozen=True, slots=True)
class ModelUsage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd: float | None = None
    cached_input_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_output_tokens: int | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("input_tokens", self.input_tokens),
            ("output_tokens", self.output_tokens),
            ("total_tokens", self.total_tokens),
            ("cached_input_tokens", self.cached_input_tokens),
            ("cache_write_tokens", self.cache_write_tokens),
            ("reasoning_output_tokens", self.reasoning_output_tokens),
        ):
            if value is not None:
                _require_non_negative_int(value, name)
        if (
            self.input_tokens is not None
            and self.output_tokens is not None
            and self.total_tokens is not None
            and self.total_tokens != self.input_tokens + self.output_tokens
        ):
            raise ValueError("total_tokens must equal input_tokens + output_tokens")
        if (
            self.input_tokens is not None
            and self.cached_input_tokens is not None
            and self.cached_input_tokens > self.input_tokens
        ):
            raise ValueError("cached_input_tokens cannot exceed input_tokens")
        if (
            self.input_tokens is not None
            and self.cache_write_tokens is not None
            and self.cache_write_tokens > self.input_tokens
        ):
            raise ValueError("cache_write_tokens cannot exceed input_tokens")
        if (
            self.output_tokens is not None
            and self.reasoning_output_tokens is not None
            and self.reasoning_output_tokens > self.output_tokens
        ):
            raise ValueError("reasoning_output_tokens cannot exceed output_tokens")
        if self.cost_usd is not None:
            _require_non_negative_number(self.cost_usd, "cost_usd")


class ModelFinishReason(StrEnum):
    STOP = "stop"
    TOOL_CALLS = "tool-calls"
    LENGTH = "length"
    REFUSAL = "refusal"
    CANCELLED = "cancelled"
    ERROR = "error"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class ModelFailure:
    kind: ModelFailureKind
    message: str
    retryability: ModelRetryability

    def __post_init__(self) -> None:
        _require_enum(self.kind, ModelFailureKind, "model failure kind")
        _require_text(self.message, "model failure message", MAX_FAILURE_MESSAGE_CHARS)
        _require_enum(self.retryability, ModelRetryability, "model failure retryability")
        expected = _DEFAULT_RETRYABILITY[self.kind]
        if self.retryability is not expected:
            raise ValueError(f"{self.kind.value} failure requires retryability {expected.value}")

    @classmethod
    def normalized(cls, kind: ModelFailureKind, message: str) -> ModelFailure:
        _require_enum(kind, ModelFailureKind, "model failure kind")
        if not isinstance(message, str):
            raise TypeError("model failure message must be a string")
        normalized = message.strip() or kind.value
        return cls(
            kind=kind,
            message=normalized[:MAX_FAILURE_MESSAGE_CHARS],
            retryability=_DEFAULT_RETRYABILITY[kind],
        )


@dataclass(frozen=True, slots=True)
class RawToolCall:
    call_id: str
    name: str
    arguments_json: str

    def __post_init__(self) -> None:
        _require_identifier(self.call_id, "tool call id")
        _require_text(self.name, "tool call name", MAX_IDENTIFIER_CHARS)
        _require_text(self.arguments_json, "tool call arguments_json", MAX_MODEL_JSON_CHARS)


@dataclass(frozen=True, slots=True, init=False)
class ToolCallIntent:
    call_id: str
    name: CapabilityName
    arguments_json: str

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        raise TypeError("ToolCallIntent values are produced only by normalize_response()")

    @classmethod
    def _validated(
        cls,
        *,
        call_id: str,
        name: CapabilityName,
        arguments_json: str,
    ) -> ToolCallIntent:
        _require_identifier(call_id, "tool call id")
        _require_enum(name, CapabilityName, "tool call semantic name")
        payload = _require_text(
            arguments_json,
            "tool call arguments_json",
            MAX_MODEL_JSON_CHARS,
        )
        try:
            value = json.loads(
                payload,
                parse_constant=_reject_json_constant,
                object_pairs_hook=_strict_json_object,
            )
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError("tool call intent arguments must be strict JSON") from exc
        if not isinstance(value, dict):
            raise TypeError("tool call intent arguments must be an object")
        instance = object.__new__(cls)
        object.__setattr__(instance, "call_id", call_id)
        object.__setattr__(instance, "name", name)
        object.__setattr__(instance, "arguments_json", _canonical_json(value))
        return instance

    def arguments(self) -> dict[str, object]:
        value = json.loads(
            self.arguments_json,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_strict_json_object,
        )
        if not isinstance(value, dict):
            raise TypeError("validated tool-call arguments lost their object shape")
        return {str(key): item for key, item in value.items()}


@dataclass(frozen=True, slots=True)
class RawModelResponse:
    finish_reason: ModelFinishReason
    structured_output_json: str | None = None
    tool_calls: tuple[RawToolCall, ...] = ()
    usage: ModelUsage | None = None
    provider_request_id: str | None = None

    def __post_init__(self) -> None:
        _require_enum(self.finish_reason, ModelFinishReason, "model finish_reason")
        if self.structured_output_json is not None:
            _require_text(
                self.structured_output_json,
                "raw structured output",
                MAX_MODEL_JSON_CHARS,
            )
        if not isinstance(self.tool_calls, tuple) or any(
            not isinstance(item, RawToolCall) for item in self.tool_calls
        ):
            raise TypeError("raw model tool_calls must be a tuple of RawToolCall values")
        if self.usage is not None and not isinstance(self.usage, ModelUsage):
            raise TypeError("raw model usage must be ModelUsage")
        if self.provider_request_id is not None:
            _require_text(
                self.provider_request_id,
                "provider request id",
                MAX_PROVIDER_REQUEST_ID_CHARS,
            )


class ModelStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True, slots=True, init=False)
class ModelTurnResult:
    status: ModelStatus
    duration_seconds: float
    schema_version: int
    finish_reason: ModelFinishReason | None
    structured_output_json: str | None
    tool_calls: tuple[ToolCallIntent, ...]
    usage: ModelUsage | None
    provider_request_id: str | None
    failure: ModelFailure | None

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        raise TypeError("successful ModelTurnResult values are produced by normalize_response()")

    @classmethod
    def _create(
        cls,
        *,
        status: ModelStatus,
        duration_seconds: float,
        finish_reason: ModelFinishReason | None = None,
        structured_output_json: str | None = None,
        tool_calls: tuple[ToolCallIntent, ...] = (),
        usage: ModelUsage | None = None,
        provider_request_id: str | None = None,
        failure: ModelFailure | None = None,
        schema_version: int = MODEL_GATEWAY_SCHEMA_VERSION,
    ) -> ModelTurnResult:
        instance = object.__new__(cls)
        object.__setattr__(instance, "status", status)
        object.__setattr__(instance, "duration_seconds", duration_seconds)
        object.__setattr__(instance, "schema_version", schema_version)
        object.__setattr__(instance, "finish_reason", finish_reason)
        object.__setattr__(instance, "structured_output_json", structured_output_json)
        object.__setattr__(instance, "tool_calls", tool_calls)
        object.__setattr__(instance, "usage", usage)
        object.__setattr__(instance, "provider_request_id", provider_request_id)
        object.__setattr__(instance, "failure", failure)
        instance._validate()
        return instance

    def _validate(self) -> None:
        _require_positive_int(self.schema_version, "model result schema_version")
        if self.schema_version != MODEL_GATEWAY_SCHEMA_VERSION:
            raise ValueError(f"unsupported model result schema version: {self.schema_version}")
        _require_enum(self.status, ModelStatus, "model result status")
        _require_non_negative_number(self.duration_seconds, "model duration_seconds")
        if self.finish_reason is not None:
            _require_enum(self.finish_reason, ModelFinishReason, "model result finish_reason")
        if self.structured_output_json is not None:
            _require_text(
                self.structured_output_json,
                "structured model output",
                MAX_MODEL_JSON_CHARS,
            )
        if not isinstance(self.tool_calls, tuple) or any(
            not isinstance(item, ToolCallIntent) for item in self.tool_calls
        ):
            raise TypeError("model result tool_calls must be validated ToolCallIntent values")
        if self.usage is not None and not isinstance(self.usage, ModelUsage):
            raise TypeError("model result usage must be ModelUsage")
        if self.failure is not None and not isinstance(self.failure, ModelFailure):
            raise TypeError("model result failure must be ModelFailure")
        if self.provider_request_id is not None:
            _require_text(
                self.provider_request_id,
                "provider request id",
                MAX_PROVIDER_REQUEST_ID_CHARS,
            )
        if self.status is ModelStatus.SUCCEEDED:
            if self.failure is not None:
                raise ValueError("successful model result cannot carry a failure")
            if self.finish_reason is None:
                raise ValueError("successful model result requires a finish_reason")
            if self.structured_output_json is None and not self.tool_calls:
                raise ValueError("successful model result requires output or tool calls")
        else:
            if self.failure is None:
                raise ValueError("failed model result requires a normalized failure")
            if self.structured_output_json is not None or self.tool_calls:
                raise ValueError("failed model result cannot expose partial model output")

    @classmethod
    def _succeeded(
        cls,
        *,
        duration_seconds: float,
        finish_reason: ModelFinishReason,
        structured_output_json: str | None,
        tool_calls: tuple[ToolCallIntent, ...],
        usage: ModelUsage | None,
        provider_request_id: str | None,
    ) -> ModelTurnResult:
        return cls._create(
            status=ModelStatus.SUCCEEDED,
            duration_seconds=duration_seconds,
            finish_reason=finish_reason,
            structured_output_json=structured_output_json,
            tool_calls=tool_calls,
            usage=usage,
            provider_request_id=provider_request_id,
        )

    @classmethod
    def failed(
        cls,
        *,
        kind: ModelFailureKind,
        message: str,
        duration_seconds: float,
        finish_reason: ModelFinishReason | None = None,
        usage: ModelUsage | None = None,
        provider_request_id: str | None = None,
    ) -> ModelTurnResult:
        return cls._create(
            status=ModelStatus.FAILED,
            duration_seconds=duration_seconds,
            finish_reason=finish_reason,
            usage=usage,
            provider_request_id=provider_request_id,
            failure=ModelFailure.normalized(kind, message),
        )

    def with_duration(self, duration_seconds: float) -> ModelTurnResult:
        return self._create(
            status=self.status,
            duration_seconds=duration_seconds,
            finish_reason=self.finish_reason,
            structured_output_json=self.structured_output_json,
            tool_calls=self.tool_calls,
            usage=self.usage,
            provider_request_id=self.provider_request_id,
            failure=self.failure,
            schema_version=self.schema_version,
        )

    @property
    def succeeded(self) -> bool:
        return self.status is ModelStatus.SUCCEEDED


class ModelGateway(Protocol):
    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult: ...


def normalize_response(
    request: ModelRequest,
    response: RawModelResponse,
    *,
    duration_seconds: float,
) -> ModelTurnResult:
    if not isinstance(request, ModelRequest):
        raise TypeError("request must be a ModelRequest")
    if not isinstance(response, RawModelResponse):
        raise TypeError("response must be a RawModelResponse")
    _require_non_negative_number(duration_seconds, "model duration_seconds")
    if response.finish_reason is ModelFinishReason.REFUSAL:
        return ModelTurnResult.failed(
            kind=ModelFailureKind.REFUSAL,
            message="model refused the request",
            duration_seconds=duration_seconds,
            finish_reason=response.finish_reason,
            usage=response.usage,
            provider_request_id=response.provider_request_id,
        )
    if response.finish_reason is ModelFinishReason.LENGTH:
        return ModelTurnResult.failed(
            kind=ModelFailureKind.CONTEXT_LIMIT,
            message="model output stopped at its length/context limit",
            duration_seconds=duration_seconds,
            finish_reason=response.finish_reason,
            usage=response.usage,
            provider_request_id=response.provider_request_id,
        )
    if response.finish_reason is ModelFinishReason.CANCELLED:
        return ModelTurnResult.failed(
            kind=ModelFailureKind.CANCELLED,
            message="model request was cancelled",
            duration_seconds=duration_seconds,
            finish_reason=response.finish_reason,
            usage=response.usage,
            provider_request_id=response.provider_request_id,
        )
    if response.finish_reason is ModelFinishReason.ERROR:
        return ModelTurnResult.failed(
            kind=ModelFailureKind.UNKNOWN,
            message="model provider returned an error finish reason",
            duration_seconds=duration_seconds,
            finish_reason=response.finish_reason,
            usage=response.usage,
            provider_request_id=response.provider_request_id,
        )

    tools = {item.name: item for item in request.tools}
    if len(response.tool_calls) > request.budget.max_tool_calls:
        return _malformed_result(response, duration_seconds, "model returned too many tool calls")
    call_ids = tuple(item.call_id for item in response.tool_calls)
    if len(call_ids) != len(set(call_ids)):
        return _malformed_result(response, duration_seconds, "duplicate model tool-call IDs")

    validated_calls: list[ToolCallIntent] = []
    for raw_call in response.tool_calls:
        try:
            name = CapabilityName(raw_call.name)
        except ValueError:
            return _malformed_result(
                response,
                duration_seconds,
                f"unknown semantic tool name: {raw_call.name}",
            )
        tool = tools.get(name)
        if tool is None:
            return _malformed_result(
                response,
                duration_seconds,
                f"model called undeclared tool: {name.value}",
            )
        try:
            canonical = tool.arguments.validate_json(
                raw_call.arguments_json,
                max_chars=request.budget.max_tool_argument_chars,
            )
            _validate_semantic_tool_arguments(name, canonical)
        except (JsonValidationError, ValueError, KeyError, TypeError) as exc:
            return _malformed_result(
                response,
                duration_seconds,
                f"invalid arguments for {name.value}: {exc}",
            )
        validated_calls.append(
            ToolCallIntent._validated(
                call_id=raw_call.call_id,
                name=name,
                arguments_json=canonical,
            )
        )

    output_json: str | None = None
    if response.structured_output_json is not None:
        if request.output_schema is None:
            return _malformed_result(
                response,
                duration_seconds,
                "model returned structured output without a declared output schema",
            )
        try:
            output_json = request.output_schema.validate_json(
                response.structured_output_json,
                max_chars=request.budget.max_structured_output_chars,
            )
        except JsonValidationError as exc:
            return _malformed_result(
                response,
                duration_seconds,
                f"invalid structured model output: {exc}",
            )

    if response.finish_reason is ModelFinishReason.TOOL_CALLS and not validated_calls:
        return _malformed_result(
            response,
            duration_seconds,
            "tool-calls finish reason contained no valid tool calls",
        )
    if output_json is None and not validated_calls:
        return _malformed_result(response, duration_seconds, "model returned no usable output")

    return ModelTurnResult._succeeded(
        duration_seconds=duration_seconds,
        finish_reason=response.finish_reason,
        structured_output_json=output_json,
        tool_calls=tuple(validated_calls),
        usage=response.usage,
        provider_request_id=response.provider_request_id,
    )


def _validate_semantic_tool_arguments(name: CapabilityName, payload: str) -> None:
    value = json.loads(
        payload,
        parse_constant=_reject_json_constant,
        object_pairs_hook=_strict_json_object,
    )
    if not isinstance(value, dict):
        raise TypeError("semantic tool arguments must be an object")
    if name is CapabilityName.SEARCH_CODE:
        query = value["query"]
        if not isinstance(query, str) or not query.strip():
            raise ValueError("search_code query must not be empty")
    elif name in {CapabilityName.READ_TEXT, CapabilityName.WRITE_TEXT}:
        SourcePath(_required_string_argument(value, "path"))
    elif name is CapabilityName.DUMP_OBJECTS:
        targets = value["targets"]
        if not isinstance(targets, list) or not targets:
            raise ValueError("dump_objects requires at least one target")
        for target in targets:
            if not isinstance(target, dict):
                raise TypeError("dump target must be an object")
            child_path = target.get("child_path", [])
            if not isinstance(child_path, list) or any(
                not isinstance(item, str) for item in child_path
            ):
                raise ValueError("dump target child_path must be an array of strings")
            ConfigurationTarget(
                object_type=_required_string_argument(target, "object_type"),
                name=_required_string_argument(target, "name"),
                child_path=tuple(child_path),
            )
    elif name is CapabilityName.LOAD_CHANGES:
        paths = value["paths"]
        if not isinstance(paths, list) or not paths:
            raise ValueError("load_changes requires at least one source path")
        for path in paths:
            if not isinstance(path, str):
                raise TypeError("load_changes paths must be strings")
            SourcePath(path)
    elif name is CapabilityName.RUN_TEST:
        TestScenarioId(_required_string_argument(value, "scenario"))
    elif name is CapabilityName.READ_ONLY_QUERY:
        read_only_query_request_from_arguments(value)
    elif name is CapabilityName.READ_EVENT_LOG:
        event_log_request_from_arguments(value)


def _required_string_argument(value: Mapping[str, object], name: str) -> str:
    result = value[name]
    if not isinstance(result, str):
        raise TypeError(f"{name} must be a string")
    return result


def _malformed_result(
    response: RawModelResponse,
    duration_seconds: float,
    message: str,
) -> ModelTurnResult:
    return ModelTurnResult.failed(
        kind=ModelFailureKind.MALFORMED_OUTPUT,
        message=message,
        duration_seconds=duration_seconds,
        finish_reason=response.finish_reason,
        usage=response.usage,
        provider_request_id=response.provider_request_id,
    )
