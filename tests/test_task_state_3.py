from __future__ import annotations

import pytest

from tests.task_state_helpers import (
    T0,
    T1,
    T2,
    T3,
    T4,
    T5,
    T6,
    AcceptanceCriterion,
    AttemptRecord,
    AttemptStatus,
    CriterionResult,
    MutationResolution,
    MutationState,
    PlanRevision,
    TaskState,
    TaskStateError,
    TaskStatus,
    VerificationKind,
    _acceptance_evidence,
    _criterion,
    _executing_state,
    _implementation_evidence,
    _successful_mutation,
    _unknown_mutation,
)


def test_changed_resources_require_timestamped_mutating_tool_outcome() -> None:
    state = _executing_state().start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)
    with pytest.raises(TaskStateError, match="timestamped mutating tool outcome"):
        state.finish_attempt(
            attempt_id="a1",
            finished_at=T2,
            status=AttemptStatus.FAILED,
            changed_resources=("CommonModule.Validation",),
            failure_diagnosis="write happened but no normalized mutating outcome was recorded",
        )


def test_attempt_numbers_and_plan_revisions_are_contiguous() -> None:
    plan = PlanRevision(1, "plan-1", T0, "Plan")
    bad_attempt = AttemptRecord(
        2,
        "a2",
        1,
        T1,
        T2,
        AttemptStatus.FAILED,
        failure_diagnosis="invalid historical attempt number",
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

    state = TaskState.create(task_id="task-1", goal="Goal", created_at=T0)
    with pytest.raises(TaskStateError, match="plan revisions"):
        state.add_plan_revision(PlanRevision(2, "plan-2", T1, "Skip"), updated_at=T1)


def test_duplicate_ids_and_unknown_evidence_are_rejected() -> None:
    with pytest.raises(TaskStateError, match="acceptance criterion IDs"):
        TaskState.create(
            task_id="task-1",
            goal="Goal",
            created_at=T0,
            acceptance_criteria=(_criterion(), _criterion()),
        )

    evidence = _implementation_evidence()
    state = TaskState.create(task_id="task-1", goal="Goal", created_at=T0)
    state = state.add_evidence(evidence, updated_at=T2)
    with pytest.raises(TaskStateError, match="evidence IDs"):
        state.add_evidence(evidence, updated_at=T3)

    bad_criterion = AcceptanceCriterion(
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
            acceptance_criteria=(bad_criterion,),
        )


def test_unknown_mutation_blocks_completion_until_evidence_backed_reconciliation() -> None:
    state = _executing_state()
    implementation = _implementation_evidence("unknown-op", recorded_at=T2)
    acceptance = _acceptance_evidence("acceptance", recorded_at=T3)
    reconciliation = _implementation_evidence(
        "reconcile",
        recorded_at=T4,
        attempt_id="a1",
        operation_id="load-1",
    )
    for evidence in (implementation, acceptance, reconciliation):
        state = state.add_evidence(evidence, updated_at=evidence.recorded_at)
    state = state.start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)
    state = state.finish_attempt(
        attempt_id="a1",
        finished_at=T2,
        status=AttemptStatus.UNKNOWN,
        tool_outcomes=(
            _unknown_mutation("load-1", recorded_at=T2, evidence_id=implementation.evidence_id),
        ),
    )
    state = state.set_criterion_result(
        "criterion-1",
        CriterionResult.PASSED,
        evidence_ids=(acceptance.evidence_id,),
        updated_at=T3,
    )
    state = state.transition(TaskStatus.VERIFYING, updated_at=T3)
    with pytest.raises(TaskStateError, match="unresolved unknown mutation"):
        state.transition(TaskStatus.COMPLETED, updated_at=T4)

    state = state.add_mutation_resolution(
        MutationResolution(
            resolution_id="resolve-1",
            attempt_id="a1",
            operation_id="load-1",
            resolved_state=MutationState.KNOWN_SUCCEEDED,
            recorded_at=T4,
            evidence_ids=(reconciliation.evidence_id,),
        ),
        updated_at=T4,
    )
    completed = state.transition(TaskStatus.COMPLETED, updated_at=T5)
    assert completed.status is TaskStatus.COMPLETED


def test_mutation_resolution_must_target_prior_unknown_operation() -> None:
    state = _executing_state()
    evidence = _implementation_evidence("reconcile")
    state = state.add_evidence(evidence, updated_at=T2)
    state = state.start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)
    state = state.finish_attempt(
        attempt_id="a1",
        finished_at=T2,
        status=AttemptStatus.FAILED,
        failure_diagnosis="expected operation was not recorded",
    )

    with pytest.raises(TaskStateError, match="reference an unknown tool mutation"):
        state.add_mutation_resolution(
            MutationResolution(
                "resolution",
                "a1",
                "missing-op",
                MutationState.KNOWN_FAILED,
                T2,
                (evidence.evidence_id,),
            ),
            updated_at=T2,
        )


def test_later_mutation_invalidates_earlier_pass_for_completion() -> None:
    state = _executing_state()
    impl1 = _implementation_evidence("impl1", recorded_at=T2)
    pass1 = _acceptance_evidence("pass1", recorded_at=T3)
    impl2 = _implementation_evidence("impl2", recorded_at=T5)
    for evidence in (impl1, pass1, impl2):
        state = state.add_evidence(evidence, updated_at=evidence.recorded_at)
    state = state.start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)
    state = state.finish_attempt(
        attempt_id="a1",
        finished_at=T3,
        status=AttemptStatus.SUCCEEDED,
        changed_resources=("module.bsl",),
        tool_outcomes=(_successful_mutation("write1", recorded_at=T2, evidence_id="impl1"),),
    )
    state = state.set_criterion_result(
        "criterion-1", CriterionResult.PASSED, evidence_ids=("pass1",), updated_at=T3
    )
    state = state.transition(TaskStatus.VERIFYING, updated_at=T3)
    state = state.transition(TaskStatus.RETRYING, updated_at=T4)
    state = state.transition(TaskStatus.EXECUTING, updated_at=T4)
    state = state.start_attempt(attempt_id="a2", plan_revision=1, started_at=T4)
    state = state.finish_attempt(
        attempt_id="a2",
        finished_at=T5,
        status=AttemptStatus.SUCCEEDED,
        changed_resources=("module.bsl",),
        tool_outcomes=(_successful_mutation("write2", recorded_at=T5, evidence_id="impl2"),),
    )
    state = state.transition(TaskStatus.VERIFYING, updated_at=T5)

    with pytest.raises(TaskStateError, match="final mutated state"):
        state.transition(TaskStatus.COMPLETED, updated_at=T6)

    fresh = _acceptance_evidence("pass2", recorded_at=T6)
    state = state.add_evidence(fresh, updated_at=T6)
    state = state.set_criterion_result(
        "criterion-1", CriterionResult.PASSED, evidence_ids=("pass2",), updated_at=T6
    )
    assert state.transition(TaskStatus.COMPLETED, updated_at=T6).status is TaskStatus.COMPLETED
