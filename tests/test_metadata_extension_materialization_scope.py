from __future__ import annotations

from pathlib import Path

import pytest

from agent.metadata_executor import _target_dump_error
from integrations.resumable_workspace import ResumableFilesystemWorkspace
from tools.metadata import AddAttributeRequest, MetadataAttributeDefinition, MetadataAttributeType
from tools.onec import ConfigurationTarget, SourcePath
from tools.workspace import WorkspacePath


@pytest.mark.asyncio
async def test_initial_metadata_dump_allows_only_explicit_materialization_side_path(
    tmp_path: Path,
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    workspace = ResumableFilesystemWorkspace(root, state_root=tmp_path / "state")
    before = workspace.create_attempt_snapshot()
    workspace.write_bytes(WorkspacePath("Configuration.xml"), b"config\n")
    workspace.write_bytes(WorkspacePath("Catalogs/GoldenItem.xml"), b"object\n")
    request = AddAttributeRequest(
        ConfigurationTarget("Catalog", "GoldenItem"),
        MetadataAttributeDefinition("Extra", MetadataAttributeType.string(20)),
    )

    assert (
        await _target_dump_error(
            workspace,
            before,
            (SourcePath("Catalogs/GoldenItem.xml"),),
            request,
            allowed_additional_paths=(WorkspacePath("Configuration.xml"),),
        )
        is None
    )

    workspace.write_bytes(WorkspacePath("unexpected.txt"), b"bad\n")
    error = await _target_dump_error(
        workspace,
        before,
        (SourcePath("Catalogs/GoldenItem.xml"),),
        request,
        allowed_additional_paths=(WorkspacePath("Configuration.xml"),),
    )
    assert error is not None
    assert "unexpected.txt" in error
