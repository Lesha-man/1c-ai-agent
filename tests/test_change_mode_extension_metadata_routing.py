from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from agent.change_policy import MutationTarget
from integrations.cc_1c_skills.extension_metadata import (
    ExtensionMetadataMaterializationFailure,
    ExtensionMetadataMaterializationFailureKind,
    ExtensionMetadataMaterializationReceipt,
    ExtensionMetadataMaterializationResult,
)
from integrations.change_mode_tools import ChangeModeOneCTools, ExtensionMetadataMaterializer
from integrations.extension_metadata_policy import ExtensionMetadataBinding
from integrations.extension_metadata_target import ExtensionMetadataTargetBinding
from integrations.extension_scoped_workspace import ExtensionScopedRuntimeWorkspace
from integrations.onec_extension import OneCExtensionAdapter
from integrations.runtime_tools import ProductOneCTools
from tools.metadata import MetadataOperationName, MetadataToolProvenance
from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    MutationState,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
    SourcePath,
)
from tools.workspace import WorkspacePath

BASE_UUID = "11111111-1111-1111-1111-111111111111"
EXT_UUID = "22222222-2222-2222-2222-222222222222"
TARGET = ConfigurationTarget("Catalog", "GoldenItem")
SOURCE = WorkspacePath("Catalogs/GoldenItem.xml")
BASE_SHA = "1" * 64
EXT_SHA = "2" * 64


class FakeMaterializer:
    def __init__(self, result: ExtensionMetadataMaterializationResult) -> None:
        self.result = result
        self.calls = 0

    async def ensure_adopted(
        self, *args: Any, **kwargs: Any
    ) -> ExtensionMetadataMaterializationResult:
        del args, kwargs
        self.calls += 1
        return self.result


class FakeExtension:
    def __init__(self) -> None:
        self.dump_calls = 0

    async def dump_objects(
        self,
        targets: Any,
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        del controls
        self.dump_calls += 1
        return OperationResult(
            CapabilityName.DUMP_OBJECTS,
            OperationStatus.SUCCEEDED,
            0.01,
            scope,
            value=tuple(SourcePath("Catalogs/GoldenItem.xml") for _ in targets),
            affected_resources=scope.resources,
        )


def _workspace(tmp_path: Path) -> ExtensionScopedRuntimeWorkspace:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir()
    extension.mkdir()
    workspace = ExtensionScopedRuntimeWorkspace(
        base,
        extension,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )
    workspace.bind_target(MutationTarget.EXTENSION)
    return workspace


def _durable() -> ExtensionMetadataTargetBinding:
    return ExtensionMetadataTargetBinding(
        MetadataOperationName.ADD_ATTRIBUTE,
        TARGET,
        SOURCE,
        BASE_SHA,
        BASE_UUID,
    )


def _concrete() -> ExtensionMetadataBinding:
    return ExtensionMetadataBinding(
        TARGET,
        SOURCE,
        BASE_SHA,
        EXT_SHA,
        BASE_UUID,
        EXT_UUID,
    )


def _receipt(*, created: bool) -> ExtensionMetadataMaterializationReceipt:
    return ExtensionMetadataMaterializationReceipt(
        _concrete(),
        created,
        "3" * 64,
        "4" * 64,
        "5" * 64 if created else "4" * 64,
        MetadataToolProvenance(
            "Nikolay-Shirokov/cc-1c-skills",
            "f" * 40,
            "cfe-borrow",
            ".claude/skills/cfe-borrow/scripts/cfe-borrow.ps1",
            "6" * 64,
        ),
    )


def _tools(
    tmp_path: Path, materializer: FakeMaterializer, extension: FakeExtension
) -> ChangeModeOneCTools:
    workspace = _workspace(tmp_path)
    return ChangeModeOneCTools(
        cast(ProductOneCTools, object()),
        cast(OneCExtensionAdapter, extension),
        workspace,
        extension_metadata_materializer=cast(ExtensionMetadataMaterializer, materializer),
        extension_metadata_binding=lambda target: _durable() if target == TARGET else None,
    )


@pytest.mark.asyncio
async def test_first_extension_metadata_dump_materializes_without_designer_redump(
    tmp_path: Path,
) -> None:
    materializer = FakeMaterializer(
        ExtensionMetadataMaterializationResult(
            OperationStatus.SUCCEEDED,
            0.01,
            TARGET,
            receipt=_receipt(created=True),
        )
    )
    extension = FakeExtension()
    tools = _tools(tmp_path, materializer, extension)
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await tools.dump_objects((TARGET,), scope)

    assert result.succeeded
    assert result.value == (SourcePath(SOURCE.value),)
    assert result.affected_resources == scope.resources
    assert any(item.code == "extension.metadata.materialized" for item in result.diagnostics)
    assert materializer.calls == 1
    assert extension.dump_calls == 0


@pytest.mark.asyncio
async def test_existing_adopted_metadata_uses_authoritative_designer_dump(tmp_path: Path) -> None:
    materializer = FakeMaterializer(
        ExtensionMetadataMaterializationResult(
            OperationStatus.SUCCEEDED,
            0.01,
            TARGET,
            receipt=_receipt(created=False),
        )
    )
    extension = FakeExtension()
    tools = _tools(tmp_path, materializer, extension)
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await tools.dump_objects((TARGET,), scope)

    assert result.succeeded
    assert materializer.calls == 1
    assert extension.dump_calls == 1
    assert not any(item.code == "extension.metadata.materialized" for item in result.diagnostics)


@pytest.mark.asyncio
async def test_mutated_materialization_validation_failure_keeps_mutation_state(
    tmp_path: Path,
) -> None:
    materializer = FakeMaterializer(
        ExtensionMetadataMaterializationResult(
            OperationStatus.FAILED,
            0.01,
            TARGET,
            failure=ExtensionMetadataMaterializationFailure(
                ExtensionMetadataMaterializationFailureKind.SOURCE_VALIDATION,
                "base source changed unexpectedly",
                Retryability.AFTER_RECONCILIATION,
                MutationState.MUTATED,
            ),
        )
    )
    extension = FakeExtension()
    tools = _tools(tmp_path, materializer, extension)
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await tools.dump_objects((TARGET,), scope)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.DUMP
    assert result.failure.mutation_state is MutationState.MUTATED
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert result.affected_resources == scope.resources
    assert extension.dump_calls == 0
