from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from typing import Protocol, runtime_checkable

from .onec import (
    DEFAULT_CONTROLS,
    OperationControls,
    OperationResult,
    TestObservation,
    TestScenarioId,
)

ACCEPTANCE_SCENARIO_SCHEMA_VERSION = 1
_MAX_NAME_CHARS = 256
_MAX_STEP_ID_CHARS = 128
_MAX_STEP_TEXT_CHARS = 4096
_MAX_PRECONDITIONS = 16
_MAX_PRECONDITION_CHARS = 1024
_MAX_STEPS = 32
_MAX_TIMEOUT_SECONDS = 600.0


class AcceptanceCapability(StrEnum):
    WEB_CLIENT = "web-client"


class AcceptanceEvidence(StrEnum):
    STRUCTURED_STEPS = "structured-steps"
    SCREENSHOT_ON_FAILURE = "screenshot-on-failure"


class AcceptanceMutationMode(StrEnum):
    READ_ONLY = "read-only"
    MAY_COMMIT = "may-commit"


class AcceptanceStepKind(StrEnum):
    WEB_CLIENT_READY = "web-client-ready"
    ASSERT_SECTION_PRESENT = "assert-section-present"
    NAVIGATE_SECTION = "navigate-section"
    NAVIGATE_LINK = "navigate-link"
    OPEN_OBJECT_CREATE_FORM = "open-object-create-form"
    ASSERT_COMMAND_PRESENT = "assert-command-present"
    OPEN_COMMAND = "open-command"
    CLICK_ELEMENT = "click-element"
    SET_FIELD_VALUE = "set-field-value"
    ASSERT_FIELD_USABLE = "assert-field-usable"
    ASSERT_FIELD_VALUE_EQUALS = "assert-field-value-equals"


ACCEPTANCE_ASSERTION_KINDS = frozenset(
    {
        AcceptanceStepKind.ASSERT_SECTION_PRESENT,
        AcceptanceStepKind.ASSERT_COMMAND_PRESENT,
        AcceptanceStepKind.ASSERT_FIELD_USABLE,
        AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
    }
)
ACCEPTANCE_MUTATING_KINDS = frozenset(
    {
        AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM,
        AcceptanceStepKind.OPEN_COMMAND,
        AcceptanceStepKind.SET_FIELD_VALUE,
    }
)


@dataclass(frozen=True, slots=True)
class AcceptanceStep:
    """One repository-owned semantic action/assertion in an acceptance scenario."""

    step_id: str
    kind: AcceptanceStepKind
    target: str | None = None
    expected: str | None = None

    def __post_init__(self) -> None:
        step_id = _text(self.step_id, "step_id", _MAX_STEP_ID_CHARS, allow_space=False)
        if not isinstance(self.kind, AcceptanceStepKind):
            raise TypeError("acceptance step kind must be AcceptanceStepKind")
        target = _optional_text(self.target, "target", _MAX_STEP_TEXT_CHARS)
        needs_target = self.kind is not AcceptanceStepKind.WEB_CLIENT_READY
        if needs_target != (target is not None):
            state = "requires" if needs_target else "does not accept"
            raise ValueError(f"{self.kind.value} {state} target")
        needs_expected = self.kind in {
            AcceptanceStepKind.SET_FIELD_VALUE,
            AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
        }
        if needs_expected:
            if self.expected is None:
                raise ValueError(f"{self.kind.value} requires expected")
            expected = _expected_text(self.expected, "expected", _MAX_STEP_TEXT_CHARS)
        else:
            if self.expected is not None:
                raise ValueError(f"{self.kind.value} does not accept expected")
            expected = None
        object.__setattr__(self, "step_id", step_id)
        object.__setattr__(self, "target", target)
        object.__setattr__(self, "expected", expected)


