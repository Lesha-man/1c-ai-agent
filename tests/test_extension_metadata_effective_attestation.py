from __future__ import annotations

from typing import cast

import pytest

from agent.extension_metadata_attestation import (
    ExtensionMetadataInspectionWorkspace,
    IndependentlyInspectedExtensionMetadataTools,
)
from agent.metadata_plan_executor import MetadataPlanExecutor
from tools.metadata import (
    AddAttributeRequest,
    AddTabularSectionAttributeRequest,
    MetadataAttributeAttestation,
    MetadataAttributeDefinition,
    MetadataAttributeType,
    MetadataAttestationResult,
    MetadataCapabilityManifest,
    MetadataEditReceipt,
    MetadataEditResult,
    MetadataOperationName,
    MetadataToolProvenance,
    MetadataTools,
    metadata_root_source_path,
)
from tools.metadata_inspection import (
    MetadataInspection,
    MetadataInspectionProvenance,
    MetadataInspectionRequest,
    MetadataMember,
    MetadataMemberKind,
    MetadataObjectKind,
    MetadataOwnership,
    MetadataTabularSection,
)
from tools.onec import (
    ConfigurationTarget,
    DEFAULT_CONTROLS,
    OneCTools,
    OperationControls,
    OperationStatus,
    SourcePath,
)
from tools.workspace import Workspace

_TARGET = ConfigurationTarget("Catalog", "Products")
_BASE_SHA = "1" * 64
_EXTENSION_SHA = "2" * 64
_TOOL_ATTESTATION = "metadata-tool:sha256:" + "3" * 64


