from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools
from integrations.onec_mcp.transport import (
    McpServerSpec,
    NativeReply,
    NativeServer,
    NativeTool,
)
from tools.onec import (
    ConfigurationTarget,
    OperationControls,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)


class _RecordingLoadTransport:
    def __init__(self) -> None:
        self.calls: list[Mapping[str, object]] = []

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        del server, controls
        return frozenset({NativeTool.LOAD_OBJECTS})

    async def call(
        self,
        server: McpServerSpec,
        tool: NativeTool,
        arguments: Mapping[str, object],
        controls: OperationControls,
    ) -> NativeReply:
        del server, controls
        assert tool is NativeTool.LOAD_OBJECTS
        self.calls.append(dict(arguments))
        return NativeReply({"ok": True, "step": "done", "exitCode": 0}, 0.01)

    async def close(self) -> None:
        return None


def _settings(tmp_path: Path) -> OneCMcpSettings:
    upstream = tmp_path / "upstream"
    for relative in (
        "packages/mcp-1c-files/server.py",
        "packages/mcp-1c-dump/server.py",
        "packages/mcp-1c-load/server.py",
        "packages/shared/onec_mcp_shared/__init__.py",
    ):
        path = upstream / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# fixture\n", encoding="utf-8")
    (upstream / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (upstream / ".onec-mcp-revision").write_text(
        "a838104bd9ed0083892fc5519d09662b821edeff\n", encoding="utf-8"
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    onec = tmp_path / "1cv8.exe"
    onec.write_bytes(b"fixture")
    infobase = tmp_path / "infobase"
    infobase.mkdir()
    return OneCMcpSettings(
        upstream_root=upstream,
        python_executable=Path(sys.executable).resolve(),
        source_root=source,
        workspace_root=workspace,
        evidence_root=tmp_path / "evidence",
        onec_executable=onec,
        disposable_test_infobase=infobase,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "expected_confirmation"),
    [
        (SourcePath("Catalogs/Items.xml"), True),
        (SourcePath("Catalogs/Items/Ext/ManagerModule.bsl"), False),
    ],
)
async def test_parent_metadata_load_confirmation_tracks_requested_root_source(
    tmp_path: Path,
    path: SourcePath,
    expected_confirmation: bool,
) -> None:
    settings = _settings(tmp_path)
    target = ConfigurationTarget("Catalog", "Items")
    scope = OperationScope.partial((ResourceRef.from_target(target),))
    source_file = settings.workspace_root.joinpath(*path.value.split("/"))
    source_file.parent.mkdir(parents=True, exist_ok=True)
    source_file.write_text("<fixture />", encoding="utf-8")
    transport = _RecordingLoadTransport()
    adapter = OneCMcpTools(settings, transport=transport)

    result = await adapter.load_changes((path,), scope)

    assert result.status is OperationStatus.SUCCEEDED
    assert len(transport.calls) == 1
    assert transport.calls[0]["confirm_parent_object"] is expected_confirmation
