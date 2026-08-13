from __future__ import annotations

from agent.state import (
    MAX_TOOL_DIAGNOSTIC_CHARS,
    TASK_STATE_SCHEMA_VERSION,
    AcceptanceCriterion,
    AttemptRecord,
    AttemptStatus,
    Blocker,
    BlockerKind,
    CriterionResult,
    CriterionVerification,
    EvidenceKind,
    EvidenceRef,
    MutationResolution,
    MutationState,
    PlanRevision,
    TaskFailure,
    TaskFailureKind,
    TaskState,
    TaskStateError,
    TaskStatus,
    ToolOutcome,
    ToolOutcomeStatus,
    VerificationKind,
)
from tools.onec import CapabilityName, FailureKind, Retryability

T0 = "2026-08-12T17:00:00+00:00"
T1 = "2026-08-12T17:01:00+00:00"
T2 = "2026-08-12T17:02:00+00:00"
T3 = "2026-08-12T17:03:00+00:00"
T4 = "2026-08-12T17:04:00+00:00"
T5 = "2026-08-12T17:05:00+00:00"
T6 = "2026-08-12T17:06:00+00:00"


def _criterion(
    criterion_id: str = "criterion-1",
    *,
    revision: int = 1,
    required: bool = True,
) -> AcceptanceCriterion:
    return AcceptanceCriterion(
        criterion_id=criterion_id,
        revision=revision,
        requirement=f"Observable requirement for {criterion_id} revision {revision}",
        verification_kind=VerificationKind.ENTERPRISE,
        required=required,
    )


def _acceptance_evidence(
    evidence_id: str = "acceptance-1",
    *,
    criterion_id: str = "criterion-1",
    criterion_revision: int = 1,
    authoritative: bool = True,
    recorded_at: str = T3,
    verification_kind: VerificationKind = VerificationKind.ENTERPRISE,
) -> EvidenceRef:
    return EvidenceRef(
        evidence_id=evidence_id,
        kind=EvidenceKind.ACCEPTANCE,
        source="enterprise-scenario",
        recorded_at=recorded_at,
        summary="Authoritative behavioral assertion",
        artifact_ref=f"artifacts/{evidence_id}.json",
        criterion_id=criterion_id,
        criterion_revision=criterion_revision,
        verification_kind=verification_kind,
        authoritative=authoritative,
    )


def _implementation_evidence(
    evidence_id: str = "implementation-1",
    *,
    recorded_at: str = T2,
    attempt_id: str | None = None,
    operation_id: str | None = None,
) -> EvidenceRef:
    return EvidenceRef(
        evidence_id=evidence_id,
        kind=EvidenceKind.IMPLEMENTATION,
        source="tool-operation",
        recorded_at=recorded_at,
        summary="Implementation operation evidence",
        artifact_ref=f"artifacts/{evidence_id}.json",
        attempt_id=attempt_id,
        operation_id=operation_id,
    )


def _planned_state(*, max_attempts: int = 3) -> TaskState:
    state = TaskState.create(
        task_id="task-1",
        goal="Исправить проверяемое поведение",
        created_at=T0,
        acceptance_criteria=(_criterion(),),
        max_attempts=max_attempts,
    )
    state = state.add_plan_revision(
        PlanRevision(
            revision=1,
            plan_id="plan-1",
            created_at=T0,
            summary="Change only the discovered module",
        ),
        updated_at=T0,
    )
    return state.transition(TaskStatus.PLANNING, updated_at=T0)


def _executing_state(*, max_attempts: int = 3) -> TaskState:
    return _planned_state(max_attempts=max_attempts).transition(
        TaskStatus.EXECUTING,
        updated_at=T1,
    )


def _task_failure() -> TaskFailure:
    return TaskFailure(
        kind=TaskFailureKind.PLANNING,
        summary="No safe plan can satisfy the requested contract",
        retryability=Retryability.NEVER,
    )


def _successful_mutation(
    operation_id: str,
    *,
    recorded_at: str,
    evidence_id: str,
) -> ToolOutcome:
    return ToolOutcome(
        operation_id=operation_id,
        capability=CapabilityName.WRITE_TEXT,
        status=ToolOutcomeStatus.SUCCEEDED,
        mutation_state=MutationState.KNOWN_SUCCEEDED,
        recorded_at=recorded_at,
        evidence_ids=(evidence_id,),
    )


def _unknown_mutation(
    operation_id: str,
    *,
    recorded_at: str,
    evidence_id: str,
) -> ToolOutcome:
    return ToolOutcome(
        operation_id=operation_id,
        capability=CapabilityName.LOAD_CHANGES,
        status=ToolOutcomeStatus.UNKNOWN,
        mutation_state=MutationState.UNKNOWN,
        recorded_at=recorded_at,
        evidence_ids=(evidence_id,),
        failure_kind=FailureKind.UNKNOWN_STATE,
        retryability=Retryability.AFTER_RECONCILIATION,
        diagnostic="load outcome is unknown after timeout",
    )


def _pass_current_criterion(
    state: TaskState,
    evidence: EvidenceRef,
    *,
    updated_at: str,
) -> TaskState:
    state = state.add_evidence(evidence, updated_at=updated_at)
    return state.set_criterion_result(
        evidence.criterion_id or "criterion-1",
        CriterionResult.PASSED,
        evidence_ids=(evidence.evidence_id,),
        updated_at=updated_at,
    )


__all__ = [
    "MAX_TOOL_DIAGNOSTIC_CHARS",
    "T0",
    "T1",
    "T2",
    "T3",
    "T4",
    "T5",
    "T6",
    "TASK_STATE_SCHEMA_VERSION",
    "AcceptanceCriterion",
    "AttemptRecord",
    "AttemptStatus",
    "Blocker",
    "BlockerKind",
    "CapabilityName",
    "CriterionResult",
    "CriterionVerification",
    "EvidenceKind",
    "EvidenceRef",
    "FailureKind",
    "MutationResolution",
    "MutationState",
    "PlanRevision",
    "Retryability",
    "TaskFailure",
    "TaskFailureKind",
    "TaskState",
    "TaskStateError",
    "TaskStatus",
    "ToolOutcome",
    "ToolOutcomeStatus",
    "VerificationKind",
    "_acceptance_evidence",
    "_criterion",
    "_executing_state",
    "_implementation_evidence",
    "_pass_current_criterion",
    "_planned_state",
    "_successful_mutation",
    "_task_failure",
    "_unknown_mutation",
]
