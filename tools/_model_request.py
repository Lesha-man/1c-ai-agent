from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from ._model_base import (
    MAX_DESCRIPTION_CHARS,
    MAX_MODEL_JSON_CHARS,
    MODEL_GATEWAY_SCHEMA_VERSION,
    ModelContractError,
    ModelFailureKind,
    _require_enum,
    _require_identifier,
    _require_positive_int,
    _require_positive_number,
    _require_text,
)
from ._model_json import (
    JsonSchema,
    JsonSchemaExpansionError,
    JsonType,
    _canonical_json,
)
from .onec import CapabilityName, MutationEffect


@dataclass(frozen=True, slots=True, init=False)
class ToolSchema:
    name: CapabilityName
    description: str
    arguments: JsonSchema
    mutation_effect: MutationEffect

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        raise TypeError("ToolSchema values must be created by semantic_tool_schemas()")

    @classmethod
    def _validated(
        cls,
        *,
        name: CapabilityName,
        description: str,
        arguments: JsonSchema,
        mutation_effect: MutationEffect,
    ) -> ToolSchema:
        instance = object.__new__(cls)
        object.__setattr__(instance, "name", name)
        object.__setattr__(instance, "description", description)
        object.__setattr__(instance, "arguments", arguments)
        object.__setattr__(instance, "mutation_effect", mutation_effect)
        instance._validate()
        return instance

    def _validate(self) -> None:
        _require_enum(self.name, CapabilityName, "tool name")
        _require_text(self.description, "tool description", MAX_DESCRIPTION_CHARS)
        if not isinstance(self.arguments, JsonSchema):
            raise TypeError("tool arguments must be a JsonSchema")
        if self.arguments.type is not JsonType.OBJECT:
            raise ValueError("tool argument schema root must be an object")
        _require_enum(self.mutation_effect, MutationEffect, "tool mutation_effect")

    def to_dict(
        self,
        *,
        max_expansion_chars: int = MAX_MODEL_JSON_CHARS,
    ) -> dict[str, object]:
        return {
            "name": self.name.value,
            "description": self.description,
            "arguments": self.arguments.to_json_schema(max_expansion_chars=max_expansion_chars),
            "mutation_effect": self.mutation_effect.value,
        }


class ContextSegmentKind(StrEnum):
    SYSTEM_POLICY = "system-policy"
    SELECTED_SKILL = "selected-skill"
    TASK_STATE = "task-state"
    TOOL_EVIDENCE = "tool-evidence"
    USER_GOAL = "user-goal"


@dataclass(frozen=True, slots=True)
class ContextSegment:
    segment_id: str
    kind: ContextSegmentKind
    content: str
    provenance: str | None = None
    cache_stable: bool = False

    def __post_init__(self) -> None:
        _require_identifier(self.segment_id, "context segment id")
        _require_enum(self.kind, ContextSegmentKind, "context segment kind")
        _require_text(self.content, "context segment content", 1_000_000)
        if self.provenance is not None:
            _require_text(self.provenance, "context segment provenance", 2048)
        if not isinstance(self.cache_stable, bool):
            raise TypeError("context segment cache_stable must be a boolean")


@dataclass(frozen=True, slots=True)
class ContextBudget:
    max_total_chars: int = 65_536
    max_segment_chars: int = 32_768
    max_segments: int = 32
    max_tools: int = 16
    max_tool_schema_chars: int = 65_536
    max_output_schema_chars: int = 32_768
    max_structured_output_chars: int = 32_768
    max_tool_argument_chars: int = 32_768
    max_tool_calls: int = 16

    def __post_init__(self) -> None:
        for name, value in (
            ("max_total_chars", self.max_total_chars),
            ("max_segment_chars", self.max_segment_chars),
            ("max_segments", self.max_segments),
            ("max_tools", self.max_tools),
            ("max_tool_schema_chars", self.max_tool_schema_chars),
            ("max_output_schema_chars", self.max_output_schema_chars),
            ("max_structured_output_chars", self.max_structured_output_chars),
            ("max_tool_argument_chars", self.max_tool_argument_chars),
            ("max_tool_calls", self.max_tool_calls),
        ):
            _require_positive_int(value, name)
        for name, value in (
            ("max_tool_schema_chars", self.max_tool_schema_chars),
            ("max_output_schema_chars", self.max_output_schema_chars),
            ("max_structured_output_chars", self.max_structured_output_chars),
            ("max_tool_argument_chars", self.max_tool_argument_chars),
        ):
            if value > MAX_MODEL_JSON_CHARS:
                raise ValueError(f"{name} exceeds the hard model JSON bound")


