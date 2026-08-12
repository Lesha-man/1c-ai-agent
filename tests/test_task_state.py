from __future__ import annotations

import json
from dataclasses import FrozenInstanceError

import pytest

from agent.state import (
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
    MutationState,
    PlanRevision,
    TaskState,
    TaskStateError,
    TaskStatus,
    ToolOutcome,
    ToolOutcomeStatus,
    VerificationKind,
)

T0 = "2026-08-12T17:00:00+00:00"
T1 = "2026-08-12T17:01:00+00:00"
T2 = "2026-08-12T17:02:00+00:00"
T3 = "2026-08-12T17:03:00+00:00"


def _criterion(
    criterion_id: str = "criterion-1",
    *,
    required: bool = True,
) -> AcceptanceCriterion:
    return AcceptanceCriterion(
        criterion_id=criterion_id,
        revision=1,
        requirement=f"Observable requirement for {criterion_id}",
        verification_kind=VerificationKind.ENTERPRISE,
        required=required,
    )


def _acceptance_evidence(
    evidence_id: str = "acceptance-1",
    *,
    criterion_id: str = "criterion-1",
    authoritative: bool = True,
) -> EvidenceRef:
    return EvidenceRef(
        evidence_id=evidence_id,
        kind=EvidenceKind.ACCEPTANCE,
        source="enterprise-scenario",
        recorded_at=T2,
        summary="Authoritative behavioral assertion passed",
        artifact_ref="artifacts/enterprise/result.json",
        criterion_id=criterion_id,
        authoritative=authoritative,
    )


