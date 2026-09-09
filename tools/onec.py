from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Generic, Protocol, TypeVar

from . import _onec_contract as _impl
from ._onec_contract import (
    DEFAULT_CONTROLS,
    DEFAULT_OPERATION_TIMEOUT_SECONDS,
    MAX_DIAGNOSTIC_CODE_CHARS,
    MAX_DIAGNOSTIC_MESSAGE_CHARS,
    MAX_DIAGNOSTIC_RAW_CHARS,
    MAX_DIAGNOSTICS,
    MAX_FAILURE_MESSAGE_CHARS,
    CancellationToken,
    Capability,
    CapabilityManifest,
    CapabilityName,
    CapabilityUnavailableError,
    ConfigurationTarget,
    Diagnostic,
    EvidenceKind,
    EvidenceRef,
    FailureKind,
    MutationEffect,
    MutationState,
    OperationControls,
    OperationFailure,
    OperationScope,
    OperationStatus,
    ResourceKind,
    ResourceRef,
    Retryability,
    ScopeKind,
    SearchMatch,
    SourcePath,
    TestScenarioId,
    TextSnapshot,
)

__all__ = [
    "DEFAULT_CONTROLS",
    "DEFAULT_OPERATION_TIMEOUT_SECONDS",
    "MAX_DIAGNOSTICS",
    "MAX_DIAGNOSTIC_CODE_CHARS",
    "MAX_DIAGNOSTIC_MESSAGE_CHARS",
    "MAX_DIAGNOSTIC_RAW_CHARS",
    "MAX_FAILURE_MESSAGE_CHARS",
    "MAX_TEST_OBSERVED_VALUE_CHARS",
    "MAX_TEST_STEPS",
    "MAX_TEST_STEP_ID_CHARS",
    "MAX_TEST_STEP_SUMMARY_CHARS",
    "MAX_TEST_SUMMARY_CHARS",
    "CancellationToken",
    "Capability",
    "CapabilityManifest",
    "CapabilityName",
    "CapabilityUnavailableError",
    "ConfigurationTarget",
    "Diagnostic",
    "EvidenceKind",
    "EvidenceRef",
    "FailureKind",
    "MutationEffect",
    "MutationState",
    "OneCTools",
    "OperationControls",
    "OperationFailure",
    "OperationResult",
    "OperationScope",
    "OperationStatus",
    "ResourceKind",
    "ResourceRef",
    "Retryability",
    "ScopeKind",
    "SearchMatch",
    "SourcePath",
    "TestObservation",
    "TestScenarioId",
    "TestStepObservation",
    "TextSnapshot",
]

# Keep aliased public contract types owned by tools.onec in diagnostics and reprs.
for _value in (
    CancellationToken,
    Capability,
    CapabilityManifest,
    CapabilityName,
    CapabilityUnavailableError,
    ConfigurationTarget,
    Diagnostic,
    EvidenceKind,
    EvidenceRef,
    FailureKind,
    MutationEffect,
    MutationState,
    OperationControls,
    OperationFailure,
    OperationScope,
    OperationStatus,
    ResourceKind,
    ResourceRef,
    Retryability,
    ScopeKind,
    SearchMatch,
    SourcePath,
    TestScenarioId,
    TextSnapshot,
):
    _value.__module__ = __name__