@dataclass(frozen=True, slots=True)
class ModelRequest:
    request_id: str
    segments: tuple[ContextSegment, ...]
    tools: tuple[ToolSchema, ...] = ()
    output_schema: JsonSchema | None = None
    budget: ContextBudget = ContextBudget()
    schema_version: int = MODEL_GATEWAY_SCHEMA_VERSION

    def __post_init__(self) -> None:
        _require_positive_int(self.schema_version, "model request schema_version")
        if self.schema_version != MODEL_GATEWAY_SCHEMA_VERSION:
            raise ModelContractError(
                ModelFailureKind.CONFIGURATION,
                f"unsupported model request schema version: {self.schema_version}",
            )
        _require_identifier(self.request_id, "model request id")
        if not isinstance(self.segments, tuple) or any(
            not isinstance(item, ContextSegment) for item in self.segments
        ):
            raise TypeError("model request segments must be a tuple of ContextSegment values")
        if not isinstance(self.tools, tuple) or any(
            not isinstance(item, ToolSchema) for item in self.tools
        ):
            raise TypeError("model request tools must be a tuple of ToolSchema values")
        if self.output_schema is not None and not isinstance(self.output_schema, JsonSchema):
            raise TypeError("model request output_schema must be a JsonSchema")
        if not isinstance(self.budget, ContextBudget):
            raise TypeError("model request budget must be a ContextBudget")

        segment_ids = tuple(item.segment_id for item in self.segments)
        if len(segment_ids) != len(set(segment_ids)):
            raise ModelContractError(
                ModelFailureKind.CONFIGURATION,
                "model request contains duplicate context segment IDs",
            )
        if len(self.segments) > self.budget.max_segments:
            raise ModelContractError(ModelFailureKind.CONTEXT_LIMIT, "too many context segments")
        user_goals = sum(item.kind is ContextSegmentKind.USER_GOAL for item in self.segments)
        if user_goals != 1:
            raise ModelContractError(
                ModelFailureKind.CONFIGURATION,
                "model request requires exactly one user-goal segment",
            )
        for singleton in (ContextSegmentKind.SYSTEM_POLICY, ContextSegmentKind.TASK_STATE):
            if sum(item.kind is singleton for item in self.segments) > 1:
                raise ModelContractError(
                    ModelFailureKind.CONFIGURATION,
                    f"model request allows at most one {singleton.value} segment",
                )
        for segment in self.segments:
            segment_chars = len(segment.content) + len(segment.provenance or "")
            if segment_chars > self.budget.max_segment_chars:
                raise ModelContractError(
                    ModelFailureKind.CONTEXT_LIMIT,
                    f"context segment {segment.segment_id!r} exceeds the per-segment budget",
                )
        context_chars = sum(
            len(item.content) + len(item.provenance or "") for item in self.segments
        )
        if context_chars > self.budget.max_total_chars:
            raise ModelContractError(
                ModelFailureKind.CONTEXT_LIMIT,
                "model request context exceeds the total context budget",
            )
        if not self.tools and self.output_schema is None:
            raise ModelContractError(
                ModelFailureKind.CONFIGURATION,
                "model request requires at least one tool or a structured output schema",
            )

        names = tuple(item.name for item in self.tools)
        if len(names) != len(set(names)):
            raise ModelContractError(
                ModelFailureKind.CONFIGURATION,
                "model request contains duplicate tool schemas",
            )
        if len(self.tools) > self.budget.max_tools:
            raise ModelContractError(ModelFailureKind.CONTEXT_LIMIT, "too many model tools")

        tool_schema_chars = 0
        total_schema_room = self.budget.max_total_chars - context_chars
        for tool in self.tools:
            tool_room = self.budget.max_tool_schema_chars - tool_schema_chars
            total_room = total_schema_room - tool_schema_chars
            remaining = min(tool_room, total_room)
            if remaining <= 0:
                _raise_schema_budget(tool_room=tool_room, total_room=total_room)
            try:
                payload = tool.to_dict(max_expansion_chars=remaining)
            except JsonSchemaExpansionError as exc:
                if total_room <= tool_room:
                    raise ModelContractError(
                        ModelFailureKind.CONTEXT_LIMIT,
                        "model request context and schemas exceed the total input budget",
                    ) from exc
                raise ModelContractError(
                    ModelFailureKind.CONTEXT_LIMIT,
                    "model tool schema expansion exceeds its context budget",
                ) from exc
            tool_schema_chars += len(_canonical_json(payload))
            if tool_schema_chars > self.budget.max_tool_schema_chars:
                raise ModelContractError(
                    ModelFailureKind.CONTEXT_LIMIT,
                    "model tool schemas exceed their context budget",
                )
            if tool_schema_chars > total_schema_room:
                raise ModelContractError(
                    ModelFailureKind.CONTEXT_LIMIT,
                    "model request context and schemas exceed the total input budget",
                )

        output_schema_chars = 0
        if self.output_schema is not None:
            per_output_room = self.budget.max_output_schema_chars
            total_output_room = total_schema_room - tool_schema_chars
            output_room = min(per_output_room, total_output_room)
            if output_room <= 0:
                if total_output_room <= per_output_room:
                    raise ModelContractError(
                        ModelFailureKind.CONTEXT_LIMIT,
                        "model request context and schemas exceed the total input budget",
                    )
                raise ModelContractError(
                    ModelFailureKind.CONTEXT_LIMIT,
                    "structured output schema exceeds its context budget",
                )
            try:
                output_payload = self.output_schema.to_json_schema(max_expansion_chars=output_room)
            except JsonSchemaExpansionError as exc:
                if total_output_room <= per_output_room:
                    raise ModelContractError(
                        ModelFailureKind.CONTEXT_LIMIT,
                        "model request context and schemas exceed the total input budget",
                    ) from exc
                raise ModelContractError(
                    ModelFailureKind.CONTEXT_LIMIT,
                    "structured output schema expansion exceeds its context budget",
                ) from exc
            output_schema_chars = len(_canonical_json(output_payload))
            if output_schema_chars > self.budget.max_output_schema_chars:
                raise ModelContractError(
                    ModelFailureKind.CONTEXT_LIMIT,
                    "structured output schema exceeds its context budget",
                )
        if context_chars + tool_schema_chars + output_schema_chars > self.budget.max_total_chars:
            raise ModelContractError(
                ModelFailureKind.CONTEXT_LIMIT,
                "model request context and schemas exceed the total input budget",
            )


