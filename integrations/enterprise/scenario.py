from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from math import isfinite

from tools.onec import TestScenarioId as ScenarioId

ACCEPTANCE_SCENARIO_SCHEMA_VERSION = 1
_MAX_SCENARIO_STEPS = 32
_MAX_TEXT_CHARS = 512
_MAX_SCENARIO_SECONDS = 600.0


class AcceptanceCapability(StrEnum):
    WEB_CLIENT = "web-client"
    STRUCTURED_STATE = "structured-state"


class AcceptanceEvidence(StrEnum):
    STRUCTURED_STEPS = "structured-steps"
    SCREENSHOT_ON_FAILURE = "screenshot-on-failure"
    BOUNDED_RUNTIME_LOG = "bounded-runtime-log"


class AcceptanceStepKind(StrEnum):
    WEB_CLIENT_READY = "web-client-ready"
    ASSERT_SECTION_PRESENT = "assert-section-present"
    NAVIGATE_SECTION = "navigate-section"
    ASSERT_COMMAND_PRESENT = "assert-command-present"
    OPEN_COMMAND = "open-command"
    CLICK_ELEMENT = "click-element"
    ASSERT_FIELD_USABLE = "assert-field-usable"


_TARGET_REQUIRED = frozenset(
    {
        AcceptanceStepKind.ASSERT_SECTION_PRESENT,
        AcceptanceStepKind.NAVIGATE_SECTION,
        AcceptanceStepKind.ASSERT_COMMAND_PRESENT,
        AcceptanceStepKind.OPEN_COMMAND,
        AcceptanceStepKind.CLICK_ELEMENT,
        AcceptanceStepKind.ASSERT_FIELD_USABLE,
    }
)


@dataclass(frozen=True, slots=True)
class AcceptanceStep:
    step_id: str
    kind: AcceptanceStepKind
    target: str | None = None

    def __post_init__(self) -> None:
        step_id = _bounded_text(self.step_id, "step_id")
        target = None if self.target is None else _bounded_text(self.target, "step target")
        if self.kind in _TARGET_REQUIRED and target is None:
            raise ValueError(f"{self.kind.value} step requires target")
        if self.kind not in _TARGET_REQUIRED and target is not None:
            raise ValueError(f"{self.kind.value} step does not accept target")
        object.__setattr__(self, "step_id", step_id)
        object.__setattr__(self, "target", target)


@dataclass(frozen=True, slots=True)
class AcceptanceScenario:
    scenario_id: ScenarioId
    name: str
    steps: tuple[AcceptanceStep, ...]
    timeout_seconds: float = 120.0
    preconditions: tuple[str, ...] = ()
    required_capabilities: tuple[AcceptanceCapability, ...] = (AcceptanceCapability.WEB_CLIENT,)
    expected_evidence: tuple[AcceptanceEvidence, ...] = (AcceptanceEvidence.STRUCTURED_STEPS,)
    schema_version: int = ACCEPTANCE_SCENARIO_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != ACCEPTANCE_SCENARIO_SCHEMA_VERSION:
            raise ValueError("unsupported acceptance scenario schema version")
        name = _bounded_text(self.name, "scenario name")
        if not self.steps or len(self.steps) > _MAX_SCENARIO_STEPS:
            raise ValueError("acceptance scenario steps must be within the bounded size")
        step_ids = tuple(item.step_id for item in self.steps)
        if len(step_ids) != len(set(step_ids)):
            raise ValueError("acceptance scenario step IDs must be unique")
        timeout = float(self.timeout_seconds)
        if not isfinite(timeout) or timeout <= 0 or timeout > _MAX_SCENARIO_SECONDS:
            raise ValueError("acceptance scenario timeout_seconds is outside the supported bound")
        preconditions = tuple(
            _bounded_text(item, "scenario precondition") for item in self.preconditions
        )
        _require_unique(preconditions, "scenario preconditions")
        if not self.required_capabilities:
            raise ValueError("required_capabilities must be a non-empty tuple")
        _require_unique(
            tuple(item.value for item in self.required_capabilities),
            "required_capabilities",
        )
        if not self.expected_evidence:
            raise ValueError("expected_evidence must be a non-empty tuple")
        _require_unique(tuple(item.value for item in self.expected_evidence), "expected_evidence")
        if AcceptanceEvidence.STRUCTURED_STEPS not in self.expected_evidence:
            raise ValueError("acceptance scenario requires structured step evidence")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "timeout_seconds", timeout)
        object.__setattr__(self, "preconditions", preconditions)


def _bounded_text(value: str, label: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError(f"{label} must not be empty")
    if len(text) > _MAX_TEXT_CHARS:
        raise ValueError(f"{label} exceeds the contract bound")
    if "\x00" in text:
        raise ValueError(f"{label} contains NUL")
    return text


def _require_unique(values: tuple[str, ...], label: str) -> None:
    if len(values) != len(set(values)):
        raise ValueError(f"{label} must not contain duplicates")


__all__ = [
    "ACCEPTANCE_SCENARIO_SCHEMA_VERSION",
    "AcceptanceCapability",
    "AcceptanceEvidence",
    "AcceptanceScenario",
    "AcceptanceStep",
    "AcceptanceStepKind",
]
