from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from tests.task_state_helpers import (
    T0,
    T1,
    T2,
    T3,
    T4,
    T5,
    AcceptanceCriterion,
    AttemptStatus,
    Blocker,
    BlockerKind,
    CapabilityName,
    CriterionResult,
    MutationState,
    TaskFailureKind,
    TaskState,
    TaskStateError,
    TaskStatus,
    ToolOutcome,
    ToolOutcomeStatus,
    VerificationKind,
    _acceptance_evidence,
    _criterion,
    _executing_state,
    _implementation_evidence,
    _pass_current_criterion,
    _planned_state,
    _task_failure,
)


def test_criterion_revision_must_be_contiguous_and_start_unverified() -> None:
    state = _planned_state()
    with pytest.raises(TaskStateError, match="increment by exactly one"):
        state.revise_criterion(_criterion(revision=3), updated_at=T2)

    verified = AcceptanceCriterion(
        criterion_id="criterion-1",
        revision=2,
        requirement="Revision two",
        verification_kind=VerificationKind.ENTERPRISE,
        result=CriterionResult.FAILED,
        evidence_ids=("missing",),
    )
    with pytest.raises(TaskStateError, match="start unverified"):
        state.revise_criterion(verified, updated_at=T2)


def test_blocking_outcomes_require_explicit_blocker_and_can_resume() -> None:
    for status in (TaskStatus.BLOCKED, TaskStatus.NEEDS_HUMAN, TaskStatus.UNSUPPORTED):
        base = TaskState.create(task_id="task-1", goal="Goal", created_at=T0)
        with pytest.raises(TaskStateError, match="requires blocker details"):
            base.transition(status, updated_at=T1)

    blocked = TaskState.create(task_id="task-1", goal="Goal", created_at=T0).transition(
        TaskStatus.BLOCKED,
        updated_at=T1,
        blocker=Blocker(
            kind=BlockerKind.MISSING_PREREQUISITE,
            summary="Required local runtime is unavailable",
        ),
    )
    resumed = blocked.transition(TaskStatus.PLANNING, updated_at=T2)
    assert resumed.blocker is None


def test_failed_transition_requires_structured_failure_details() -> None:
    base = TaskState.create(task_id="task-1", goal="Goal", created_at=T0)

    with pytest.raises(TaskStateError, match="structured failure details"):
        base.transition(TaskStatus.FAILED, updated_at=T1)

    failed = base.transition(TaskStatus.FAILED, updated_at=T1, failure=_task_failure())
    assert failed.failure is not None
    assert failed.failure.kind is TaskFailureKind.PLANNING
    assert TaskState.from_json(failed.to_json()) == failed


def test_failed_unsupported_and_needs_human_remain_distinguishable() -> None:
    base = TaskState.create(task_id="task-1", goal="Goal", created_at=T0)
    failed = base.transition(TaskStatus.FAILED, updated_at=T1, failure=_task_failure())
    unsupported = base.transition(
        TaskStatus.UNSUPPORTED,
        updated_at=T1,
        blocker=Blocker(BlockerKind.UNSUPPORTED_CAPABILITY, "Capability not implemented"),
    )
    needs_human = base.transition(
        TaskStatus.NEEDS_HUMAN,
        updated_at=T1,
        blocker=Blocker(BlockerKind.AMBIGUOUS_REQUIREMENT, "Two interpretations remain"),
    )
    assert {failed.status, unsupported.status, needs_human.status} == {
        TaskStatus.FAILED,
        TaskStatus.UNSUPPORTED,
        TaskStatus.NEEDS_HUMAN,
    }


def test_active_attempt_must_be_closed_before_terminal_transition() -> None:
    state = _executing_state().start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)
    for status, kwargs in (
        (TaskStatus.FAILED, {"failure": _task_failure()}),
        (TaskStatus.CANCELLED, {}),
        (
            TaskStatus.UNSUPPORTED,
            {"blocker": Blocker(BlockerKind.UNSUPPORTED_CAPABILITY, "unsupported")},
        ),
    ):
        with pytest.raises(TaskStateError, match="active attempt must be finished"):
            state.transition(status, updated_at=T2, **kwargs)


def test_terminal_state_cannot_be_modified_after_completion() -> None:
    state = TaskState.create(
        task_id="task-1",
        goal="Goal",
        created_at=T0,
        acceptance_criteria=(_criterion(),),
    )
    state = _pass_current_criterion(state, _acceptance_evidence(), updated_at=T3)
    state = state.transition(TaskStatus.PLANNING, updated_at=T3)
    state = state.transition(TaskStatus.EXECUTING, updated_at=T3)
    state = state.transition(TaskStatus.VERIFYING, updated_at=T3)
    completed = state.transition(TaskStatus.COMPLETED, updated_at=T4)

    with pytest.raises(TaskStateError, match="terminal task state cannot be modified"):
        completed.add_evidence(_implementation_evidence("late"), updated_at=T5)
    with pytest.raises(TaskStateError, match="illegal task transition"):
        completed.transition(TaskStatus.PLANNING, updated_at=T5)


def test_attempt_requires_execution_known_plan_and_budget() -> None:
    planned = _planned_state(max_attempts=1)
    with pytest.raises(TaskStateError, match="only while task is executing"):
        planned.start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)
    executing = planned.transition(TaskStatus.EXECUTING, updated_at=T1)
    with pytest.raises(TaskStateError, match="unknown plan revision"):
        executing.start_attempt(attempt_id="a1", plan_revision=2, started_at=T1)

    state = executing.start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)
    state = state.finish_attempt(
        attempt_id="a1",
        finished_at=T2,
        status=AttemptStatus.FAILED,
        failure_diagnosis="first attempt failed",
    )
    state = state.transition(TaskStatus.VERIFYING, updated_at=T2)
    state = state.transition(TaskStatus.RETRYING, updated_at=T2)
    state = state.transition(TaskStatus.EXECUTING, updated_at=T2)
    with pytest.raises(TaskStateError, match="exceeds max_attempts"):
        state.start_attempt(attempt_id="a2", plan_revision=1, started_at=T3)


def test_failed_attempt_remains_immutable_after_later_retry() -> None:
    state = _executing_state()
    state = state.start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)
    implementation = _implementation_evidence("edit-a1")
    state = state.add_evidence(implementation, updated_at=T1)
    state = state.finish_attempt(
        attempt_id="a1",
        finished_at=T2,
        status=AttemptStatus.FAILED,
        changed_resources=("CommonModule.Validation",),
        tool_outcomes=(
            ToolOutcome(
                operation_id="write-a1",
                capability=CapabilityName.WRITE_TEXT,
                status=ToolOutcomeStatus.SUCCEEDED,
                mutation_state=MutationState.KNOWN_SUCCEEDED,
                recorded_at=T2,
                evidence_ids=(implementation.evidence_id,),
            ),
        ),
        failure_diagnosis="Syntax validation failed",
    )
    first = state.attempts[0]
    state = state.transition(TaskStatus.VERIFYING, updated_at=T2)
    state = state.transition(TaskStatus.RETRYING, updated_at=T2)
    state = state.transition(TaskStatus.EXECUTING, updated_at=T2)
    state = state.start_attempt(attempt_id="a2", plan_revision=1, started_at=T2)
    state = state.finish_attempt(attempt_id="a2", finished_at=T3, status=AttemptStatus.SUCCEEDED)
    assert state.attempts[0] == first
    with pytest.raises(FrozenInstanceError):
        state.attempts[0].__setattr__("failure_diagnosis", "rewritten")
