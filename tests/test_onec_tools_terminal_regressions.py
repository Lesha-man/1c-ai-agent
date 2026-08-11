from datetime import datetime, timedelta, tzinfo
from math import isfinite

import pytest

from tools.onec import (
    DEFAULT_CONTROLS,
    DEFAULT_OPERATION_TIMEOUT_SECONDS,
    FailureKind,
    MutationState,
    OperationControls,
    OperationFailure,
    Retryability,
)


class UndefinedOffsetTimezone(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return "undefined-offset"


@pytest.mark.parametrize(
    "kind",
    [
        FailureKind.INVALID_INPUT,
        FailureKind.CAPABILITY_UNAVAILABLE,
        FailureKind.SOURCE_VALIDATION,
    ],
)
def test_terminal_failure_kinds_are_non_retryable_and_non_mutating(kind: FailureKind) -> None:
    with pytest.raises(ValueError):
        OperationFailure(
            kind=kind,
            message="terminal failure",
            retryability=Retryability.SAFE,
        )

    with pytest.raises(ValueError):
        OperationFailure(
            kind=kind,
            message="terminal failure",
            retryability=Retryability.NEVER,
            mutation_state=MutationState.MUTATED,
        )

    failure = OperationFailure(
        kind=kind,
        message="terminal failure",
        retryability=Retryability.NEVER,
    )
    assert failure.retryability is Retryability.NEVER
    assert failure.mutation_state is MutationState.NOT_MUTATED


@pytest.mark.parametrize(
    "kind",
    [FailureKind.PLATFORM_STARTUP, FailureKind.TOOL_STARTUP],
)
def test_startup_failures_are_non_mutating_but_may_be_retryable(kind: FailureKind) -> None:
    with pytest.raises(ValueError):
        OperationFailure(
            kind=kind,
            message="startup failure",
            retryability=Retryability.SAFE,
            mutation_state=MutationState.MUTATED,
        )

    failure = OperationFailure(
        kind=kind,
        message="startup failure",
        retryability=Retryability.SAFE,
    )
    assert failure.retryability is Retryability.SAFE
    assert failure.mutation_state is MutationState.NOT_MUTATED


def test_default_controls_bound_operation_lifetime() -> None:
    assert DEFAULT_CONTROLS.timeout_seconds == DEFAULT_OPERATION_TIMEOUT_SECONDS
    assert DEFAULT_CONTROLS.timeout_seconds is not None
    assert isfinite(DEFAULT_CONTROLS.timeout_seconds)
    assert DEFAULT_CONTROLS.timeout_seconds > 0


def test_deadline_requires_defined_utc_offset() -> None:
    deadline = datetime(2026, 8, 11, 12, 0, tzinfo=UndefinedOffsetTimezone())
    with pytest.raises(ValueError):
        OperationControls(deadline=deadline)
