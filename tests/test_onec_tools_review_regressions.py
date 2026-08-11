import math

import pytest

import tools.onec as onec_tools
from tools.onec import (
    CapabilityName,
    FailureKind,
    MutationState,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    Retryability,
    SourcePath,
)


def test_source_path_rejects_windows_alternate_data_stream() -> None:
    with pytest.raises(ValueError):
        SourcePath("dir/module.bsl:payload")


@pytest.mark.parametrize(
    "path",
    [
        "CON.txt",
        "dir/AUX.bsl",
        "dir./module.bsl",
        "dir/module.bsl ",
        "LPT9.log",
        "COM¹.txt",
        "COM².txt",
        "COM³.txt",
        "LPT¹.bsl",
        "LPT².bsl",
        "LPT³.bsl",
        "bad?.bsl",
    ],
)
def test_source_path_rejects_windows_reserved_or_aliased_components(path: str) -> None:
    with pytest.raises(ValueError):
        SourcePath(path)


@pytest.mark.parametrize("timeout", [math.inf, -math.inf, math.nan])
def test_operation_controls_reject_non_finite_timeout(timeout: float) -> None:
    with pytest.raises(ValueError):
        OperationControls(timeout_seconds=timeout)


@pytest.mark.parametrize("duration", [math.inf, -math.inf, math.nan])
def test_operation_result_rejects_non_finite_duration(duration: float) -> None:
    with pytest.raises(ValueError):
        OperationResult[None](
            operation=CapabilityName.CHECK_CONFIGURATION,
            status=OperationStatus.SUCCEEDED,
            duration_seconds=duration,
            scope=OperationScope.full(),
        )


@pytest.mark.parametrize(
    "operation",
    [
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
        CapabilityName.DUMP_OBJECTS,
        CapabilityName.RUN_TEST,
    ],
)
def test_value_returning_success_requires_value(operation: CapabilityName) -> None:
    with pytest.raises(ValueError):
        OperationResult[object](
            operation=operation,
            status=OperationStatus.SUCCEEDED,
            duration_seconds=0.1,
            scope=OperationScope.full(),
            value=None,
        )


def test_failed_test_observation_cannot_be_successful_operation() -> None:
    observation = onec_tools.TestObservation(
        onec_tools.TestScenarioId("fixture.acceptance"), passed=False
    )
    with pytest.raises(ValueError):
        OperationResult(
            operation=CapabilityName.RUN_TEST,
            status=OperationStatus.SUCCEEDED,
            duration_seconds=0.1,
            scope=OperationScope.full(),
            value=observation,
        )


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (OperationStatus.CANCELLED, FailureKind.LOAD),
        (OperationStatus.UNAVAILABLE, FailureKind.INVALID_INPUT),
        (OperationStatus.UNKNOWN, FailureKind.LOAD),
        (OperationStatus.FAILED, FailureKind.CANCELLED),
        (OperationStatus.FAILED, FailureKind.CAPABILITY_UNAVAILABLE),
        (OperationStatus.FAILED, FailureKind.UNKNOWN_STATE),
    ],
)
def test_special_status_and_failure_kind_must_match(
    status: OperationStatus, kind: FailureKind
) -> None:
    mutation_state = (
        MutationState.UNKNOWN if kind is FailureKind.UNKNOWN_STATE else MutationState.NOT_MUTATED
    )
    retryability = (
        Retryability.NEVER
        if kind
        in {
            FailureKind.INVALID_INPUT,
            FailureKind.CAPABILITY_UNAVAILABLE,
            FailureKind.CANCELLED,
        }
        else Retryability.AFTER_RECONCILIATION
    )
    failure = OperationFailure(
        kind=kind,
        message="inconsistent classification",
        retryability=retryability,
        mutation_state=mutation_state,
    )
    with pytest.raises(ValueError):
        OperationResult[None](
            operation=CapabilityName.LOAD_CHANGES,
            status=status,
            duration_seconds=0.1,
            scope=OperationScope.full(),
            failure=failure,
        )


def test_unknown_mutation_state_requires_unknown_state_kind() -> None:
    with pytest.raises(ValueError):
        OperationFailure(
            kind=FailureKind.LOAD,
            message="load response was lost",
            retryability=Retryability.AFTER_RECONCILIATION,
            mutation_state=MutationState.UNKNOWN,
        )


def test_unknown_mutation_state_cannot_be_safe_retry() -> None:
    with pytest.raises(ValueError):
        OperationFailure(
            kind=FailureKind.UNKNOWN_STATE,
            message="load response was lost",
            retryability=Retryability.SAFE,
            mutation_state=MutationState.UNKNOWN,
        )


def test_unknown_mutation_state_requires_unknown_result_status() -> None:
    failure = OperationFailure(
        kind=FailureKind.UNKNOWN_STATE,
        message="load response was lost",
        retryability=Retryability.AFTER_RECONCILIATION,
        mutation_state=MutationState.UNKNOWN,
    )

    with pytest.raises(ValueError):
        OperationResult(
            operation=CapabilityName.LOAD_CHANGES,
            status=OperationStatus.FAILED,
            duration_seconds=1.0,
            scope=OperationScope.full(),
            failure=failure,
        )

    result: OperationResult[None] = OperationResult(
        operation=CapabilityName.LOAD_CHANGES,
        status=OperationStatus.UNKNOWN,
        duration_seconds=1.0,
        scope=OperationScope.full(),
        failure=failure,
    )
    assert result.status is OperationStatus.UNKNOWN
