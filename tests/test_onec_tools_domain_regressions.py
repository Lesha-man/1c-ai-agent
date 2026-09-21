import pytest

from tools.onec import (
    CapabilityName,
    FailureKind,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceKind,
    ResourceRef,
    Retryability,
)


def test_source_resource_ref_reuses_source_path_validation() -> None:
    for identifier in (
        "../outside.txt",
        "/absolute.txt",
        "CON.txt",
        "dir/module.bsl:payload",
        "dir/module.bsl ",
    ):
        with pytest.raises(ValueError):
            ResourceRef(ResourceKind.SOURCE_PATH, identifier)


def test_source_resource_ref_canonicalizes_portable_path() -> None:
    resource = ResourceRef(ResourceKind.SOURCE_PATH, r"dir\module.bsl")
    assert resource.identifier == "dir/module.bsl"


def test_metadata_resource_ref_reuses_configuration_target_validation() -> None:
    for identifier in (
        "Document..Order",
        "Document/Order",
        r"Document\Order",
        "Document.Order.Child/Path",
        "Document.Order.",
    ):
        with pytest.raises(ValueError):
            ResourceRef(ResourceKind.METADATA_OBJECT, identifier)


def test_metadata_resource_ref_canonicalizes_segments() -> None:
    resource = ResourceRef(ResourceKind.METADATA_OBJECT, " Document . Order . Form ")
    assert resource.identifier == "Document.Order.Form"


def test_operation_result_rejects_mismatched_domain_failure_kind() -> None:
    for operation, failure_kind in (
        (CapabilityName.READ_TEXT, FailureKind.DATABASE_UPDATE),
        (CapabilityName.DUMP_OBJECTS, FailureKind.ACCEPTANCE_TEST),
        (CapabilityName.RUN_TEST, FailureKind.LOAD),
    ):
        with pytest.raises(ValueError):
            OperationResult[None](
                operation=operation,
                status=OperationStatus.FAILED,
                duration_seconds=0,
                scope=OperationScope.full(),
                failure=OperationFailure(
                    kind=failure_kind,
                    message="mismatched domain failure",
                    retryability=(
                        Retryability.NEVER
                        if failure_kind is FailureKind.ACCEPTANCE_TEST
                        else Retryability.SAFE
                    ),
                ),
            )


def test_operation_result_accepts_matching_domain_failure_kind() -> None:
    for operation, failure_kind in (
        (CapabilityName.DUMP_OBJECTS, FailureKind.DUMP),
        (CapabilityName.LOAD_CHANGES, FailureKind.LOAD),
        (CapabilityName.CHECK_CONFIGURATION, FailureKind.CONFIGURATION_CHECK),
        (CapabilityName.UPDATE_DATABASE, FailureKind.DATABASE_UPDATE),
        (CapabilityName.RUN_TEST, FailureKind.ACCEPTANCE_TEST),
    ):
        retryability = (
            Retryability.NEVER
            if failure_kind in {FailureKind.CONFIGURATION_CHECK, FailureKind.ACCEPTANCE_TEST}
            else Retryability.SAFE
        )
        result = OperationResult[None](
            operation=operation,
            status=OperationStatus.FAILED,
            duration_seconds=0,
            scope=OperationScope.full(),
            failure=OperationFailure(
                kind=failure_kind,
                message="matching domain failure",
                retryability=retryability,
            ),
        )
        assert result.failure is not None
        assert result.failure.kind is failure_kind


def test_cross_cutting_failure_kind_remains_operation_agnostic() -> None:
    result = OperationResult[None](
        operation=CapabilityName.READ_TEXT,
        status=OperationStatus.FAILED,
        duration_seconds=0,
        scope=OperationScope.full(),
        failure=OperationFailure(
            kind=FailureKind.TIMEOUT,
            message="read timed out",
            retryability=Retryability.SAFE,
        ),
    )
    assert result.failure is not None
    assert result.failure.kind is FailureKind.TIMEOUT
