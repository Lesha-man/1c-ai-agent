from __future__ import annotations

import pytest

from agent._orchestrator_stop import _RepairStopMixin
from agent.retry import CorrectiveAction, CorrectiveDecision
from agent.state import BlockerKind, TaskStatus
from agent.verifier import VerificationReport
from tests.executor_test_support import NOW, _state_and_plan


class _StopHarness(_RepairStopMixin):
    pass


@pytest.mark.asyncio
async def test_repair_external_dependency_preserves_blocker_category() -> None:
    state, _ = _state_and_plan()
    report = VerificationReport(state, (), False, "documentation-dependency")
    action = CorrectiveAction(
        CorrectiveDecision.EXTERNAL_DEPENDENCY,
        "exact-version official documentation is unavailable",
        "exact-version official documentation is unavailable",
    )

    result = await _StopHarness()._stop_from_action(
        state,
        action,
        now=NOW,
        report=report,
    )

    assert result.state.status is TaskStatus.BLOCKED
    assert result.state.blocker is not None
    assert result.state.blocker.kind is BlockerKind.EXTERNAL_DEPENDENCY
