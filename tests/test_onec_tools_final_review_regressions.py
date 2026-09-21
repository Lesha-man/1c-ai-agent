from __future__ import annotations

import pytest

import tools.onec as onec_tools
from tools.onec import (
    CapabilityName,
    EvidenceKind,
    EvidenceRef,
    FailureKind,
    MutationEffect,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    Retryability,
)


def test_successful_configuration_check_requires_authoritative_evidence() -> None:
    with pytest.raises(ValueError, match="successful check_configuration requires"):
        OperationResult[None](
            operation=CapabilityName.CHECK_CONFIGURATION,
            status=OperationStatus.SUCCEEDED,
            duration_seconds=0.1,
            scope=OperationScope.full(),
        )

    result = OperationResult[None](
        operation=CapabilityName.CHECK_CONFIGURATION,
        status=OperationStatus.SUCCEEDED,
        duration_seconds=0.1,
        scope=OperationScope.full(),
        evidence=(
            EvidenceRef(
                evidence_id="configuration-check",
                kind=EvidenceKind.NATIVE_RESULT,
                location="artifacts/configuration-check.json",
            ),
        ),
    )
    assert result.succeeded


def test_cancelled_and_verification_failures_cannot_be_safe_retries() -> None:
    for kind in (
        FailureKind.CANCELLED,
        FailureKind.CONFIGURATION_CHECK,
        FailureKind.ACCEPTANCE_TEST,
    ):
        with pytest.raises(ValueError, match="Retryability.NEVER"):
            OperationFailure(
                kind=kind,
                message="operation did not complete successfully",
                retryability=Retryability.SAFE,
            )

        failure = OperationFailure(
            kind=kind,
            message="operation did not complete successfully",
            retryability=Retryability.NEVER,
        )
        assert failure.retryability is Retryability.NEVER


def test_read_only_capability_set_is_derived_from_intrinsic_effects() -> None:
    expected = frozenset(
        name
        for name, effect in onec_tools._INTRINSIC_CAPABILITY_EFFECT.items()
        if effect is MutationEffect.READ_ONLY
    )
    assert onec_tools._READ_ONLY_CAPABILITIES == expected
