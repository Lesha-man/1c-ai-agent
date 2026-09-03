from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

from integrations.cow_runtime_tools import CopyOnWriteProductOneCTools
from integrations.cow_workspace import CopyOnWriteFilesystemWorkspace
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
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


class _UnknownDumpTools(_DumpTools):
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
            OperationStatus.UNKNOWN,
            0.1,
            scope,
            affected_resources=scope.resources,
            failure=OperationFailure(
                FailureKind.UNKNOWN_STATE,
                "native dump request started but its mutation outcome is unknown",
                Retryability.AFTER_RECONCILIATION,
                MutationState.UNKNOWN,
            ),
        )


class _CountingCancellation:
    def __init__(self, *, cancel_at_check: int) -> None:
        self.cancel_at_check = cancel_at_check
        self.checks = 0

    @property
    def is_cancelled(self) -> bool:
        self.checks += 1
        return self.checks >= self.cancel_at_check


@pytest.mark.asyncio
async def test_cow_write_preserves_utf8_bom_and_crlf_source_format(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = source / "CommonModules" / "Calculation" / "Ext" / "Module.bsl"
    target.parent.mkdir(parents=True)
    original = (
        b"\xef\xbb\xbfProcedure Calculation()\r\n"
        b"    Result = 1;\r\n"
        b"EndProcedure\r\n"
    )
    target.write_bytes(original)
    workspace = CopyOnWriteFilesystemWorkspace(source, state_root=tmp_path / "state")
    delegate = _DumpTools()
    tools = CopyOnWriteProductOneCTools(
        mcp=cast(OneCTools, delegate),
        cli=cast(OneCTools, object()),
        workspace=workspace,
    )
    path = SourcePath("CommonModules/Calculation/Ext/Module.bsl")
    updated = "Procedure Calculation()\n    Result = 2;\nEndProcedure\n"

    try:
        workspace.create_task_baseline()
        result = await tools.write_text(path, updated)

        assert result.succeeded
        assert workspace.read_bytes(WorkspacePath(path.value)) == (
            b"\xef\xbb\xbfProcedure Calculation()\r\n"
            b"    Result = 2;\r\n"
            b"EndProcedure\r\n"
        )
    finally:
        workspace.cleanup()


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
async def test_cow_dump_duration_includes_workspace_preparation() -> None:
    workspace = _RecordingWorkspace(delay_seconds=0.02)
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
    assert result.duration_seconds >= 0.03
    assert result.value == (SourcePath("Catalogs/Items.xml"),)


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


@pytest.mark.asyncio
async def test_cow_dump_preserves_unknown_state_after_native_request_started() -> None:
    workspace = _RecordingWorkspace()
    mcp = _UnknownDumpTools()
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
        OperationControls(timeout_seconds=30.0),
    )

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None
    assert result.failure.kind is FailureKind.UNKNOWN_STATE
    assert result.failure.mutation_state is MutationState.UNKNOWN
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert len(mcp.controls) == 1
    assert mcp.controls[0].timeout_seconds is None
    assert mcp.controls[0].deadline is not None


@pytest.mark.asyncio
async def test_cow_dump_cancellation_inside_preparation_never_dispatches_native_request(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    root_xml = source / "Catalogs" / "Items.xml"
    root_xml.parent.mkdir(parents=True)
    root_xml.write_text("<Catalog><Name>Items</Name></Catalog>", encoding="utf-8")
    for index in range(32):
        path = source / "Catalogs" / "Items" / "Forms" / f"Form{index:03d}" / "Ext" / "Form.xml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"<Form>{index}</Form>", encoding="utf-8")

    workspace = CopyOnWriteFilesystemWorkspace(source, state_root=tmp_path / "state")
    mcp = _DumpTools()
    tools = CopyOnWriteProductOneCTools(
        mcp=cast(OneCTools, mcp),
        cli=cast(OneCTools, object()),
        workspace=workspace,
    )
    target = ConfigurationTarget("Catalog", "Items")
    scope = OperationScope.partial((ResourceRef.from_target(target),))
    cancellation = _CountingCancellation(cancel_at_check=12)
    try:
        workspace.create_task_baseline()
        result = await tools.dump_objects(
            (target,),
            scope,
            OperationControls(timeout_seconds=30.0, cancellation=cancellation),
        )

        assert result.status is OperationStatus.CANCELLED
        assert result.failure is not None
        assert result.failure.kind is FailureKind.CANCELLED
        assert result.failure.mutation_state is MutationState.NOT_MUTATED
        assert cancellation.checks >= cancellation.cancel_at_check
        assert mcp.controls == []
    finally:
        workspace.cleanup()
