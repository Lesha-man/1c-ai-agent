from __future__ import annotations

import json

import pytest

from tests.task_state_helpers import (
    T0,
    T1,
    T2,
    T3,
    T4,
    TASK_STATE_SCHEMA_VERSION,
    AttemptStatus,
    CriterionResult,
    CriterionVerification,
    TaskState,
    TaskStateError,
    TaskStatus,
    _acceptance_evidence,
    _criterion,
    _executing_state,
    _implementation_evidence,
    _pass_current_criterion,
    _planned_state,
    _successful_mutation,
)


def test_round_trip_preserves_history_reconciliation_and_is_deterministic() -> None:
    state = _executing_state()
    implementation = _implementation_evidence()
    acceptance = _acceptance_evidence(recorded_at=T3)
    state = state.add_evidence(implementation, updated_at=T2)
    state = state.add_evidence(acceptance, updated_at=T3)
    state = state.start_attempt(
        attempt_id="attempt-1",
        plan_revision=1,
        started_at=T1,
        intended_scope=("Document.Order.ObjectModule",),
    )
    state = state.finish_attempt(
        attempt_id="attempt-1",
        finished_at=T3,
        status=AttemptStatus.SUCCEEDED,
        changed_resources=("Document.Order.ObjectModule",),
        tool_outcomes=(
            _successful_mutation("write-1", recorded_at=T2, evidence_id=implementation.evidence_id),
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
        updated_at=T3,
    )
    state = state.transition(TaskStatus.VERIFYING, updated_at=T3)
    state = state.transition(TaskStatus.COMPLETED, updated_at=T4)

    payload = state.to_json()

    assert TaskState.from_json(payload) == state
    assert TaskState.from_dict(state.to_dict()) == state
    assert TaskState.from_json(payload).to_json() == payload
    assert "Исправить проверяемое поведение" in payload
    assert json.loads(payload)["schema_version"] == TASK_STATE_SCHEMA_VERSION


def test_completion_requires_every_required_criterion_to_pass() -> None:
    state = _executing_state().transition(TaskStatus.VERIFYING, updated_at=T2)

    with pytest.raises(TaskStateError, match="required criteria without PASS"):
        state.transition(TaskStatus.COMPLETED, updated_at=T3)


def test_completion_rejects_empty_or_all_optional_acceptance_contract() -> None:
    for criteria in ((), (_criterion("optional", required=False),)):
        state = TaskState.create(
            task_id="task-1",
            goal="Goal",
            created_at=T0,
            acceptance_criteria=criteria,
        )
        state = state.transition(TaskStatus.PLANNING, updated_at=T1)
        state = state.transition(TaskStatus.EXECUTING, updated_at=T1)
        state = state.transition(TaskStatus.VERIFYING, updated_at=T2)
        with pytest.raises(TaskStateError, match="at least one required acceptance criterion"):
            state.transition(TaskStatus.COMPLETED, updated_at=T3)


def test_optional_unknown_criterion_does_not_block_verified_completion() -> None:
    state = TaskState.create(
        task_id="task-1",
        goal="Goal",
        created_at=T0,
        acceptance_criteria=(_criterion(), _criterion("optional", required=False)),
    )
    state = _pass_current_criterion(state, _acceptance_evidence(), updated_at=T3)
    state = state.transition(TaskStatus.PLANNING, updated_at=T3)
    state = state.transition(TaskStatus.EXECUTING, updated_at=T3)
    state = state.transition(TaskStatus.VERIFYING, updated_at=T3)

    completed = state.transition(TaskStatus.COMPLETED, updated_at=T4)

    assert completed.status is TaskStatus.COMPLETED
    assert completed.acceptance_criteria[1].result is CriterionResult.UNKNOWN


def test_implementation_or_non_authoritative_evidence_cannot_prove_pass() -> None:
    implementation = _implementation_evidence()
    state = _planned_state().add_evidence(implementation, updated_at=T2)
    with pytest.raises(
        TaskStateError, match="matching acceptance evidence|authoritative acceptance evidence"
    ):
        state.set_criterion_result(
            "criterion-1",
            CriterionResult.PASSED,
            evidence_ids=(implementation.evidence_id,),
            updated_at=T2,
        )

    weak = _acceptance_evidence("weak", authoritative=False)
    state = state.add_evidence(weak, updated_at=T3)
    with pytest.raises(
        TaskStateError, match="matching acceptance evidence|authoritative acceptance evidence"
    ):
        state.set_criterion_result(
            "criterion-1",
            CriterionResult.PASSED,
            evidence_ids=(weak.evidence_id,),
            updated_at=T3,
        )


def test_acceptance_evidence_provenance_includes_criterion_revision() -> None:
    state = _planned_state()
    wrong_id = _acceptance_evidence("wrong-id", criterion_id="criterion-2")
    wrong_revision = _acceptance_evidence("wrong-revision", criterion_revision=2)
    for evidence in (wrong_id, wrong_revision):
        candidate = state.add_evidence(evidence, updated_at=T3)
        with pytest.raises(
            TaskStateError, match="matching acceptance evidence|authoritative acceptance evidence"
        ):
            candidate.set_criterion_result(
                "criterion-1",
                CriterionResult.PASSED,
                evidence_ids=(evidence.evidence_id,),
                updated_at=T3,
            )


def test_attempt_verification_requires_matching_acceptance_provenance() -> None:
    state = _executing_state()
    implementation = _implementation_evidence()
    wrong = _acceptance_evidence("wrong", criterion_id="criterion-2")
    state = state.add_evidence(implementation, updated_at=T2)
    state = state.add_evidence(wrong, updated_at=T3)
    state = state.start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)

    for evidence_id in (implementation.evidence_id, wrong.evidence_id):
        with pytest.raises(TaskStateError, match="matching acceptance evidence"):
            state.finish_attempt(
                attempt_id="a1",
                finished_at=T3,
                status=AttemptStatus.FAILED,
                verification_results=(
                    CriterionVerification(
                        criterion_id="criterion-1",
                        criterion_revision=1,
                        result=CriterionResult.FAILED,
                        evidence_ids=(evidence_id,),
                    ),
                ),
            )


