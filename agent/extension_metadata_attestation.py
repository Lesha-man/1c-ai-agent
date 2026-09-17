from __future__ import annotations

from time import perf_counter
from typing import Protocol

from tools.metadata import (
    AddAttributeRequest,
    AddTabularSectionAttributeRequest,
    MetadataAttestationResult,
    MetadataCapabilityManifest,
    MetadataEditResult,
    MetadataFailure,
    MetadataFailureKind,
    MetadataMutationRequest,
    MetadataOperationName,
    MetadataScalarKind,
    MetadataTools,
)
from tools.metadata_inspection import (
    MetadataInspection,
    MetadataInspectionError,
    MetadataInspectionRequest,
    MetadataMember,
    MetadataOwnership,
)
from tools.onec import (
    DEFAULT_CONTROLS,
    Diagnostic,
    MutationState,
    OperationControls,
    OperationStatus,
    Retryability,
)

_RequestKey = tuple[str, str, str, str, str]


class ExtensionMetadataInspectionWorkspace(Protocol):
    def inspect_metadata(self, request: MetadataInspectionRequest) -> MetadataInspection: ...


class IndependentlyInspectedExtensionMetadataTools:
    """Require independent BASE/EXTENSION evidence around a typed extension metadata edit."""

    def __init__(
        self,
        delegate: MetadataTools,
        workspace: ExtensionMetadataInspectionWorkspace,
    ) -> None:
        self._delegate = delegate
        self._workspace = workspace
        self._base_before: dict[_RequestKey, str] = {}

    def capabilities(self) -> MetadataCapabilityManifest:
        return self._delegate.capabilities()

    async def add_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataEditResult:
        return await self._edit(request, controls)

    async def add_tabular_section_attribute(
        self,
        request: AddTabularSectionAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataEditResult:
        return await self._edit(request, controls)

    async def attest_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataAttestationResult:
        return await self._attest(request, controls)

    async def attest_tabular_section_attribute(
        self,
        request: AddTabularSectionAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataAttestationResult:
        return await self._attest(request, controls)

    async def _edit(
        self,
        request: MetadataMutationRequest,
        controls: OperationControls,
    ) -> MetadataEditResult:
        started = perf_counter()
        key = _request_key(request)
        self._base_before.pop(key, None)
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _edit_failure(
                request,
                started,
                MetadataFailureKind.CANCELLED,
                "extension metadata edit cancelled before independent base inspection",
                status=OperationStatus.CANCELLED,
            )

        try:
            base = self._workspace.inspect_metadata(
                MetadataInspectionRequest(request.target, MetadataOwnership.BASE)
            )
        except (MetadataInspectionError, OSError, ValueError) as exc:
            return _edit_failure(
                request,
                started,
                MetadataFailureKind.SOURCE_VALIDATION,
                f"independent logical-base metadata inspection failed: {exc}",
            )

        base_error = _inspection_error(base, request, require_member=False)
        if base_error is not None:
            return _edit_failure(
                request,
                started,
                MetadataFailureKind.SOURCE_VALIDATION,
                base_error,
            )
        self._base_before[key] = base.provenance.source_sha256

        result = await _delegate_edit(self._delegate, request, controls)
        if not result.succeeded:
            self._base_before.pop(key, None)
        return result

    async def _attest(
        self,
        request: MetadataMutationRequest,
        controls: OperationControls,
    ) -> MetadataAttestationResult:
        started = perf_counter()
        key = _request_key(request)
        baseline_sha = self._base_before.pop(key, None)
        if baseline_sha is None:
            return _attestation_failure(
                request,
                started,
                (
                    "independent logical-base metadata baseline is unavailable "
                    "for extension attestation"
                ),
            )

        delegated = await _delegate_attest(self._delegate, request, controls)
        if not delegated.succeeded:
            return delegated
        assert delegated.attestation is not None

        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _attestation_failure(
                request,
                started,
                "extension metadata attestation cancelled before independent effective inspection",
                kind=MetadataFailureKind.CANCELLED,
                status=OperationStatus.CANCELLED,
            )

        try:
            base = self._workspace.inspect_metadata(
                MetadataInspectionRequest(request.target, MetadataOwnership.BASE)
            )
            extension = self._workspace.inspect_metadata(
                MetadataInspectionRequest(request.target, MetadataOwnership.EXTENSION)
            )
        except (MetadataInspectionError, OSError, ValueError) as exc:
            return _attestation_failure(
                request,
                started,
                f"independent effective metadata inspection failed: {exc}",
            )

        base_error = _inspection_error(base, request, require_member=False)
        if base_error is not None:
            return _attestation_failure(request, started, base_error)
        if base.provenance.source_sha256 != baseline_sha:
            return _attestation_failure(
                request,
                started,
                "logical base metadata changed during extension metadata execution",
            )

        extension_error = _inspection_error(extension, request, require_member=True)
        if extension_error is not None:
            return _attestation_failure(request, started, extension_error)
        if extension.provenance.source_sha256 != delegated.attestation.source_sha256:
            return _attestation_failure(
                request,
                started,
                (
                    "independent extension inspection and pinned metadata attestation "
                    "disagree on source SHA-256"
                ),
            )

        evidence = Diagnostic.bounded(
            "metadata.effective.attested",
            (
                f"target={request.target.reference}; "
                f"base_sha256={baseline_sha}; "
                f"extension_sha256={extension.provenance.source_sha256}; "
                "base_unchanged=true; extension_member_verified=true"
            ),
        )
        return MetadataAttestationResult(
            delegated.operation,
            OperationStatus.SUCCEEDED,
            max(0.0, perf_counter() - started),
            request,
            attestation=delegated.attestation,
            diagnostics=(*delegated.diagnostics, evidence),
        )


async def _delegate_edit(
    delegate: MetadataTools,
    request: MetadataMutationRequest,
    controls: OperationControls,
) -> MetadataEditResult:
    if isinstance(request, AddTabularSectionAttributeRequest):
        return await delegate.add_tabular_section_attribute(request, controls)
    return await delegate.add_attribute(request, controls)


async def _delegate_attest(
    delegate: MetadataTools,
    request: MetadataMutationRequest,
    controls: OperationControls,
) -> MetadataAttestationResult:
    if isinstance(request, AddTabularSectionAttributeRequest):
        return await delegate.attest_tabular_section_attribute(request, controls)
    return await delegate.attest_attribute(request, controls)


def _inspection_error(
    inspection: MetadataInspection,
    request: MetadataMutationRequest,
    *,
    require_member: bool,
) -> str | None:
    if inspection.ownership not in {MetadataOwnership.BASE, MetadataOwnership.EXTENSION}:
        return "independent metadata inspection returned an unsupported ownership"
    member, container_found, omission_possible = _requested_member(inspection, request)
    if not container_found:
        return "independent metadata inspection cannot find the requested tabular section"
    if require_member:
        if inspection.ownership is not MetadataOwnership.EXTENSION:
            return "effective metadata attestation expected extension-owned inspection evidence"
        if member is None:
            suffix = " (bounded inspection omitted relevant members)" if omission_possible else ""
            return (
                "independent extension metadata inspection cannot find the requested member"
                f"{suffix}"
            )
        if not _type_matches(member, request):
            return "independent extension metadata inspection found a different semantic type"
        return None

    if inspection.ownership is not MetadataOwnership.BASE:
        return "logical-base metadata attestation expected base-owned inspection evidence"
    if member is not None:
        return "requested metadata member already exists in logical base metadata"
    if omission_possible:
        return "independent base metadata inspection cannot prove requested member absence"
    return None


def _requested_member(
    inspection: MetadataInspection,
    request: MetadataMutationRequest,
) -> tuple[MetadataMember | None, bool, bool]:
    wanted = request.attribute.name.casefold()
    if isinstance(request, AddAttributeRequest):
        member = next(
            (item for item in inspection.attributes if item.name.casefold() == wanted),
            None,
        )
        return member, True, inspection.omitted_member_count > 0

    section = next(
        (
            item
            for item in inspection.tabular_sections
            if item.name.casefold() == request.tabular_section.casefold()
        ),
        None,
    )
    if section is None:
        return None, False, inspection.omitted_member_count > 0
    member = next(
        (item for item in section.attributes if item.name.casefold() == wanted),
        None,
    )
    return member, True, section.omitted_attribute_count > 0


def _type_matches(member: MetadataMember, request: MetadataMutationRequest) -> bool:
    summary = member.type_summary
    if summary is None:
        return False
    values: dict[str, str] = {}
    for chunk in summary.split(";"):
        if "=" not in chunk:
            continue
        key, value = chunk.strip().split("=", 1)
        values[key.casefold()] = value.strip()
    raw_type = values.get("type")
    if raw_type is None:
        return False
    scalar = raw_type.casefold().split(":")[-1]
    expected = request.attribute.value_type
    if expected.kind is MetadataScalarKind.STRING:
        return (
            scalar == "string"
            and expected.string_length is not None
            and values.get("length") == str(expected.string_length)
        )
    if expected.kind is MetadataScalarKind.NUMBER:
        return (
            scalar == "decimal"
            and expected.number_digits is not None
            and expected.number_fraction_digits is not None
            and values.get("digits") == str(expected.number_digits)
            and values.get("fractiondigits") == str(expected.number_fraction_digits)
        )
    return scalar == "boolean"


def _request_key(request: MetadataMutationRequest) -> _RequestKey:
    operation = _operation(request)
    tabular = (
        request.tabular_section if isinstance(request, AddTabularSectionAttributeRequest) else ""
    )
    return (
        operation.value,
        request.target.reference,
        tabular,
        request.attribute.name,
        request.attribute.value_type.upstream_spec,
    )


def _operation(request: MetadataMutationRequest) -> MetadataOperationName:
    return (
        MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE
        if isinstance(request, AddTabularSectionAttributeRequest)
        else MetadataOperationName.ADD_ATTRIBUTE
    )


def _edit_failure(
    request: MetadataMutationRequest,
    started: float,
    kind: MetadataFailureKind,
    message: str,
    *,
    status: OperationStatus = OperationStatus.FAILED,
) -> MetadataEditResult:
    return MetadataEditResult(
        _operation(request),
        status,
        max(0.0, perf_counter() - started),
        request,
        failure=MetadataFailure(
            kind,
            message[:4096],
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


def _attestation_failure(
    request: MetadataMutationRequest,
    started: float,
    message: str,
    *,
    kind: MetadataFailureKind = MetadataFailureKind.SOURCE_VALIDATION,
    status: OperationStatus = OperationStatus.FAILED,
) -> MetadataAttestationResult:
    return MetadataAttestationResult(
        _operation(request),
        status,
        max(0.0, perf_counter() - started),
        request,
        failure=MetadataFailure(
            kind,
            message[:4096],
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


__all__ = [
    "ExtensionMetadataInspectionWorkspace",
    "IndependentlyInspectedExtensionMetadataTools",
]
