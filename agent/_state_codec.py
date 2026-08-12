from __future__ import annotations

from typing import TYPE_CHECKING

from ._state_codec_common import (
    _criterion_from_dict,
    _criterion_to_dict,
    _enum,
    _evidence_from_dict,
    _evidence_to_dict,
    _exact_keys,
    _integer,
    _list,
    _mapping,
    _plan_from_dict,
    _plan_to_dict,
    _string,
)
from ._state_codec_outcomes import (
    _attempt_from_dict,
    _attempt_to_dict,
    _blocker_from_dict,
    _blocker_to_dict,
    _mutation_resolution_from_dict,
    _mutation_resolution_to_dict,
    _task_failure_from_dict,
    _task_failure_to_dict,
)
from ._state_common import TASK_STATE_SCHEMA_VERSION, TaskStateError, TaskStatus

if TYPE_CHECKING:
    from .state import TaskState

_TASK_STATE_KEYS = {
    "schema_version",
    "task_id",
    "goal",
    "created_at",
    "updated_at",
    "status",
    "max_attempts",
    "acceptance_criteria",
    "criterion_history",
    "plan_revisions",
    "attempts",
    "evidence",
    "mutation_resolutions",
    "blocker",
    "failure",
}


def task_state_to_dict(state: TaskState) -> dict[str, object]:
    return {
        "schema_version": state.schema_version,
        "task_id": state.task_id,
        "goal": state.goal,
        "created_at": state.created_at,
        "updated_at": state.updated_at,
        "status": state.status.value,
        "max_attempts": state.max_attempts,
        "acceptance_criteria": [_criterion_to_dict(x) for x in state.acceptance_criteria],
        "criterion_history": [_criterion_to_dict(x) for x in state.criterion_history],
        "plan_revisions": [_plan_to_dict(x) for x in state.plan_revisions],
        "attempts": [_attempt_to_dict(x) for x in state.attempts],
        "evidence": [_evidence_to_dict(x) for x in state.evidence],
        "mutation_resolutions": [
            _mutation_resolution_to_dict(x) for x in state.mutation_resolutions
        ],
        "blocker": None if state.blocker is None else _blocker_to_dict(state.blocker),
        "failure": None if state.failure is None else _task_failure_to_dict(state.failure),
    }


def task_state_from_dict(value: object) -> TaskState:
    from .state import TaskState

    data = _mapping(value, "task state")
    _exact_keys(data, _TASK_STATE_KEYS, "task state")
    version = _integer(data["schema_version"], "schema_version")
    if version != TASK_STATE_SCHEMA_VERSION:
        raise TaskStateError(
            f"unsupported task state schema version: {version}; "
            f"expected {TASK_STATE_SCHEMA_VERSION}"
        )
    blocker = data["blocker"]
    failure = data["failure"]
    return TaskState(
        schema_version=version,
        task_id=_string(data["task_id"], "task_id"),
        goal=_string(data["goal"], "goal"),
        created_at=_string(data["created_at"], "created_at"),
        updated_at=_string(data["updated_at"], "updated_at"),
        status=_enum(TaskStatus, data["status"], "status"),
        max_attempts=_integer(data["max_attempts"], "max_attempts"),
        acceptance_criteria=tuple(
            _criterion_from_dict(x)
            for x in _list(data["acceptance_criteria"], "acceptance_criteria")
        ),
        criterion_history=tuple(
            _criterion_from_dict(x)
            for x in _list(data["criterion_history"], "criterion_history")
        ),
        plan_revisions=tuple(
            _plan_from_dict(x) for x in _list(data["plan_revisions"], "plan_revisions")
        ),
        attempts=tuple(
            _attempt_from_dict(x) for x in _list(data["attempts"], "attempts")
        ),
        evidence=tuple(
            _evidence_from_dict(x) for x in _list(data["evidence"], "evidence")
        ),
        mutation_resolutions=tuple(
            _mutation_resolution_from_dict(x)
            for x in _list(data["mutation_resolutions"], "mutation_resolutions")
        ),
        blocker=None if blocker is None else _blocker_from_dict(blocker),
        failure=None if failure is None else _task_failure_from_dict(failure),
    )
