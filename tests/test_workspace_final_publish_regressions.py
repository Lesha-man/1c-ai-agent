from __future__ import annotations

import os
from pathlib import Path

import pytest

import integrations._workspace_safe_io as safe_io
from integrations.workspace import FilesystemWorkspace
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


@pytest.mark.parametrize(
    "value",
    [
        "CON .txt",
        "aux .xml",
        "nested/LPT1 .bsl",
        "nested/com¹ .xml",
    ],
)
def test_workspace_path_rejects_padded_windows_reserved_basenames(value: str) -> None:
    with pytest.raises(ValueError):
        WorkspacePath(value)


@pytest.mark.skipif(os.name != "nt", reason="Windows private-write regression")
def test_failed_windows_private_write_leaves_existing_target_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    target = root / "module.bsl"
    target.write_bytes(b"original\r\nbytes\x1a\r\n")
    workspace = FilesystemWorkspace(root)

    def fail_after_partial_temp_write(fd: int, content: bytes) -> None:
        del content
        os.write(fd, b"partial temp bytes")
        raise OSError("injected private-write failure")

    monkeypatch.setattr(safe_io, "_write_all", fail_after_partial_temp_write)

    with pytest.raises(WorkspaceError) as captured:
        workspace.write_bytes(WorkspacePath("module.bsl"), b"replacement\r\n")

    assert captured.value.kind is WorkspaceErrorKind.WRITE_FAILED
    assert target.read_bytes() == b"original\r\nbytes\x1a\r\n"
    assert not list(root.glob(".onec-agent-write-*.tmp"))