_INTRINSIC_CAPABILITY_EFFECT: dict[CapabilityName, MutationEffect] = (
    _impl._INTRINSIC_CAPABILITY_EFFECT
)
_READ_ONLY_CAPABILITIES: frozenset[CapabilityName] = _impl._READ_ONLY_CAPABILITIES
MAX_TEST_SUMMARY_CHARS = 2048
MAX_TEST_STEP_SUMMARY_CHARS = 2048
MAX_TEST_STEP_ID_CHARS = 128
MAX_TEST_OBSERVED_VALUE_CHARS = 1024
MAX_TEST_STEPS = 32
_DATABASE_UPDATE_SUCCESS_EVIDENCE_KINDS = frozenset({EvidenceKind.NATIVE_RESULT})
_PARTIAL_TEST_OBSERVATION_STATUSES = frozenset(
    {
        OperationStatus.FAILED,
        OperationStatus.CANCELLED,
        OperationStatus.UNKNOWN,
    }
)
_PARTIAL_TEST_OBSERVATION_FAILURE_KINDS = frozenset(
    {
        FailureKind.ACCEPTANCE_TEST,
        FailureKind.TIMEOUT,
        FailureKind.TOOL_STARTUP,
        FailureKind.INTERNAL,
        FailureKind.CANCELLED,
        FailureKind.UNKNOWN_STATE,
    }
)

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class TestStepObservation:
    """Bounded semantic observation produced by one acceptance-test step."""

    step_id: str
    passed: bool
    summary: str
    observed_value: str | None = None

    def __post_init__(self) -> None:
        step_id = self.step_id.strip()
        summary = self.summary.strip()
        if (
            not step_id
            or len(step_id) > MAX_TEST_STEP_ID_CHARS
            or any(character.isspace() for character in step_id)
            or "\x00" in step_id
        ):
            raise ValueError("test step observation requires a bounded safe step_id")
        if not isinstance(self.passed, bool):
            raise TypeError("test step observation passed must be boolean")
        if not summary or len(summary) > MAX_TEST_STEP_SUMMARY_CHARS:
            raise ValueError("test step observation summary exceeds the contract bound")
        observed = self.observed_value
        if observed is not None:
            if not isinstance(observed, str):
                raise TypeError("test step observed_value must be a string or null")
            if "\x00" in observed or len(observed) > MAX_TEST_OBSERVED_VALUE_CHARS:
                raise ValueError("test step observed_value exceeds the contract bound")
        object.__setattr__(self, "step_id", step_id)
        object.__setattr__(self, "summary", summary)


@dataclass(frozen=True, slots=True)
class TestObservation(_impl.TestObservation):
    """Acceptance-test observation bounded for durable agent context."""

    steps: tuple[TestStepObservation, ...] = ()

    def __post_init__(self) -> None:
        if len(self.summary) > MAX_TEST_SUMMARY_CHARS:
            raise ValueError("test observation summary exceeds the contract bound")
        if not isinstance(self.steps, tuple) or any(
            not isinstance(item, TestStepObservation) for item in self.steps
        ):
            raise TypeError("test observation steps must be TestStepObservation values")
        if len(self.steps) > MAX_TEST_STEPS:
            raise ValueError("test observation contains too many structured steps")
        step_ids = tuple(item.step_id for item in self.steps)
        if len(step_ids) != len(set(step_ids)):
            raise ValueError("test observation step IDs must be unique")
        if self.passed and any(not item.passed for item in self.steps):
            raise ValueError("passing test observation cannot contain a failed structured step")


class OperationResult(_impl.OperationResult[T], Generic[T]):
    """Public operation result with bounded run-test observations and native evidence rules."""

    def __post_init__(self) -> None:
        partial_test_observation = (
            self.status in _PARTIAL_TEST_OBSERVATION_STATUSES
            and self.operation is CapabilityName.RUN_TEST
            and isinstance(self.value, TestObservation)
            and not self.value.passed
            and bool(self.value.steps)
            and self.failure is not None
            and self.failure.kind in _PARTIAL_TEST_OBSERVATION_FAILURE_KINDS
        )
        if partial_test_observation:
            _impl.OperationResult(
                operation=self.operation,
                status=self.status,
                duration_seconds=self.duration_seconds,
                scope=self.scope,
                value=None,
                affected_resources=self.affected_resources,
                evidence=self.evidence,
                diagnostics=self.diagnostics,
                failure=self.failure,
            )
        else:
            super().__post_init__()
        if (
            self.status is OperationStatus.SUCCEEDED
            and self.operation is CapabilityName.UPDATE_DATABASE
            and not any(
                item.kind in _DATABASE_UPDATE_SUCCESS_EVIDENCE_KINDS for item in self.evidence
            )
        ):
            raise ValueError(
                "successful update_database requires authoritative native-result evidence"
            )


class OneCTools(Protocol):
    """Stable semantic 1C capabilities exposed to the product-agent layer."""

    def capabilities(self) -> CapabilityManifest: ...

    async def search_code(
        self, query: str, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[tuple[SearchMatch, ...]]: ...

    async def read_text(
        self, path: SourcePath, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[TextSnapshot]: ...

    async def write_text(
        self,
        path: SourcePath,
        content: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]: ...

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]: ...

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]: ...

    async def check_configuration(
        self, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[None]: ...

    async def update_database(
        self, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[None]: ...

    async def run_test(
        self,
        scenario: TestScenarioId,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TestObservation]: ...
