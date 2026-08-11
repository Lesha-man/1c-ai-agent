from agent.state import TaskState, TaskStatus


def test_new_task_starts_in_planning() -> None:
    state = TaskState(goal="Change a 1C document")

    assert state.status is TaskStatus.PLANNING
    assert state.attempts == 0
    assert state.changed_objects == []
    assert state.last_error is None
