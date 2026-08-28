from __future__ import annotations

import pytest

from tools.onec import TestObservation, TestScenarioId, TestStepObservation


def test_test_observation_retains_bounded_semantic_step_observations() -> None:
    observation = TestObservation(
        TestScenarioId("task.acceptance"),
        True,
        "behavior passed",
        steps=(
            TestStepObservation("ready", True, "web client ready"),
            TestStepObservation(
                "value",
                True,
                "field value equals expected",
                observed_value="ООО Север",
            ),
        ),
    )

    assert tuple(item.step_id for item in observation.steps) == ("ready", "value")
    assert all(item.passed for item in observation.steps)
    assert observation.steps[1].observed_value == "ООО Север"


def test_test_observation_rejects_forged_or_unbounded_step_payloads() -> None:
    with pytest.raises(ValueError, match="safe step_id"):
        TestStepObservation("bad step", True, "invalid")
    with pytest.raises(ValueError, match="summary exceeds"):
        TestStepObservation("step", True, "x" * 2049)
    with pytest.raises(ValueError, match="observed_value exceeds"):
        TestStepObservation("step", True, "observed", observed_value="x" * 1025)
    with pytest.raises(ValueError, match="step IDs must be unique"):
        TestObservation(
            TestScenarioId("task.duplicate"),
            True,
            steps=(
                TestStepObservation("same", True, "first"),
                TestStepObservation("same", True, "second"),
            ),
        )
    with pytest.raises(ValueError, match="cannot contain a failed"):
        TestObservation(
            TestScenarioId("task.forged-pass"),
            True,
            steps=(TestStepObservation("assertion", False, "failed"),),
        )
