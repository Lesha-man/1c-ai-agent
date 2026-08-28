from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from typing import Protocol

from tools.onec import Diagnostic, EvidenceRef, MutationState, OperationControls

from .scenario import AcceptanceScenario

_MAX_BACKEND_SUMMARY_CHARS = 2048
_MAX_STEP_SUMMARY_CHARS = 2048
_MAX_OBSERVED_VALUE_CHARS = 1024


class EnterpriseOutcome(StrEnum):
    PASSED = "passed"
    ASSERTION_FAILED = "assertion-failed"
    APPLICATION_ERROR = "application-error"
    BROWSER_ERROR = "browser-error"
    PUBLICATION_ERROR = "publication-error"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    PROTOCOL_ERROR = "protocol-error"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class EnterpriseStepResult:
    step_id: str
    passed: bool
    summary: str
    observed_value: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.step_id, str):
            raise TypeError("enterprise step ID must be a string")
        if not isinstance(self.summary, str):
            raise TypeError("enterprise step summary must be a string")
        step_id = self.step_id.strip()
        summary = self.summary.strip()
        if not step_id or any(char.isspace() for char in step_id) or "\x00" in step_id:
            raise ValueError("enterprise step result requires a safe step ID")
        if not isinstance(self.passed, bool):
            raise TypeError("enterprise step passed must be boolean")
        if not summary or len(summary) > _MAX_STEP_SUMMARY_CHARS:
            raise ValueError("enterprise step summary is outside its bound")
        observed = self.observed_value
        if observed is not None:
            if not isinstance(observed, str):
                raise TypeError("enterprise observed value must be a string or null")
            if "\x00" in observed or len(observed) > _MAX_OBSERVED_VALUE_CHARS:
                raise ValueError("enterprise observed value is outside its bound")
        object.__setattr__(self, "step_id", step_id)
        object.__setattr__(self, "summary", summary)


@dataclass(frozen=True, slots=True)
class EnterpriseBackendResult:
    outcome: EnterpriseOutcome
    duration_seconds: float
    summary: str
    steps: tuple[EnterpriseStepResult, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()
    mutation_state: MutationState = MutationState.NOT_MUTATED
    execution_started: bool = False
    cleanup_confirmed: bool = True
    diagnostics: tuple[Diagnostic, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.outcome, EnterpriseOutcome):
            raise TypeError("enterprise outcome must be EnterpriseOutcome")
        if not isfinite(self.duration_seconds) or self.duration_seconds < 0:
            raise ValueError("enterprise duration must be finite and non-negative")
        summary = self.summary.strip()
        if not summary or len(summary) > _MAX_BACKEND_SUMMARY_CHARS:
            raise ValueError("enterprise summary is outside its bound")
        if not isinstance(self.steps, tuple) or any(
            not isinstance(item, EnterpriseStepResult) for item in self.steps
        ):
            raise TypeError("enterprise steps must be EnterpriseStepResult values")
        if not isinstance(self.evidence, tuple) or any(
            not isinstance(item, EvidenceRef) for item in self.evidence
        ):
            raise TypeError("enterprise evidence must be EvidenceRef values")
        if not isinstance(self.mutation_state, MutationState):
            raise TypeError("enterprise mutation_state must be MutationState")
        if not isinstance(self.execution_started, bool):
            raise TypeError("enterprise execution_started must be boolean")
        if not isinstance(self.cleanup_confirmed, bool):
            raise TypeError("enterprise cleanup_confirmed must be boolean")
        if not isinstance(self.diagnostics, tuple) or any(
            not isinstance(item, Diagnostic) for item in self.diagnostics
        ):
            raise TypeError("enterprise diagnostics must be Diagnostic values")
        if not self.execution_started and self.mutation_state is not MutationState.NOT_MUTATED:
            raise ValueError("unstarted enterprise execution cannot report mutation")
        object.__setattr__(self, "summary", summary)


class EnterpriseBackend(Protocol):
    def availability_reason(self) -> str | None: ...

    async def run(
        self,
        scenario: AcceptanceScenario,
        controls: OperationControls,
    ) -> EnterpriseBackendResult: ...

    async def close(self) -> None: ...
