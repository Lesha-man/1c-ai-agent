from __future__ import annotations

from dataclasses import dataclass
from typing import Generic, TypeVar

from . import _onec_contract as _impl
from ._onec_contract import (
    DEFAULT_CONTROLS,
    DEFAULT_OPERATION_TIMEOUT_SECONDS,
    MAX_DIAGNOSTICS,
    MAX_DIAGNOSTIC_CODE_CHARS,
    MAX_DIAGNOSTIC_MESSAGE_CHARS,
    MAX_DIAGNOSTIC_RAW_CHARS,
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
    OneCTools,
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

# Keep the public contract owned by tools.onec even though the exact prior implementation
# is retained in a private module so review follow-ups can stay small and auditable.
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
    OneCTools,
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
_DATABASE_UPDATE_SUCCESS_EVIDENCE_KINDS = frozenset({_impl.EvidenceKind.NATIVE_RESULT})

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class TestObservation(_impl.TestObservation):
    """Acceptance-test observation bounded for durable agent context."""

    def __post_init__(self) -> None:
        if len(self.summary) > MAX_TEST_SUMMARY_CHARS:
            raise ValueError("test observation summary exceeds the contract bound")


class OperationResult(_impl.OperationResult[T], Generic[T]):
    """Operation result with authoritative evidence for database updates."""

    def __post_init__(self) -> None:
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
