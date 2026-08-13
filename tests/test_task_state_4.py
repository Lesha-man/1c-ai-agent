from __future__ import annotations

import pytest

from tests.task_state_helpers import (
    MAX_TOOL_DIAGNOSTIC_CHARS,
    T0,
    T1,
    T2,
    TASK_STATE_SCHEMA_VERSION,
    AcceptanceCriterion,
    AttemptStatus,
    CapabilityName,
    CriterionResult,
    EvidenceKind,
    EvidenceRef,
    FailureKind,
    MutationState,
    Retryability,
    TaskState,
    TaskStateError,
    TaskStatus,
    ToolOutcome,
    ToolOutcomeStatus,
    VerificationKind,
    _executing_state,
)


def test_failed_tool_outcome_persists_failure_kind_and_retryability() -> None:
    outcome = ToolOutcome(
        operation_id="load-1",
        capability=CapabilityName.LOAD_CHANGES,
        status=ToolOutcomeStatus.FAILED,
        mutation_state=MutationState.KNOWN_FAILED,
        recorded_at=T2,
        failure_kind=FailureKind.LOCK_CONFLICT,
        retryability=Retryability.SAFE,
        diagnostic="database is locked",
    )
    state = _executing_state().start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)
    state = state.finish_attempt(
        attempt_id="a1",
        finished_at=T2,
        status=AttemptStatus.FAILED,
        tool_outcomes=(outcome,),
    )

    restored = TaskState.from_json(state.to_json()).attempts[0].tool_outcomes[0]
    assert restored.failure_kind is FailureKind.LOCK_CONFLICT
    assert restored.retryability is Retryability.SAFE
    assert restored.capability is CapabilityName.LOAD_CHANGES


def test_successful_tool_outcome_cannot_claim_failed_mutation() -> None:
    with pytest.raises(TaskStateError, match="known-failed mutation state"):
        ToolOutcome(
            operation_id="write-1",
            capability=CapabilityName.WRITE_TEXT,
            status=ToolOutcomeStatus.SUCCEEDED,
            mutation_state=MutationState.KNOWN_FAILED,
            recorded_at=T2,
        )


def test_non_success_tool_outcome_requires_structured_failure_classification() -> None:
    with pytest.raises(TaskStateError, match="failure kind and retryability"):
        ToolOutcome(
            operation_id="op",
            capability=CapabilityName.LOAD_CHANGES,
            status=ToolOutcomeStatus.FAILED,
            mutation_state=MutationState.KNOWN_FAILED,
            recorded_at=T2,
            diagnostic="failed",
        )


def test_tool_diagnostic_is_bounded_with_truncation_metadata_and_artifact_reference() -> None:
    full = "x" * (MAX_TOOL_DIAGNOSTIC_CHARS + 100)
    outcome = ToolOutcome.bounded(
        operation_id="op",
        capability=CapabilityName.LOAD_CHANGES,
        status=ToolOutcomeStatus.FAILED,
        mutation_state=MutationState.KNOWN_FAILED,
        recorded_at=T2,
        evidence_ids=("full-diagnostic",),
        failure_kind=FailureKind.LOAD,
        retryability=Retryability.UNKNOWN,
        diagnostic=full,
    )
    assert len(outcome.diagnostic or "") == MAX_TOOL_DIAGNOSTIC_CHARS
    assert outcome.diagnostic_truncated

    with pytest.raises(TaskStateError, match="referenced full diagnostic evidence"):
        ToolOutcome.bounded(
            operation_id="op2",
            capability=CapabilityName.LOAD_CHANGES,
            status=ToolOutcomeStatus.FAILED,
            mutation_state=MutationState.KNOWN_FAILED,
            recorded_at=T2,
            failure_kind=FailureKind.LOAD,
            retryability=Retryability.UNKNOWN,
            diagnostic=full,
        )