@dataclass(frozen=True, slots=True)
class ModelControls:
    timeout_seconds: float | None = 120.0
    deadline: datetime | None = None

    def __post_init__(self) -> None:
        if self.timeout_seconds is None and self.deadline is None:
            raise ValueError("model controls require a timeout or deadline")
        if self.timeout_seconds is not None:
            _require_positive_number(self.timeout_seconds, "timeout_seconds")
        if self.deadline is not None:
            if not isinstance(self.deadline, datetime):
                raise TypeError("deadline must be a datetime")
            if self.deadline.tzinfo is None or self.deadline.utcoffset() is None:
                raise ValueError("deadline must have a defined UTC offset")

    def effective_timeout_seconds(self, *, now: datetime | None = None) -> float:
        if now is not None:
            if not isinstance(now, datetime):
                raise TypeError("now must be a datetime")
            if now.tzinfo is None or now.utcoffset() is None:
                raise ValueError("now must have a defined UTC offset")
        limits: list[float] = []
        if self.timeout_seconds is not None:
            limits.append(float(self.timeout_seconds))
        if self.deadline is not None:
            current = now or datetime.now(UTC)
            limits.append((self.deadline - current).total_seconds())
        return min(limits)


def _raise_schema_budget(*, tool_room: int, total_room: int) -> None:
    if total_room <= tool_room:
        raise ModelContractError(
            ModelFailureKind.CONTEXT_LIMIT,
            "model request context and schemas exceed the total input budget",
        )
    raise ModelContractError(
        ModelFailureKind.CONTEXT_LIMIT,
        "model tool schemas exceed their context budget",
    )


DEFAULT_MODEL_CONTROLS = ModelControls()
