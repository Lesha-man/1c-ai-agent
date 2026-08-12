from __future__ import annotations

import os
from pathlib import Path

import pytest

from integrations.workspace import FilesystemWorkspace
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


@pytest.mark.skipif(os.name == "nt", reason="POSIX nested deletion intentionally fails closed")
def test_nested_posix_delete_fails_closed_without_mutation(tmp_path: Path) -> None:
    root = tmp_path / "source"
    target = root / "src" / "module.bsl"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"keep\n")
    workspace = FilesystemWorkspace(root)

    with pytest.raises(WorkspaceError) as captured:
        workspace.delete(WorkspacePath("src/module.bsl"))

    assert captured.value.kind is WorkspaceErrorKind.LINK_ESCAPE
    assert target.read_bytes() == b"keep\n"


def test_constructor_failure_never_recursively_deletes_replaced_state_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    state = tmp_path / "state"
    original_state = tmp_path / "original-state"
    marker = state / ".onec-agent-workspace-owned"
    original_write_text = Path.write_text

    def fail_marker_write(
        candidate: Path,
        data: str,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> int:
        if candidate == marker:
            state.rename(original_state)
            state.mkdir()
            (state / "caller-owned.txt").write_bytes(b"keep\n")
            raise OSError("injected ownership-marker initialization failure")
        return original_write_text(
            candidate,
            data,
            encoding=encoding,
            errors=errors,
            newline=newline,
        )

    monkeypatch.setattr(Path, "write_text", fail_marker_write)

    with pytest.raises(WorkspaceError) as captured:
        FilesystemWorkspace(root, state_root=state)

    assert captured.value.kind is WorkspaceErrorKind.INVALID_PATH
    assert (state / "caller-owned.txt").read_bytes() == b"keep\n"
    assert original_state.is_dir()
