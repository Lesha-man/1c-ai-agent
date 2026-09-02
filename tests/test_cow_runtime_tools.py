from __future__ import annotations

from typing import cast

import pytest

from integrations.cow_runtime_tools import CopyOnWriteProductOneCTools
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    OneCTools,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)
from tools.workspace import Workspace, WorkspacePath


class _RecordingWorkspace:
    def __init__(self) -> None:
        self.calls: list[tuple[str, WorkspacePath]] = []

    def prepare_mutation(self, path: WorkspacePath) -> None:
        self.calls.append(("path", path))

    def prepare_mutation_root(self, root: WorkspacePath) -> None:
        self.calls.append(("root", root))


class _DumpTools:
    async def dump_objects(
        self,
        targets: tuple[ConfigurationTarget, ...],
        scope: OperationScope,
        controls: object,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        del targets, controls
        return OperationResult(
            CapabilityName.DUMP_OBJECTS,
            OperationStatus.SUCCEEDED,
            0.0,
            scope,
            value=(SourcePath("Catalogs/Items.xml"),),
        )


@pytest.mark.asyncio
async def test_cow_dump_prepares_root_xml_as_path_and_descendants_as_root() -> None:
    workspace = _RecordingWorkspace()
    mcp = _DumpTools()
    tools = CopyOnWriteProductOneCTools(
        mcp=cast(OneCTools, mcp),
        cli=cast(OneCTools, object()),
        workspace=cast(Workspace, workspace),
    )
    target = ConfigurationTarget("Catalog", "Items")
    scope = OperationScope.partial((ResourceRef.from_target(target),))

    result = await tools.dump_objects((target,), scope)

    assert result.succeeded
    assert workspace.calls == [
        ("path", WorkspacePath("Catalogs/Items.xml")),
        ("root", WorkspacePath("Catalogs/Items")),
    ]
