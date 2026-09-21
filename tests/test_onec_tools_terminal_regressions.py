from datetime import UTC, datetime, timedelta, tzinfo
from math import isfinite

import pytest

from tools.onec import (
    DEFAULT_CONTROLS,
    DEFAULT_OPERATION_TIMEOUT_SECONDS,
    MAX_DIAGNOSTIC_CODE_CHARS,
    Diagnostic,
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


def test_terminal_failure_kinds_are_non_retryable_and_non_mutating() -> None:
    for kind in (
        FailureKind.INVALID_INPUT,
        FailureKind.CAPABILITY_UNAVAILABLE,
        FailureKind.SOURCE_VALIDATION,
    ):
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


def test_startup_failures_are_non_mutating_but_may_be_retryable() -> None:
    for kind in (FailureKind.PLATFORM_STARTUP, FailureKind.TOOL_STARTUP):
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


def test_all_default_constructed_controls_bound_operation_lifetime() -> None:
    controls = OperationControls()
    assert controls.timeout_seconds == DEFAULT_OPERATION_TIMEOUT_SECONDS
    assert DEFAULT_CONTROLS == controls
    assert controls.timeout_seconds is not None
    assert isfinite(controls.timeout_seconds)
    assert controls.timeout_seconds > 0


def test_controls_cannot_remove_all_lifetime_bounds() -> None:
    with pytest.raises(ValueError):
        OperationControls(timeout_seconds=None)

    deadline = datetime(2026, 8, 11, 12, 0, tzinfo=UTC)
    controls = OperationControls(timeout_seconds=None, deadline=deadline)
    assert controls.timeout_seconds is None
    assert controls.deadline == deadline


def test_deadline_requires_defined_utc_offset() -> None:
    deadline = datetime(2026, 8, 11, 12, 0, tzinfo=UndefinedOffsetTimezone())
    with pytest.raises(ValueError):
        OperationControls(deadline=deadline)


def test_diagnostic_code_has_direct_and_bounded_limits() -> None:
    long_code = "c" * (MAX_DIAGNOSTIC_CODE_CHARS + 10)
    with pytest.raises(ValueError):
        Diagnostic(code=long_code, message="message")

    diagnostic = Diagnostic.bounded(long_code, "message")
    assert len(diagnostic.code) == MAX_DIAGNOSTIC_CODE_CHARS
    assert diagnostic.truncated