@dataclass(frozen=True, slots=True)
class AcceptanceScenario:
    """Bounded semantic Enterprise acceptance contract independent of its backend."""

    scenario_id: TestScenarioId
    name: str
    steps: tuple[AcceptanceStep, ...]
    timeout_seconds: float = 120.0
    preconditions: tuple[str, ...] = ()
    required_capabilities: tuple[AcceptanceCapability, ...] = (AcceptanceCapability.WEB_CLIENT,)
    expected_evidence: tuple[AcceptanceEvidence, ...] = (AcceptanceEvidence.STRUCTURED_STEPS,)
    mutation_mode: AcceptanceMutationMode = AcceptanceMutationMode.READ_ONLY
    schema_version: int = ACCEPTANCE_SCENARIO_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.scenario_id, TestScenarioId):
            raise TypeError("scenario_id must be TestScenarioId")
        if isinstance(self.schema_version, bool) or not isinstance(self.schema_version, int):
            raise TypeError("scenario schema_version must be an integer")
        if self.schema_version != ACCEPTANCE_SCENARIO_SCHEMA_VERSION:
            raise ValueError(
                f"unsupported acceptance scenario schema version: {self.schema_version}"
            )
        name = _text(self.name, "scenario name", _MAX_NAME_CHARS)
        if not isinstance(self.steps, tuple) or any(
            not isinstance(step, AcceptanceStep) for step in self.steps
        ):
            raise TypeError("scenario steps must be a tuple of AcceptanceStep values")
        if not self.steps or len(self.steps) > _MAX_STEPS:
            raise ValueError(f"scenario requires 1..{_MAX_STEPS} ordered steps")
        step_ids = tuple(step.step_id for step in self.steps)
        if len(step_ids) != len(set(step_ids)):
            raise ValueError("scenario step IDs must be unique")
        if isinstance(self.timeout_seconds, bool) or not isinstance(
            self.timeout_seconds, (int, float)
        ):
            raise TypeError("scenario timeout_seconds must be a number")
        if (
            not isfinite(float(self.timeout_seconds))
            or self.timeout_seconds <= 0
            or self.timeout_seconds > _MAX_TIMEOUT_SECONDS
        ):
            raise ValueError("scenario timeout_seconds is outside the supported bound")
        if not isinstance(self.preconditions, tuple) or any(
            not isinstance(item, str) for item in self.preconditions
        ):
            raise TypeError("scenario preconditions must be a tuple of strings")
        if len(self.preconditions) > _MAX_PRECONDITIONS:
            raise ValueError("scenario has too many preconditions")
        preconditions = tuple(
            _text(item, "scenario precondition", _MAX_PRECONDITION_CHARS)
            for item in self.preconditions
        )
        _enum_tuple(self.required_capabilities, AcceptanceCapability, "required_capabilities")
        _enum_tuple(self.expected_evidence, AcceptanceEvidence, "expected_evidence")
        if AcceptanceCapability.WEB_CLIENT not in self.required_capabilities:
            raise ValueError("MVP acceptance scenarios require web-client capability")
        if AcceptanceEvidence.STRUCTURED_STEPS not in self.expected_evidence:
            raise ValueError("acceptance scenarios require structured step evidence")
        if not isinstance(self.mutation_mode, AcceptanceMutationMode):
            raise TypeError("scenario mutation_mode must be AcceptanceMutationMode")
        has_mutating_step = any(step.kind in ACCEPTANCE_MUTATING_KINDS for step in self.steps)
        if self.mutation_mode is AcceptanceMutationMode.READ_ONLY and has_mutating_step:
            raise ValueError("mutating acceptance steps require may-commit mutation mode")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "preconditions", preconditions)
        object.__setattr__(self, "timeout_seconds", float(self.timeout_seconds))


@runtime_checkable
class AcceptanceTools(Protocol):
    """Execute an already validated semantic acceptance scenario."""

    async def run_acceptance(
        self,
        scenario: AcceptanceScenario,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TestObservation]: ...


def scenario_registry(scenarios: tuple[AcceptanceScenario, ...]) -> dict[str, AcceptanceScenario]:
    if not isinstance(scenarios, tuple) or any(
        not isinstance(item, AcceptanceScenario) for item in scenarios
    ):
        raise TypeError("scenario registry requires a tuple of AcceptanceScenario values")
    result: dict[str, AcceptanceScenario] = {}
    for scenario in scenarios:
        key = scenario.scenario_id.value
        if key in result:
            raise ValueError(f"duplicate acceptance scenario ID: {key}")
        result[key] = scenario
    return result


def _text(value: str, field: str, max_chars: int, *, allow_space: bool = True) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field} must not be empty")
    if not allow_space and any(char.isspace() for char in normalized):
        raise ValueError(f"{field} must not contain whitespace")
    if "\x00" in normalized or len(normalized) > max_chars:
        raise ValueError(f"{field} is outside its bound")
    return normalized


def _optional_text(value: str | None, field: str, max_chars: int) -> str | None:
    return None if value is None else _text(value, field, max_chars)


def _expected_text(value: str, field: str, max_chars: int) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    if "\x00" in value or len(value) > max_chars:
        raise ValueError(f"{field} is outside its bound")
    return value


def _enum_tuple(values: tuple[object, ...], enum_type: type[StrEnum], field: str) -> None:
    if not isinstance(values, tuple) or not values:
        raise ValueError(f"{field} must be a non-empty tuple")
    if any(not isinstance(value, enum_type) for value in values):
        raise TypeError(f"{field} contains an invalid value")
    if len(values) != len(set(values)):
        raise ValueError(f"{field} must not contain duplicates")


__all__ = [
    "ACCEPTANCE_ASSERTION_KINDS",
    "ACCEPTANCE_MUTATING_KINDS",
    "ACCEPTANCE_SCENARIO_SCHEMA_VERSION",
    "AcceptanceCapability",
    "AcceptanceEvidence",
    "AcceptanceMutationMode",
    "AcceptanceScenario",
    "AcceptanceStep",
    "AcceptanceStepKind",
    "AcceptanceTools",
    "scenario_registry",
]
