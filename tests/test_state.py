from agent.state import TaskState, TaskStatus


T0 = "2026-08-12T17:00:00+00:00"


def test_new_task_starts_created_with_empty_history() -> None:
    state = TaskState.create(
        task_id="task-1",
        goal="Change a 1C document",
        created_at=T0,
    )

    assert state.status is TaskStatus.CREATED
    assert state.attempts == ()
    assert state.plan_revisions == ()
    assert state.evidence == ()
    assert state.blocker is None
