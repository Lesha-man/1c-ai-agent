from __future__ import annotations

from dataclasses import dataclass

from tools.onec import FailureKind, Retryability

from ._state_common import (
    MAX_FAILURE_DIAGNOSIS_CHARS,
    MAX_TASK_FAILURE_SUMMARY_CHARS,
    MAX_TOOL_DIAGNOSTIC_CHARS,
    AttemptStatus,
    BlockerKind,
    MutationState,
    TaskFailureKind,
    TaskStateError,
    ToolOutcomeStatus,
    _require_text,
    _require_unique,
    _validate_timestamp,
)
from ._state_evidence import CriterionVerification


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    operation_id: str
    capability: str
    status: ToolOutcomeStatus
    mutation_state: MutationState
    recorded_at: str
    evidence_ids: tuple[str, ...] = ()
    failure_kind: FailureKind | None = None
    retryability: Retryability | None = None
    diagnostic: str | None = None
    diagnostic_truncated: bool = False

    def __post_init__(self) -> None:
        _require_text(self.operation_id, "operation_id")
        _require_text(self.capability, "capability")
        _validate_timestamp(self.recorded_at, "tool outcome recorded_at")
        _require_unique(self.evidence_ids, "tool outcome evidence_ids")
        if self.diagnostic is not None:
            _require_text(
                self.diagnostic,
                "tool outcome diagnostic",
                MAX_TOOL_DIAGNOSTIC_CHARS,
            )
        if self.diagnostic_truncated and self.diagnostic is None:
            raise TaskStateError("truncated tool diagnostic requires a diagnostic excerpt")
        if self.diagnostic_truncated and not self.evidence_ids:
            raise TaskStateError(
                "truncated tool diagnostic requires referenced full diagnostic evidence"
            )
        if self.status is ToolOutcomeStatus.SUCCEEDED:
            if self.failure_kind is not None or self.retryability is not None:
                raise TaskStateError("successful tool outcome cannot carry failure classification")
            if self.mutation_state is MutationState.KNOWN_FAILED:
                raise TaskStateError(
                    "successful tool outcome cannot report known-failed mutation state"
                )
        else:
            if self.failure_kind is None or self.retryability is None:
                raise TaskStateError(
                    "non-success tool outcome requires failure kind and retryability"
                )
            if self.diagnostic is None and not self.evidence_ids:
                raise TaskStateError("non-success tool outcome requires diagnostic evidence")
        if (
            self.status is ToolOutcomeStatus.CANCELLED
            and self.failure_kind is not FailureKind.CANCELLED
        ):
            raise TaskStateError("cancelled tool outcome requires CANCELLED failure kind")
        if self.status is ToolOutcomeStatus.UNKNOWN:
            if self.failure_kind is not FailureKind.UNKNOWN_STATE:
                raise TaskStateError("unknown tool outcome requires UNKNOWN_STATE failure kind")
            if self.mutation_state is not MutationState.UNKNOWN:
                raise TaskStateError("unknown tool outcome requires unknown mutation state")
            if self.retryability is Retryability.SAFE:
                raise TaskStateError("unknown mutation state cannot be safely retried")
        elif self.mutation_state is MutationState.UNKNOWN:
            raise TaskStateError("unknown mutation state requires unknown tool outcome")
        if self.status is ToolOutcomeStatus.FAILED and self.failure_kind in {
            FailureKind.CANCELLED,
            FailureKind.UNKNOWN_STATE,
        }:
            raise TaskStateError("special failure kind requires dedicated tool outcome status")

    @classmethod
    def bounded(
        cls,
        *,
        operation_id: str,
        capability: str,
        status: ToolOutcomeStatus,
        mutation_state: MutationState,
        recorded_at: str,
        evidence_ids: tuple[str, ...] = (),
        failure_kind: FailureKind | None = None,
        retryability: Retryability | None = None,
        diagnostic: str | None = None,
    ) -> ToolOutcome:
        bounded = None if diagnostic is None else diagnostic[:MAX_TOOL_DIAGNOSTIC_CHARS]
        return cls(
            operation_id=operation_id,
            capability=capability,
            status=status,
            mutation_state=mutation_state,
            recorded_at=recorded_at,
            evidence_ids=evidence_ids,
            failure_kind=failure_kind,
            retryability=retryability,
            diagnostic=bounded,
            diagnostic_truncated=diagnostic is not None and len(diagnostic) > len(bounded or ""),
        )