def _implementation_evidence(evidence_id: str = "implementation-1") -> EvidenceRef:
    return EvidenceRef(
        evidence_id=evidence_id,
        kind=EvidenceKind.IMPLEMENTATION,
        source="load",
        recorded_at=T1,
        summary="Source load returned success",
        artifact_ref="artifacts/load/result.json",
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


def test_round_trip_preserves_full_task_history_and_is_deterministic() -> None:
    state = _executing_state()
    implementation = _implementation_evidence()
    acceptance = _acceptance_evidence()
    state = state.add_evidence(implementation, updated_at=T1)
    state = state.add_evidence(acceptance, updated_at=T2)
    state = state.start_attempt(
        attempt_id="attempt-1",
        plan_revision=1,
        started_at=T1,
        intended_scope=("Document.Order.ObjectModule",),
    )
    state = state.finish_attempt(
        attempt_id="attempt-1",
        finished_at=T2,
        status=AttemptStatus.SUCCEEDED,
        changed_resources=("Document.Order.ObjectModule",),
        tool_outcomes=(
            ToolOutcome(
                operation_id="load-1",
                capability="load",
                status=ToolOutcomeStatus.SUCCEEDED,
                mutation_state=MutationState.KNOWN_SUCCEEDED,
                recorded_at=T2,
                evidence_ids=(implementation.evidence_id,),
            ),
        ),
        diff_evidence_ids=(implementation.evidence_id,),
        verification_results=(
            CriterionVerification(
                criterion_id="criterion-1",
                criterion_revision=1,
                result=CriterionResult.PASSED,
                evidence_ids=(acceptance.evidence_id,),
            ),
        ),
    )
    state = state.set_criterion_result(
        "criterion-1",
        CriterionResult.PASSED,
        evidence_ids=(acceptance.evidence_id,),
        updated_at=T2,
    )
    state = state.transition(TaskStatus.VERIFYING, updated_at=T2)
    state = state.transition(TaskStatus.COMPLETED, updated_at=T3)

    payload = state.to_json()

    assert TaskState.from_json(payload) == state
    assert TaskState.from_dict(state.to_dict()) == state
    assert TaskState.from_json(payload).to_json() == payload
    assert "Исправить проверяемое поведение" in payload
    assert json.loads(payload)["schema_version"] == TASK_STATE_SCHEMA_VERSION


def test_completion_requires_every_required_criterion_to_pass() -> None:
    state = _planned_state().transition(TaskStatus.EXECUTING, updated_at=T1)
    state = state.transition(TaskStatus.VERIFYING, updated_at=T2)

    with pytest.raises(TaskStateError, match="required criteria without PASS"):
        state.transition(TaskStatus.COMPLETED, updated_at=T3)


def test_optional_unknown_criterion_does_not_block_completion() -> None:
    required = _criterion()
    optional = _criterion("optional", required=False)
    state = TaskState.create(
        task_id="task-1",
        goal="Goal",
        created_at=T0,
        acceptance_criteria=(required, optional),
    )
    evidence = _acceptance_evidence()
    state = state.add_evidence(evidence, updated_at=T1)
    state = state.set_criterion_result(
        "criterion-1",
        CriterionResult.PASSED,
        evidence_ids=(evidence.evidence_id,),
        updated_at=T1,
    )
    state = state.transition(TaskStatus.PLANNING, updated_at=T1)
    state = state.transition(TaskStatus.EXECUTING, updated_at=T1)
    state = state.transition(TaskStatus.VERIFYING, updated_at=T2)

    completed = state.transition(TaskStatus.COMPLETED, updated_at=T3)

    assert completed.status is TaskStatus.COMPLETED
    assert completed.acceptance_criteria[1].result is CriterionResult.UNKNOWN


def test_implementation_success_is_not_acceptance_evidence() -> None:
    state = _planned_state()
    evidence = _implementation_evidence()
    state = state.add_evidence(evidence, updated_at=T1)

    with pytest.raises(TaskStateError, match="authoritative acceptance evidence"):
        state.set_criterion_result(
            "criterion-1",
            CriterionResult.PASSED,
            evidence_ids=(evidence.evidence_id,),
            updated_at=T2,
        )


def test_non_authoritative_acceptance_evidence_cannot_prove_pass() -> None:
    state = _planned_state()
    evidence = _acceptance_evidence(authoritative=False)
    state = state.add_evidence(evidence, updated_at=T1)

    with pytest.raises(TaskStateError, match="authoritative acceptance evidence"):
        state.set_criterion_result(
            "criterion-1",
            CriterionResult.PASSED,
            evidence_ids=(evidence.evidence_id,),
            updated_at=T2,
        )


def test_evidence_provenance_must_match_the_criterion() -> None:
    criteria = (_criterion(), _criterion("criterion-2"))
    state = TaskState.create(
        task_id="task-1",
        goal="Goal",
        created_at=T0,
        acceptance_criteria=criteria,
    )
    evidence = _acceptance_evidence(criterion_id="criterion-2")
    state = state.add_evidence(evidence, updated_at=T1)

    with pytest.raises(TaskStateError, match="authoritative acceptance evidence"):
        state.set_criterion_result(
            "criterion-1",
            CriterionResult.PASSED,
            evidence_ids=(evidence.evidence_id,),
            updated_at=T2,
        )


@pytest.mark.parametrize(
    "status",
    [
        TaskStatus.BLOCKED,
        TaskStatus.NEEDS_HUMAN,
        TaskStatus.UNSUPPORTED,
    ],
)
def test_blocking_outcomes_require_explicit_blocker(status: TaskStatus) -> None:
    state = TaskState.create(task_id="task-1", goal="Goal", created_at=T0)

    with pytest.raises(TaskStateError, match="requires blocker details"):
        state.transition(status, updated_at=T1)


def test_blocked_task_can_resume_and_clears_current_blocker() -> None:
    state = TaskState.create(task_id="task-1", goal="Goal", created_at=T0)
    blocked = state.transition(
        TaskStatus.BLOCKED,
        updated_at=T1,
        blocker=Blocker(
            kind=BlockerKind.MISSING_PREREQUISITE,
            summary="Required local runtime is unavailable",
        ),
    )

    resumed = blocked.transition(TaskStatus.PLANNING, updated_at=T2)

    assert resumed.status is TaskStatus.PLANNING
    assert resumed.blocker is None


def test_failed_unsupported_and_needs_human_are_distinguishable() -> None:
    base = TaskState.create(task_id="task-1", goal="Goal", created_at=T0)
    failed = base.transition(TaskStatus.FAILED, updated_at=T1)
    unsupported = base.transition(
        TaskStatus.UNSUPPORTED,
        updated_at=T1,
        blocker=Blocker(
            kind=BlockerKind.UNSUPPORTED_CAPABILITY,
            summary="Capability not implemented",
        ),
    )
    needs_human = base.transition(
        TaskStatus.NEEDS_HUMAN,
        updated_at=T1,
        blocker=Blocker(
            kind=BlockerKind.AMBIGUOUS_REQUIREMENT,
            summary="Two materially different interpretations remain",
        ),
    )

    assert {failed.status, unsupported.status, needs_human.status} == {
        TaskStatus.FAILED,
        TaskStatus.UNSUPPORTED,
        TaskStatus.NEEDS_HUMAN,
    }


def test_illegal_transition_is_rejected() -> None:
    state = TaskState.create(task_id="task-1", goal="Goal", created_at=T0)

    with pytest.raises(TaskStateError, match="illegal task transition"):
        state.transition(TaskStatus.COMPLETED, updated_at=T1)


def test_terminal_task_cannot_transition_again() -> None:
    state = TaskState.create(task_id="task-1", goal="Goal", created_at=T0)
    failed = state.transition(TaskStatus.FAILED, updated_at=T1)

    assert failed.is_terminal
    with pytest.raises(TaskStateError, match="illegal task transition"):
        failed.transition(TaskStatus.PLANNING, updated_at=T2)


def test_start_attempt_requires_execution_and_known_plan_revision() -> None:
    state = _planned_state()

    with pytest.raises(TaskStateError, match="only while task is executing"):
        state.start_attempt(
            attempt_id="attempt-1",
            plan_revision=1,
            started_at=T1,
        )

    executing = state.transition(TaskStatus.EXECUTING, updated_at=T1)
    with pytest.raises(TaskStateError, match="unknown plan revision"):
        executing.start_attempt(
            attempt_id="attempt-1",
            plan_revision=2,
            started_at=T1,
        )


def test_failed_attempt_remains_immutable_after_later_retry_succeeds() -> None:
    state = _executing_state()
    state = state.start_attempt(
        attempt_id="attempt-1",
        plan_revision=1,
        started_at=T1,
        intended_scope=("CommonModule.Validation",),
    )
    state = state.finish_attempt(
        attempt_id="attempt-1",
        finished_at=T2,
        status=AttemptStatus.FAILED,
        changed_resources=("CommonModule.Validation",),
        failure_diagnosis="Syntax validation failed",
    )
    first_attempt = state.attempts[0]
    state = state.transition(TaskStatus.VERIFYING, updated_at=T2)
    state = state.transition(TaskStatus.RETRYING, updated_at=T2)
    state = state.transition(TaskStatus.EXECUTING, updated_at=T2)
    state = state.start_attempt(
        attempt_id="attempt-2",
        plan_revision=1,
        started_at=T2,
        intended_scope=("CommonModule.Validation",),
    )
    state = state.finish_attempt(
        attempt_id="attempt-2",
        finished_at=T3,
        status=AttemptStatus.SUCCEEDED,
        changed_resources=("CommonModule.Validation",),
    )

    assert state.attempts[0] == first_attempt
    assert state.attempts[0].failure_diagnosis == "Syntax validation failed"
    assert state.attempts[1].status is AttemptStatus.SUCCEEDED
    with pytest.raises(FrozenInstanceError):
        state.attempts[0].__setattr__("failure_diagnosis", "rewritten")


def test_attempt_numbers_must_be_contiguous() -> None:
    plan = PlanRevision(revision=1, plan_id="plan-1", created_at=T0, summary="Plan")
    bad_attempt = AttemptRecord(
        attempt_number=2,
        attempt_id="attempt-2",
        plan_revision=1,
        started_at=T1,
        finished_at=T2,
        status=AttemptStatus.FAILED,
    )

    with pytest.raises(TaskStateError, match="attempt numbers"):
        TaskState(
            task_id="task-1",
            goal="Goal",
            created_at=T0,
            updated_at=T2,
            plan_revisions=(plan,),
            attempts=(bad_attempt,),
        )


def test_attempt_budget_is_enforced() -> None:
    state = _executing_state(max_attempts=1)
    state = state.start_attempt(
        attempt_id="attempt-1",
        plan_revision=1,
        started_at=T1,
    )
    state = state.finish_attempt(
        attempt_id="attempt-1",
        finished_at=T2,
        status=AttemptStatus.FAILED,
    )
    state = state.transition(TaskStatus.VERIFYING, updated_at=T2)
    state = state.transition(TaskStatus.RETRYING, updated_at=T2)
    state = state.transition(TaskStatus.EXECUTING, updated_at=T2)

    with pytest.raises(TaskStateError, match="exceeds max_attempts"):
        state.start_attempt(
            attempt_id="attempt-2",
            plan_revision=1,
            started_at=T3,
        )


def test_plan_revisions_must_be_ordered_and_contiguous() -> None:
    state = TaskState.create(task_id="task-1", goal="Goal", created_at=T0)

    with pytest.raises(TaskStateError, match="plan revisions"):
        state.add_plan_revision(
            PlanRevision(
                revision=2,
                plan_id="plan-2",
                created_at=T1,
                summary="Skipped revision one",
            ),
            updated_at=T1,
        )


def test_duplicate_criterion_ids_are_rejected() -> None:
    with pytest.raises(TaskStateError, match="acceptance criterion IDs"):
        TaskState.create(
            task_id="task-1",
            goal="Goal",
            created_at=T0,
            acceptance_criteria=(_criterion(), _criterion()),
        )


def test_duplicate_evidence_ids_are_rejected() -> None:
    evidence = _implementation_evidence()
    state = TaskState.create(task_id="task-1", goal="Goal", created_at=T0)
    state = state.add_evidence(evidence, updated_at=T1)

    with pytest.raises(TaskStateError, match="evidence IDs"):
        state.add_evidence(evidence, updated_at=T2)


def test_unknown_evidence_reference_is_rejected() -> None:
    criterion = AcceptanceCriterion(
        criterion_id="criterion-1",
        revision=1,
        requirement="Behavior",
        verification_kind=VerificationKind.ENTERPRISE,
        result=CriterionResult.FAILED,
        evidence_ids=("missing",),
    )

    with pytest.raises(TaskStateError, match="unknown evidence"):
        TaskState.create(
            task_id="task-1",
            goal="Goal",
            created_at=T0,
            acceptance_criteria=(criterion,),
        )


def test_unknown_mutation_state_prevents_completion() -> None:
    state = _executing_state()
    acceptance = _acceptance_evidence()
    state = state.add_evidence(acceptance, updated_at=T1)
    state = state.start_attempt(
        attempt_id="attempt-1",
        plan_revision=1,
        started_at=T1,
    )
    state = state.finish_attempt(
        attempt_id="attempt-1",
        finished_at=T2,
        status=AttemptStatus.UNKNOWN,
        tool_outcomes=(
            ToolOutcome(
                operation_id="load-1",
                capability="load",
                status=ToolOutcomeStatus.UNKNOWN,
                mutation_state=MutationState.UNKNOWN,
                recorded_at=T2,
                diagnostic="Transport timed out after mutation may have started",
            ),
        ),
    )
    state = state.set_criterion_result(
        "criterion-1",
        CriterionResult.PASSED,
        evidence_ids=(acceptance.evidence_id,),
        updated_at=T2,
    )
    state = state.transition(TaskStatus.VERIFYING, updated_at=T2)

    with pytest.raises(TaskStateError, match="unknown mutation state"):
        state.transition(TaskStatus.COMPLETED, updated_at=T3)


def test_interrupted_in_progress_attempt_round_trips_for_resume() -> None:
    state = _executing_state()
    state = state.start_attempt(
        attempt_id="attempt-1",
        plan_revision=1,
        started_at=T1,
        intended_scope=("Document.Order.ObjectModule",),
    )

    restored = TaskState.from_json(state.to_json())

    assert restored.current_attempt is not None
    assert restored.current_attempt.attempt_id == "attempt-1"
    assert restored.status is TaskStatus.EXECUTING


@pytest.mark.parametrize(
    ("payload_update", "message"),
    [
        ({"schema_version": 999}, "unsupported task state schema version"),
        ({"max_attempts": "three"}, "max_attempts must be an integer"),
        ({"status": "invented"}, "status has unsupported value"),
    ],
)
def test_malformed_persisted_state_fails_predictably(
    payload_update: dict[str, object],
    message: str,
) -> None:
    payload = TaskState.create(task_id="task-1", goal="Goal", created_at=T0).to_dict()
    payload.update(payload_update)

    with pytest.raises(TaskStateError, match=message):
        TaskState.from_dict(payload)


def test_unknown_persisted_fields_are_rejected() -> None:
    payload = TaskState.create(task_id="task-1", goal="Goal", created_at=T0).to_dict()
    payload["future_field"] = True

    with pytest.raises(TaskStateError, match="unexpected shape"):
        TaskState.from_dict(payload)


@pytest.mark.parametrize("payload", ["{", "[]", '"task"'])
def test_invalid_json_or_non_object_root_is_rejected(payload: str) -> None:
    with pytest.raises(TaskStateError):
        TaskState.from_json(payload)


def test_timestamps_must_be_timezone_aware_and_ordered() -> None:
    with pytest.raises(TaskStateError, match="include a timezone"):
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
    with pytest.raises(TaskStateError, match="must identify a criterion"):
        EvidenceRef(
            evidence_id="acceptance-1",
            kind=EvidenceKind.ACCEPTANCE,
            source="enterprise",
            recorded_at=T0,
            summary="Result",
        )

    with pytest.raises(TaskStateError, match="implementation evidence"):
        EvidenceRef(
            evidence_id="implementation-1",
            kind=EvidenceKind.IMPLEMENTATION,
            source="load",
            recorded_at=T0,
            summary="Result",
            criterion_id="criterion-1",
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
