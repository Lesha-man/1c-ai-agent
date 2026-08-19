from __future__ import annotations

import hashlib
from pathlib import Path
from typing import cast

import pytest

from integrations.runtime_tools import ProductOneCTools
from tools.metadata_inspection import (
    MetadataInspection,
    MetadataInspectionProvenance,
    MetadataInspectionRequest,
    MetadataObjectKind,
    MetadataOwnership,
)
from tools.onec import (
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    Diagnostic,
    FailureKind,
    MutationEffect,
    MutationState,
    OneCTools,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
    SourcePath,
)
from tools.workspace import Workspace


class _ScopedWorkspace:
    def __init__(self, extension_root: Path) -> None:
        self.extension_root = extension_root
        self.workspace_id = "scoped-v1.base-id.extension-id"


class _BaseInspection:
    def __init__(self, *, contains_target: bool) -> None:
        self.contains_target = contains_target
        self.calls: list[MetadataInspectionRequest] = []

    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            (
                Capability(
                    CapabilityName.INSPECT_METADATA,
                    True,
                    MutationEffect.READ_ONLY,
                    True,
                    False,
                    True,
                ),
            )
        )

    async def inspect_metadata(
        self,
        request: MetadataInspectionRequest,
        controls: OperationControls,
    ) -> OperationResult[MetadataInspection]:
        del controls
        self.calls.append(request)
        scope = OperationScope.partial((ResourceRef.from_target(request.target),))
        if not self.contains_target:
            return OperationResult(
                CapabilityName.INSPECT_METADATA,
                OperationStatus.FAILED,
                0.0,
                scope,
                diagnostics=(Diagnostic.bounded("metadata.not_found", "base target absent"),),
                failure=OperationFailure(
                    FailureKind.SOURCE_VALIDATION,
                    "base target absent",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        return OperationResult(
            CapabilityName.INSPECT_METADATA,
            OperationStatus.SUCCEEDED,
            0.0,
            scope,
            value=MetadataInspection(
                target=request.target,
                object_kind=MetadataObjectKind.CATALOG,
                ownership=MetadataOwnership.BASE,
                provenance=MetadataInspectionProvenance(
                    SourcePath("Catalogs/Items.xml"),
                    "base-revision",
                    hashlib.sha256(b"base").hexdigest(),
                ),
            ),
        )


class _UnusedCli:
    pass


def _write_extension_catalog(root: Path) -> None:
    path = root / "Catalogs" / "Items.xml"
    path.parent.mkdir(parents=True)
    path.write_text(
        "<MetaDataObject><Catalog><Properties><Name>Items</Name></Properties>"
        "<ChildObjects /></Catalog></MetaDataObject>",
        encoding="utf-8",
    )


def _tools(
    tmp_path: Path,
    *,
    base_contains_target: bool,
) -> tuple[ProductOneCTools, _BaseInspection]:
    extension_root = tmp_path / "extension"
    extension_root.mkdir()
    _write_extension_catalog(extension_root)
    base = _BaseInspection(contains_target=base_contains_target)
    workspace = _ScopedWorkspace(extension_root)
    return (
        ProductOneCTools(
            mcp=cast(OneCTools, base),
            cli=cast(OneCTools, _UnusedCli()),
            workspace=cast(Workspace, workspace),
        ),
        base,
    )


@pytest.mark.asyncio
async def test_product_runtime_can_authoritatively_inspect_task_owned_extension(
    tmp_path: Path,
) -> None:
    tools, base = _tools(tmp_path, base_contains_target=True)
    request = MetadataInspectionRequest(
        ConfigurationTarget("Catalog", "Items"),
        MetadataOwnership.EXTENSION,
    )

    result = await tools.inspect_metadata(
        request,
        OperationControls(timeout_seconds=1.0),
    )

    assert result.succeeded
    assert result.value is not None
    assert result.value.ownership is MetadataOwnership.EXTENSION
    assert result.value.provenance.source_path.value == "Catalogs/Items.xml"
    assert result.value.provenance.source_revision.startswith("extension:")
    assert base.calls == []


@pytest.mark.asyncio
async def test_unpinned_target_present_in_base_and_extension_fails_closed_as_ambiguous(
    tmp_path: Path,
) -> None:
    tools, base = _tools(tmp_path, base_contains_target=True)
    request = MetadataInspectionRequest(ConfigurationTarget("Catalog", "Items"))

    result = await tools.inspect_metadata(
        request,
        OperationControls(timeout_seconds=1.0),
    )

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert [item.code for item in result.diagnostics] == ["metadata.ambiguous"]
    assert base.calls[0].ownership is MetadataOwnership.BASE


@pytest.mark.asyncio
async def test_unpinned_target_present_only_in_extension_returns_extension_identity(
    tmp_path: Path,
) -> None:
    tools, base = _tools(tmp_path, base_contains_target=False)
    request = MetadataInspectionRequest(ConfigurationTarget("Catalog", "Items"))

    result = await tools.inspect_metadata(
        request,
        OperationControls(timeout_seconds=1.0),
    )

    assert result.succeeded
    assert result.value is not None
    assert result.value.ownership is MetadataOwnership.EXTENSION
    assert base.calls[0].ownership is MetadataOwnership.BASE
