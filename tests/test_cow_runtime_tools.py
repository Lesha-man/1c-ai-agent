from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import cast

import pytest

from integrations.cow_runtime_tools import CopyOnWriteProductOneCTools
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)
from tools.workspace import Workspace, WorkspacePath


class _RecordingWorkspace:
    def __init__(self, *, delay_seconds: float = 0.0) -> None:
        self.calls: list[tuple[str, WorkspacePath]] = []
        self.delay_seconds = delay_seconds

    def prepare_mutation(self, path: WorkspacePath) -> None:
        self.calls.append(("path", path))
        if self.delay_seconds:
            time.sleep(self.delay_seconds)

    def prepare_mutation_root(self, root: WorkspacePath) -> None:
        self.calls.append(("root", root))
        if self.delay_seconds:
            time.sleep(self.delay_seconds)


class _DumpTools:
    def __init__(self) -> None:
        self.controls: list[OperationControls] = []

    async def dump_objects(
        self,
        targets: tuple[ConfigurationTarget, ...],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        del targets
        self.controls.append(controls)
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
    assert len(mcp.controls) == 1
    assert mcp.controls[0].timeout_seconds is None
    assert mcp.controls[0].deadline is not None


@pytest.mark.asyncio
async def test_cow_dump_timeout_during_preparation_never_starts_native_request() -> None:
    workspace = _RecordingWorkspace(delay_seconds=0.02)
    mcp = _DumpTools()
    tools = CopyOnWriteProductOneCTools(
        mcp=cast(OneCTools, mcp),
        cli=cast(OneCTools, object()),
        workspace=cast(Workspace, workspace),
    )
    target = ConfigurationTarget("Catalog", "Items")
    scope = OperationScope.partial((ResourceRef.from_target(target),))

    result = await tools.dump_objects(
        (target,),
        scope,
        OperationControls(timeout_seconds=0.001),
    )

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind.value == "timeout"
    assert result.failure.mutation_state.value == "not_mutated"
    assert mcp.controls == []


@pytest.mark.asyncio
async def test_cow_dump_preserves_tighter_explicit_deadline() -> None:
    workspace = _RecordingWorkspace()
    mcp = _DumpTools()
    tools = CopyOnWriteProductOneCTools(
        mcp=cast(OneCTools, mcp),
        cli=cast(OneCTools, object()),
        workspace=cast(Workspace, workspace),
    )
    target = ConfigurationTarget("Catalog", "Items")
    scope = OperationScope.partial((ResourceRef.from_target(target),))
    deadline = datetime.now(UTC)

    result = await tools.dump_objects(
        (target,),
        scope,
        OperationControls(timeout_seconds=60.0, deadline=deadline),
    )

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind.value == "timeout"
    assert mcp.controls == []
