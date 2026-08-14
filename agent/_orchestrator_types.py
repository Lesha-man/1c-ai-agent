from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from ._planner_types import Plan
from .state import TaskState
from .verifier import VerificationReport


class DisposableFixtureReconciler(Protocol):
    """Explicit TEST-only policy for authoritative unknown-mutation reconciliation."""

    async def reconcile(
        self,
        state: TaskState,
        plan: Plan,
        *,
        now: str,
    ) -> TaskState: ...


class OrchestrationDecision(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    NEEDS_HUMAN = "needs_human"
    UNSUPPORTED = "unsupported"
    REPLAN_REQUIRED = "replan_required"


@dataclass(frozen=True, slots=True)
class OrchestrationResult:
    decision: OrchestrationDecision
    state: TaskState
    reason: str
    last_verification: VerificationReport | None = None