def test_malformed_state_shapes_versions_and_timestamps_are_rejected() -> None:
    state = TaskState.create(task_id="task-1", goal="Goal", created_at=T0)
    data = state.to_dict()
    data["schema_version"] = TASK_STATE_SCHEMA_VERSION + 1
    with pytest.raises(TaskStateError, match="unsupported task state schema version"):
        TaskState.from_dict(data)

    data = state.to_dict()
    data["unexpected"] = True
    with pytest.raises(TaskStateError, match="unexpected shape"):
        TaskState.from_dict(data)

    with pytest.raises(TaskStateError, match="timezone"):
        TaskState.create(task_id="task-1", goal="Goal", created_at="2026-08-12T17:00:00")
    with pytest.raises(TaskStateError, match="valid JSON"):
        TaskState.from_json("{not-json")


def test_illegal_lifecycle_transition_is_rejected() -> None:
    state = TaskState.create(task_id="task-1", goal="Goal", created_at=T0)
    with pytest.raises(TaskStateError, match="illegal task transition"):
        state.transition(TaskStatus.COMPLETED, updated_at=T1)


def test_interrupted_in_progress_attempt_round_trips_for_resume() -> None:
    state = _executing_state().start_attempt(
        attempt_id="a1",
        plan_revision=1,
        started_at=T1,
        intended_scope=("Document.Order.ObjectModule",),
    )
    restored = TaskState.from_json(state.to_json())
    assert restored.current_attempt is not None
    assert restored.current_attempt.attempt_id == "a1"
    assert restored.status is TaskStatus.EXECUTING


@pytest.mark.parametrize(
    ("payload_update", "message"),
    [
        ({"schema_version": 999}, "unsupported task state schema version"),
        ({"max_attempts": "three"}, "max_attempts must be an integer"),
        ({"status": "invented"}, "status has unsupported value"),
    ],
)
def test_malformed_persisted_fields_fail_predictably(
    payload_update: dict[str, object],
    message: str,
) -> None:
    payload = TaskState.create(task_id="task-1", goal="Goal", created_at=T0).to_dict()
    payload.update(payload_update)
    with pytest.raises(TaskStateError, match=message):
        TaskState.from_dict(payload)


@pytest.mark.parametrize("payload", ["{", "[]", '"task"'])
def test_invalid_json_or_non_object_root_is_rejected(payload: str) -> None:
    with pytest.raises(TaskStateError):
        TaskState.from_json(payload)


def test_timestamps_must_be_timezone_aware_and_ordered() -> None:
    with pytest.raises(TaskStateError, match="timezone"):
        TaskState.create(
            task_id="task-1",
            goal="Goal",
            created_at="2026-08-12T17:00:00",
        )
    with pytest.raises(TaskStateError, match="updated_at cannot precede created_at"):
        TaskState(
            task_id="task-1",
            goal="Goal",
            created_at=T1,
            updated_at=T0,
        )


def test_acceptance_and_implementation_evidence_types_cannot_be_conflated() -> None:
    with pytest.raises(TaskStateError, match="criterion ID, revision, and verification kind"):
        EvidenceRef(
            evidence_id="acceptance",
            kind=EvidenceKind.ACCEPTANCE,
            source="enterprise",
            recorded_at=T0,
            summary="Result",
        )
    with pytest.raises(TaskStateError, match="implementation evidence"):
        EvidenceRef(
            evidence_id="implementation",
            kind=EvidenceKind.IMPLEMENTATION,
            source="load",
            recorded_at=T0,
            summary="Result",
            criterion_id="criterion-1",
            criterion_revision=1,
        )


def test_non_unknown_criterion_result_requires_provenance() -> None:
    with pytest.raises(TaskStateError, match="require evidence"):
        AcceptanceCriterion(
            criterion_id="criterion-1",
            revision=1,
            requirement="Behavior",
            verification_kind=VerificationKind.SOURCE,
            result=CriterionResult.FAILED,
        )