class _DelegateMetadata:
    def capabilities(self) -> MetadataCapabilityManifest:
        return MetadataCapabilityManifest(())

    async def add_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataEditResult:
        del controls
        return _edit_result(request)

    async def add_tabular_section_attribute(
        self,
        request: AddTabularSectionAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataEditResult:
        del controls
        return _edit_result(request)

    async def attest_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataAttestationResult:
        del controls
        return _attestation_result(request)

    async def attest_tabular_section_attribute(
        self,
        request: AddTabularSectionAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataAttestationResult:
        del controls
        return _attestation_result(request)


class _InspectionWorkspace:
    def __init__(
        self,
        *,
        base_sha: str = _BASE_SHA,
        extension_sha: str = _EXTENSION_SHA,
        extension_type: str = "Type=xs:string; Length=40; AllowedLength=Variable",
        tabular: bool = False,
    ) -> None:
        self.base_sha = base_sha
        self.extension_sha = extension_sha
        self.extension_type = extension_type
        self.tabular = tabular
        self.base_calls = 0

    def inspect_metadata(self, request: MetadataInspectionRequest) -> MetadataInspection:
        assert request.ownership is not None
        if request.ownership is MetadataOwnership.BASE:
            self.base_calls += 1
            sha = self.base_sha
            member = None
        else:
            sha = self.extension_sha
            member = MetadataMember(
                "AgentField",
                MetadataMemberKind.ATTRIBUTE,
                self.extension_type,
            )
        provenance = MetadataInspectionProvenance(
            SourcePath("Catalogs/Products.xml"),
            f"test:{request.ownership.value}",
            sha,
        )
        if self.tabular:
            return MetadataInspection(
                target=request.target,
                object_kind=MetadataObjectKind.CATALOG,
                ownership=request.ownership,
                provenance=provenance,
                tabular_sections=(
                    MetadataTabularSection(
                        "Rows",
                        () if member is None else (member,),
                    ),
                ),
            )
        return MetadataInspection(
            target=request.target,
            object_kind=MetadataObjectKind.CATALOG,
            ownership=request.ownership,
            provenance=provenance,
            attributes=() if member is None else (member,),
        )


class _DriftingBaseWorkspace(_InspectionWorkspace):
    def inspect_metadata(self, request: MetadataInspectionRequest) -> MetadataInspection:
        if request.ownership is MetadataOwnership.BASE and self.base_calls == 1:
            self.base_sha = "4" * 64
        return super().inspect_metadata(request)


class _WorkspaceWithInspection:
    def inspect_metadata(self, request: MetadataInspectionRequest) -> MetadataInspection:
        raise AssertionError(f"not executed in constructor wiring test: {request}")


class _PlainWorkspace:
    pass


def _attribute_request() -> AddAttributeRequest:
    return AddAttributeRequest(
        _TARGET,
        MetadataAttributeDefinition("AgentField", MetadataAttributeType.string(40)),
    )


def _tabular_request() -> AddTabularSectionAttributeRequest:
    return AddTabularSectionAttributeRequest(
        _TARGET,
        "Rows",
        MetadataAttributeDefinition("AgentField", MetadataAttributeType.number(10, 2)),
    )


def _edit_result(
    request: AddAttributeRequest | AddTabularSectionAttributeRequest,
) -> MetadataEditResult:
    operation = (
        MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE
        if isinstance(request, AddTabularSectionAttributeRequest)
        else MetadataOperationName.ADD_ATTRIBUTE
    )
    tabular = (
        request.tabular_section
        if isinstance(request, AddTabularSectionAttributeRequest)
        else None
    )
    return MetadataEditResult(
        operation,
        OperationStatus.SUCCEEDED,
        0.0,
        request,
        receipt=MetadataEditReceipt(
            request.target,
            request.attribute,
            metadata_root_source_path(request.target),
            "5" * 64,
            _EXTENSION_SHA,
            _provenance(),
            tabular_section=tabular,
        ),
    )


def _attestation_result(
    request: AddAttributeRequest | AddTabularSectionAttributeRequest,
) -> MetadataAttestationResult:
    operation = (
        MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE
        if isinstance(request, AddTabularSectionAttributeRequest)
        else MetadataOperationName.ADD_ATTRIBUTE
    )
    tabular = (
        request.tabular_section
        if isinstance(request, AddTabularSectionAttributeRequest)
        else None
    )
    return MetadataAttestationResult(
        operation,
        OperationStatus.SUCCEEDED,
        0.0,
        request,
        attestation=MetadataAttributeAttestation(
            request.target,
            request.attribute,
            metadata_root_source_path(request.target),
            _EXTENSION_SHA,
            _TOOL_ATTESTATION,
            tabular_section=tabular,
        ),
    )


def _provenance() -> MetadataToolProvenance:
    return MetadataToolProvenance(
        "https://example.invalid/cc-1c-skills",
        "6" * 40,
        "meta-edit",
        "scripts/meta-edit.ps1",
        "7" * 64,
    )


@pytest.mark.asyncio
async def test_independent_extension_attestation_proves_base_unchanged_and_member_type() -> None:
    request = _attribute_request()
    workspace = _InspectionWorkspace()
    tools = IndependentlyInspectedExtensionMetadataTools(
        cast(MetadataTools, _DelegateMetadata()),
        cast(ExtensionMetadataInspectionWorkspace, workspace),
    )

    edited = await tools.add_attribute(request)
    attested = await tools.attest_attribute(request)

    assert edited.succeeded
    assert attested.succeeded
    assert attested.attestation is not None
    assert attested.attestation.source_sha256 == _EXTENSION_SHA
    assert any(item.code == "metadata.effective.attested" for item in attested.diagnostics)
    assert workspace.base_calls == 2


@pytest.mark.asyncio
async def test_independent_extension_attestation_rejects_logical_base_drift() -> None:
    request = _attribute_request()
    workspace = _DriftingBaseWorkspace()
    tools = IndependentlyInspectedExtensionMetadataTools(
        cast(MetadataTools, _DelegateMetadata()),
        cast(ExtensionMetadataInspectionWorkspace, workspace),
    )

    edited = await tools.add_attribute(request)
    attested = await tools.attest_attribute(request)

    assert edited.succeeded
    assert not attested.succeeded
    assert attested.failure is not None
    assert "logical base metadata changed" in attested.failure.message


@pytest.mark.asyncio
async def test_independent_extension_attestation_rejects_semantic_type_mismatch() -> None:
    request = _attribute_request()
    workspace = _InspectionWorkspace(extension_type="Type=xs:string; Length=41")
    tools = IndependentlyInspectedExtensionMetadataTools(
        cast(MetadataTools, _DelegateMetadata()),
        cast(ExtensionMetadataInspectionWorkspace, workspace),
    )

    edited = await tools.add_attribute(request)
    attested = await tools.attest_attribute(request)

    assert edited.succeeded
    assert not attested.succeeded
    assert attested.failure is not None
    assert "different semantic type" in attested.failure.message


@pytest.mark.asyncio
async def test_independent_extension_attestation_covers_tabular_section_attribute() -> None:
    request = _tabular_request()
    workspace = _InspectionWorkspace(
        extension_type="Type=xs:decimal; Digits=10; FractionDigits=2; AllowedSign=Any",
        tabular=True,
    )
    tools = IndependentlyInspectedExtensionMetadataTools(
        cast(MetadataTools, _DelegateMetadata()),
        cast(ExtensionMetadataInspectionWorkspace, workspace),
    )

    edited = await tools.add_tabular_section_attribute(request)
    attested = await tools.attest_tabular_section_attribute(request)

    assert edited.succeeded
    assert attested.succeeded
    assert attested.attestation is not None
    assert attested.attestation.tabular_section == "Rows"


def test_metadata_plan_executor_wraps_only_inspection_capable_extension_workspace() -> None:
    metadata = cast(MetadataTools, _DelegateMetadata())
    platform = cast(OneCTools, object())

    extension_executor = MetadataPlanExecutor(
        metadata,
        platform,
        cast(Workspace, _WorkspaceWithInspection()),
    )
    plain_executor = MetadataPlanExecutor(
        metadata,
        platform,
        cast(Workspace, _PlainWorkspace()),
    )

    assert isinstance(
        extension_executor._delegate._metadata_tools,
        IndependentlyInspectedExtensionMetadataTools,
    )
    assert plain_executor._delegate._metadata_tools is metadata
