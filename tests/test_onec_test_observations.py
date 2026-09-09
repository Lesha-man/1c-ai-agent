from __future__ import annotations

import pytest

from tools.onec import (
    CapabilityName,
    FailureKind,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    Retryability,
    TestObservation,
    TestScenarioId,
    TestStepObservation,
)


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


def test_failed_run_test_result_can_carry_bounded_partial_observation() -> None:
    scenario = TestScenarioId("task.failed")
    observation = TestObservation(
        scenario,
        False,
        "behavior failed",
        steps=(
            TestStepObservation("ready", True, "web client ready"),
            TestStepObservation("value", False, "value differs", observed_value="2"),
        ),
    )

    result = OperationResult(
        CapabilityName.RUN_TEST,
        OperationStatus.FAILED,
        0.1,
        OperationScope.full(),
        value=observation,
        failure=OperationFailure(
            FailureKind.ACCEPTANCE_TEST,
            "value differs",
            Retryability.NEVER,
        ),
    )

    assert result.value is observation
    assert result.value.steps[-1].observed_value == "2"


def test_non_success_value_exception_is_restricted_to_executed_run_test_steps() -> None:
    scenario = TestScenarioId("task.invalid")
    passed_step = TestStepObservation("ready", True, "web client ready")
    failed_step = TestStepObservation("value", False, "value differs", observed_value="2")

    with pytest.raises(ValueError, match="non-success result cannot carry a success value"):
        OperationResult(
            CapabilityName.RUN_TEST,
            OperationStatus.FAILED,
            0.1,
            OperationScope.full(),
            value=TestObservation(scenario, True, "behavior passed", steps=(passed_step,)),
            failure=OperationFailure(
                FailureKind.ACCEPTANCE_TEST,
                "cleanup failed after the assertion",
                Retryability.NEVER,
            ),
        )

    with pytest.raises(ValueError, match="non-success result cannot carry a success value"):
        OperationResult(
            CapabilityName.RUN_TEST,
            OperationStatus.FAILED,
            0.1,
            OperationScope.full(),
            value=TestObservation(scenario, False, "nothing executed"),
            failure=OperationFailure(
                FailureKind.ACCEPTANCE_TEST,
                "test failed before the first step",
                Retryability.NEVER,
            ),
        )

    with pytest.raises(ValueError, match="non-success result cannot carry a success value"):
        OperationResult(
            CapabilityName.RUN_TEST,
            OperationStatus.UNAVAILABLE,
            0.1,
            OperationScope.full(),
            value=TestObservation(scenario, False, "unavailable", steps=(failed_step,)),
            failure=OperationFailure(
                FailureKind.CAPABILITY_UNAVAILABLE,
                "test capability unavailable",
                Retryability.NEVER,
            ),
        )

    with pytest.raises(ValueError, match="non-success result cannot carry a success value"):
        OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.FAILED,
            0.1,
            OperationScope.full(),
            value="not a read result",
            failure=OperationFailure(
                FailureKind.INTERNAL,
                "read failed",
                Retryability.NEVER,
            ),
        )