@dataclass(frozen=True, slots=True)
class AttemptRecord:
    attempt_number: int
    attempt_id: str
    plan_revision: int
    started_at: str
    finished_at: str | None
    status: AttemptStatus
    intended_scope: tuple[str, ...] = ()
    changed_resources: tuple[str, ...] = ()
    tool_outcomes: tuple[ToolOutcome, ...] = ()
    diff_evidence_ids: tuple[str, ...] = ()
    verification_results: tuple[CriterionVerification, ...] = ()
    failure_diagnosis: str | None = None

    def __post_init__(self) -> None:
        if self.attempt_number < 1:
            raise TaskStateError("attempt_number must be positive")
        _require_text(self.attempt_id, "attempt_id")
        if self.plan_revision < 1:
            raise TaskStateError("attempt plan_revision must be positive")
        started = _validate_timestamp(self.started_at, "attempt started_at")
        if self.finished_at is None:
            if self.status is not AttemptStatus.IN_PROGRESS:
                raise TaskStateError("unfinished attempt must be in-progress")
        else:
            finished = _validate_timestamp(self.finished_at, "attempt finished_at")
            if finished < started:
                raise TaskStateError("attempt finished_at cannot precede started_at")
            if self.status is AttemptStatus.IN_PROGRESS:
                raise TaskStateError("finished attempt cannot remain in-progress")
        _require_unique(self.intended_scope, "attempt intended_scope")
        _require_unique(self.changed_resources, "attempt changed_resources")
        _require_unique(self.diff_evidence_ids, "attempt diff_evidence_ids")
        operation_ids = tuple(item.operation_id for item in self.tool_outcomes)
        _require_unique(operation_ids, "attempt operation IDs")
        if self.changed_resources and not any(
            item.mutation_state not in {MutationState.NOT_APPLICABLE, MutationState.NOT_RUN}
            for item in self.tool_outcomes
        ):
            raise TaskStateError(
                "changed_resources require a timestamped mutating tool outcome"
            )
        verification_keys = tuple(
            f"{item.criterion_id}@{item.criterion_revision}" for item in self.verification_results
        )
        _require_unique(verification_keys, "attempt verification results")
        if self.failure_diagnosis is not None:
            _require_text(
                self.failure_diagnosis,
                "failure_diagnosis",
                MAX_FAILURE_DIAGNOSIS_CHARS,
            )


@dataclass(frozen=True, slots=True)
class Blocker:
    kind: BlockerKind
    summary: str
    evidence_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.summary, "blocker summary", MAX_TASK_FAILURE_SUMMARY_CHARS)
        _require_unique(self.evidence_ids, "blocker evidence_ids")


@dataclass(frozen=True, slots=True)
class TaskFailure:
    kind: TaskFailureKind
    summary: str
    retryability: Retryability
    evidence_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.summary, "task failure summary", MAX_TASK_FAILURE_SUMMARY_CHARS)
        _require_unique(self.evidence_ids, "task failure evidence_ids")


@dataclass(frozen=True, slots=True)
class MutationResolution:
    resolution_id: str
    attempt_id: str
    operation_id: str
    resolved_state: MutationState
    recorded_at: str
    evidence_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        _require_text(self.resolution_id, "mutation resolution_id")
        _require_text(self.attempt_id, "mutation resolution attempt_id")
        _require_text(self.operation_id, "mutation resolution operation_id")
        if self.resolved_state not in {
            MutationState.KNOWN_SUCCEEDED,
            MutationState.KNOWN_FAILED,
        }:
            raise TaskStateError(
                "mutation resolution must resolve unknown state to known-succeeded/known-failed"
            )
        _validate_timestamp(self.recorded_at, "mutation resolution recorded_at")
        _require_unique(self.evidence_ids, "mutation resolution evidence_ids")
        if not self.evidence_ids:
            raise TaskStateError("mutation resolution requires evidence")
