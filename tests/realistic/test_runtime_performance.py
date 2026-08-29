from __future__ import annotations

import asyncio
import io
from contextlib import AsyncExitStack
from pathlib import Path

import pytest

from integrations.onec_mcp.transport import McpServerSpec, NativeServer, NativeTool
from tools.onec import OperationControls
from tools.workspace import WorkspacePath

from .runtime_performance import (
    _TARGET_MARKER,
    _PersistentSdkStdioTransport,
    _PersistentSession,
    _RealisticSnapshotWorkspace,
    _target_snapshot_roots,
)


def test_target_snapshot_roots_cover_metadata_root_and_object_directory() -> None:
    roots = _target_snapshot_roots("Catalogs/Номенклатура/Ext/ObjectModule.bsl")

    assert roots == (
        WorkspacePath("Catalogs/Номенклатура.xml"),
        WorkspacePath("Catalogs/Номенклатура"),
    )

    metadata_roots = _target_snapshot_roots("AccountingRegisters/Хозрасчетный.xml")
    assert metadata_roots == (
        WorkspacePath("AccountingRegisters/Хозрасчетный.xml"),
        WorkspacePath("AccountingRegisters/Хозрасчетный"),
    )


def test_realistic_snapshot_scope_does_not_restrict_workspace_writes(tmp_path: Path) -> None:
    task_root = tmp_path / "task"
    root = task_root / "workspace"
    target_module = root / "Catalogs" / "A" / "Ext" / "ObjectModule.bsl"
    target_module.parent.mkdir(parents=True)
    target_module.write_bytes(b"before")
    (root / "Catalogs" / "A.xml").write_bytes(b"metadata")
    unrelated = root / "Catalogs" / "B.xml"
    unrelated.write_bytes(b"other")
    (task_root / _TARGET_MARKER).write_text(
        "Catalogs/A/Ext/ObjectModule.bsl\n",
        encoding="utf-8",
    )

    workspace = _RealisticSnapshotWorkspace(root, state_root=tmp_path / "state")
    baseline = workspace.create_task_baseline()

    assert {item.path.value for item in baseline.files} == {
        "Catalogs/A.xml",
        "Catalogs/A/Ext/ObjectModule.bsl",
    }

    workspace.write_bytes(WorkspacePath("Catalogs/B.xml"), b"changed outside snapshot scope")
    unrelated_only = workspace.create_attempt_snapshot()
    assert unrelated_only.snapshot_id == baseline.snapshot_id
    assert (
        workspace.read_bytes(WorkspacePath("Catalogs/B.xml")) == b"changed outside snapshot scope"
    )

    workspace.write_bytes(WorkspacePath("Catalogs/A/Ext/ObjectModule.bsl"), b"after")
    target_changed = workspace.create_attempt_snapshot()
    assert target_changed.snapshot_id != baseline.snapshot_id

    workspace.cleanup()


@pytest.mark.asyncio
async def test_persistent_mcp_transport_reuses_one_session_per_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _PersistentSdkStdioTransport()
    opened = 0
    live = _PersistentSession(
        AsyncExitStack(),
        io.StringIO(),
        object(),
        frozenset({NativeTool.FILES_SEARCH.value, NativeTool.FILES_READ.value}),
        asyncio.Lock(),
    )

    async def fake_open(server: McpServerSpec) -> _PersistentSession:
        nonlocal opened
        del server
        opened += 1
        return live

    monkeypatch.setattr(transport, "_open_session", fake_open)
    server = McpServerSpec(
        NativeServer.FILES,
        tmp_path / "python.exe",
        tmp_path / "files_server.py",
        tmp_path,
        (),
    )
    controls = OperationControls(timeout_seconds=1.0)

    first = await transport.list_tools(server, controls)
    second = await transport.list_tools(server, controls)

    assert first == second == frozenset({NativeTool.FILES_SEARCH, NativeTool.FILES_READ})
    assert opened == 1

    await transport.close()
