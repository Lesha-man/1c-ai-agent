from __future__ import annotations

from pathlib import Path

import pytest

from integrations.workspace import FilesystemWorkspace
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


def test_workspace_path_rejects_surrogate_code_points() -> None:
    with pytest.raises(ValueError, match="safe portable relative path"):
        WorkspacePath("bad\udcff-name.bsl")


def test_relative_path_classifies_surrogate_escaped_name_as_invalid_path(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    workspace = FilesystemWorkspace(root)

    with pytest.raises(WorkspaceError) as captured:
        workspace._relative_path(root / "bad\udcff-name.bsl")
    assert captured.value.kind is WorkspaceErrorKind.INVALID_PATH
    assert "non-portable path" in str(captured.value)
