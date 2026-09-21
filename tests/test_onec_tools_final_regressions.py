from __future__ import annotations

import pytest

from tools.onec import (
    Capability,
    CapabilityName,
    EvidenceKind,
    EvidenceRef,
    FailureKind,
    MutationEffect,
    MutationState,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    Retryability,
    SourcePath,
    TextSnapshot,
)


def test_successful_load_requires_authoritative_evidence() -> None:
    with pytest.raises(ValueError, match="successful load_changes requires"):
        OperationResult[None](
            operation=CapabilityName.LOAD_CHANGES,
            status=OperationStatus.SUCCEEDED,
            duration_seconds=0.1,
            scope=OperationScope.full(),
        )

    result = OperationResult[None](
        operation=CapabilityName.LOAD_CHANGES,
        status=OperationStatus.SUCCEEDED,
        duration_seconds=0.1,
        scope=OperationScope.full(),
        evidence=(
            EvidenceRef(
                evidence_id="load-result",
                kind=EvidenceKind.NATIVE_RESULT,
                location="artifacts/load-result.json",
            ),
        ),
    )
    assert result.succeeded


@pytest.mark.parametrize(
    ("name", "required_effect"),
    [
        (CapabilityName.WRITE_TEXT, MutationEffect.WORKSPACE),
        (CapabilityName.DUMP_OBJECTS, MutationEffect.WORKSPACE),
        (CapabilityName.LOAD_CHANGES, MutationEffect.INFOBASE),
        (CapabilityName.UPDATE_DATABASE, MutationEffect.INFOBASE),
        (CapabilityName.RUN_TEST, MutationEffect.INFOBASE),
    ],
)
def test_mutating_capabilities_reject_read_only_manifest_declarations(
    name: CapabilityName, required_effect: MutationEffect
) -> None:
    with pytest.raises(ValueError, match="intrinsic mutation effect"):
        Capability(
            name=name,
            available=True,
            mutation_effect=MutationEffect.READ_ONLY,
            supports_partial=False,
            requires_baseline=False,
            supports_cancellation=True,
        )

    capability = Capability(
        name=name,
        available=True,
        mutation_effect=required_effect,
        supports_partial=False,
        requires_baseline=False,
        supports_cancellation=True,
    )
    assert capability.mutation_effect is required_effect


@pytest.mark.parametrize(
    "name",
    [
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
        CapabilityName.CHECK_CONFIGURATION,
    ],
)
def test_intrinsically_read_only_capabilities_reject_mutating_manifest_effects(
    name: CapabilityName,
) -> None:
    with pytest.raises(ValueError, match="intrinsic mutation effect"):
        Capability(
            name=name,
            available=True,
            mutation_effect=MutationEffect.INFOBASE,
            supports_partial=False,
            requires_baseline=False,
            supports_cancellation=True,
        )


@pytest.mark.parametrize(
    "operation",
    [
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
        CapabilityName.CHECK_CONFIGURATION,
    ],
)
def test_read_only_operation_failures_cannot_report_mutation(
    operation: CapabilityName,
) -> None:
    failure = OperationFailure(
        kind=FailureKind.INTERNAL,
        message="internal failure",
        retryability=Retryability.NEVER,
        mutation_state=MutationState.MUTATED,
    )
    with pytest.raises(ValueError, match="read-only"):
        OperationResult[None](
            operation=operation,
            status=OperationStatus.FAILED,
            duration_seconds=0.1,
            scope=OperationScope.full(),
            failure=failure,
        )


def test_read_only_operation_cannot_report_unknown_mutation_state() -> None:
    failure = OperationFailure(
        kind=FailureKind.UNKNOWN_STATE,
        message="response was lost",
        retryability=Retryability.AFTER_RECONCILIATION,
        mutation_state=MutationState.UNKNOWN,
    )
    with pytest.raises(ValueError, match="read-only"):
        OperationResult[None](
            operation=CapabilityName.READ_TEXT,
            status=OperationStatus.UNKNOWN,
            duration_seconds=0.1,
            scope=OperationScope.full(),
            failure=failure,
        )


def test_text_snapshot_validates_and_normalizes_sha256() -> None:
    digest = "A" * 64
    snapshot = TextSnapshot(SourcePath("module.bsl"), "content", sha256=digest)
    assert snapshot.sha256 == digest.lower()

    with pytest.raises(ValueError, match="64 hexadecimal"):
        TextSnapshot(SourcePath("module.bsl"), "content", sha256="not-a-digest")
