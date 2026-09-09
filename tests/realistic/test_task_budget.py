from __future__ import annotations

import pytest

from tests.realistic import runner as realistic_runner
from tests.realistic.private_tasks import RealisticTaskPackError
from tests.realistic.runner import _TaskDeadline
from tools.onec import OperationControls


def test_task_deadline_caps_each_operation_to_shared_remaining_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deadline = _TaskDeadline(started_at=10.0, max_seconds=20.0)
    monkeypatch.setattr(realistic_runner, "perf_counter", lambda: 15.0)
    base = OperationControls(timeout_seconds=30.0)

    controls = deadline.operation_controls(base, "seed load")

    assert deadline.elapsed() == 5.0
    assert deadline.remaining() == 15.0
    assert controls.timeout_seconds == 15.0
    assert controls.deadline is base.deadline
    assert controls.cancellation is base.cancellation


def test_task_deadline_fails_closed_after_shared_budget_is_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deadline = _TaskDeadline(started_at=10.0, max_seconds=20.0)
    monkeypatch.setattr(realistic_runner, "perf_counter", lambda: 30.01)

    assert deadline.exhausted()
    with pytest.raises(RealisticTaskPackError, match="end-to-end wall-time budget exhausted"):
        deadline.require_remaining("independent verification")
