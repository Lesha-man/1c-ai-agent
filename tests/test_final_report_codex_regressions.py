from __future__ import annotations

from agent.report import build_final_report
from agent.state import TaskStatus
from tests.executor_test_support import _state_and_plan
from tests.test_final_report import _diff, _model


def test_runtime_blocked_report_exposes_bounded_actionable_reason() -> None:
    state, _ = _state_and_plan()

    report = build_final_report(
        state,
        _diff(),
        _model(),
        runtime_blocked=True,
        runtime_reason="workspace content changed outside the durable task lifecycle",
    )
    payload = report.to_dict()

    assert payload["runtime_reason"] == (
        "workspace content changed outside the durable task lifecycle"
    )
    assert "runtime_reason" in str(payload["manual_action"])
    assert "Runtime: workspace content changed" in report.render_text()


def test_cancelled_report_does_not_tell_operator_to_resume_cleaned_state() -> None:
    state, _ = _state_and_plan()
    cancelled = state.transition(TaskStatus.CANCELLED, updated_at="2026-08-14T04:01:00Z")

    report = build_final_report(cancelled, _diff(), _model())
    payload = report.to_dict()

    assert payload["runtime_reason"] is None
    assert payload["manual_action"] == (
        "Start a new task if the cancelled request should be attempted again."
    )
    assert "resume" not in str(payload["manual_action"]).casefold()