def test_passed_attempt_verification_requires_authoritative_evidence() -> None:
    state = _executing_state()
    weak = _acceptance_evidence("weak", authoritative=False)
    state = state.add_evidence(weak, updated_at=T3)
    state = state.start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)

    with pytest.raises(
        TaskStateError, match="verification criterion-1 requires authoritative acceptance evidence"
    ):
        state.finish_attempt(
            attempt_id="a1",
            finished_at=T3,
            status=AttemptStatus.SUCCEEDED,
            verification_results=(
                CriterionVerification(
                    criterion_id="criterion-1",
                    criterion_revision=1,
                    result=CriterionResult.PASSED,
                    evidence_ids=(weak.evidence_id,),
                ),
            ),
        )


def test_criterion_revision_history_preserves_old_attempt_verification() -> None:
    state = _executing_state()
    old_evidence = _acceptance_evidence("rev1", criterion_revision=1, recorded_at=T2)
    state = state.add_evidence(old_evidence, updated_at=T2)
    state = state.start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)
    state = state.finish_attempt(
        attempt_id="a1",
        finished_at=T2,
        status=AttemptStatus.SUCCEEDED,
        verification_results=(
            CriterionVerification(
                criterion_id="criterion-1",
                criterion_revision=1,
                result=CriterionResult.PASSED,
                evidence_ids=(old_evidence.evidence_id,),
            ),
        ),
    )
    state = state.set_criterion_result(
        "criterion-1",
        CriterionResult.PASSED,
        evidence_ids=(old_evidence.evidence_id,),
        updated_at=T2,
    )
    state = state.revise_criterion(_criterion(revision=2), updated_at=T3)

    restored = TaskState.from_json(state.to_json())

    assert restored.criterion_history[0].revision == 1
    assert restored.acceptance_criteria[0].revision == 2
    assert restored.attempts[0].verification_results[0].criterion_revision == 1
