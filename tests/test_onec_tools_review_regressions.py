import math

import pytest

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


@pytest.mark.parametrize("timeout", [math.inf, -math.inf, math.nan])
def test_operation_controls_reject_non_finite_timeout(timeout: float) -> None:
    with pytest.raises(ValueError):
        OperationControls(timeout_seconds=timeout)


def test_unknown_mutation_state_cannot_be_safe_retry() -> None:
    with pytest.raises(ValueError):
        OperationFailure(
            kind=FailureKind.LOAD,
            message="load response was lost",
            retryability=Retryability.SAFE,
            mutation_state=MutationState.UNKNOWN,
        )


def test_unknown_mutation_state_requires_unknown_result_status() -> None:
    failure = OperationFailure(
        kind=FailureKind.LOAD,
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
