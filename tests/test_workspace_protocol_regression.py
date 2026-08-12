from __future__ import annotations

from pathlib import Path

from integrations.workspace import FilesystemWorkspace
from tools.workspace import Workspace


def _assert_workspace_contract(workspace: Workspace) -> tuple[str, Path]:
    return workspace.workspace_id, workspace.root


def test_filesystem_workspace_exposes_protocol_identity_and_root(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    workspace = FilesystemWorkspace(root)

    workspace_id, contract_root = _assert_workspace_contract(workspace)

    assert workspace_id
    assert workspace_id == workspace.workspace_id
    assert contract_root == root.resolve()
    assert workspace.root == root.resolve()
