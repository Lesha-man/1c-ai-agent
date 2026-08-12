from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

import integrations._workspace_impl as impl_module
from integrations.workspace import FilesystemWorkspace
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux Landlock removal")
def test_nested_linux_added_file_rolls_back_under_kernel_confinement(tmp_path: Path) -> None:
    root = tmp_path / "source"
    base = root / "src" / "base.bsl"
    base.parent.mkdir(parents=True)
    base.write_bytes(b"base\n")
    workspace = FilesystemWorkspace(root)
    snapshot = workspace.create_attempt_snapshot()
    added = root / "src" / "new.bsl"
    added.write_bytes(b"attempt\n")

    try:
        workspace.rollback_attempt(snapshot)
    except WorkspaceError as exc:
        if "Landlock" in str(exc) or "confined Linux workspace remover" in str(exc):
            pytest.skip(f"kernel Landlock removal unavailable: {exc}")
        raise

    assert base.read_bytes() == b"base\n"
    assert not added.exists()


@pytest.mark.skipif(
    os.name == "nt" or sys.platform.startswith("linux"),
    reason="non-Linux POSIX fallback boundary",
)
def test_nested_non_linux_posix_delete_fails_closed_without_mutation(tmp_path: Path) -> None:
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

    def fail_initialize(
        state_root: Path,
        expected_identity: tuple[int, int],
        marker_name: str,
        marker_value: str,
    ) -> tuple[int, int]:
        del expected_identity, marker_name, marker_value
        state_root.rename(original_state)
        state_root.mkdir()
        (state_root / "caller-owned.txt").write_bytes(b"keep\n")
        raise OSError("injected anchored ownership initialization failure")

    monkeypatch.setattr(impl_module, "initialize_owned_state", fail_initialize)

    with pytest.raises(WorkspaceError) as captured:
        FilesystemWorkspace(root, state_root=state)

    assert captured.value.kind is WorkspaceErrorKind.INVALID_PATH
    assert (state / "caller-owned.txt").read_bytes() == b"keep\n"
    assert original_state.is_dir()
