from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class TaskStatus(StrEnum):
    PLANNING = "planning"
    EXECUTING = "executing"
    VERIFYING = "verifying"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(slots=True)
class TaskState:
    goal: str
    status: TaskStatus = TaskStatus.PLANNING
    attempts: int = 0
    changed_objects: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    last_error: str | None = None
