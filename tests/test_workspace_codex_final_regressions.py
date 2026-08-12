from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

import integrations._workspace_safe_io as safe_io
import integrations.workspace as workspace_module
from integrations.workspace import FilesystemWorkspace
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


@pytest.mark.skipif(os.name == "nt", reason="POSIX root-descriptor relocation regression")
def test_delete_reports_workspace_root_relocation_after_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    target = root / "module.bsl"
    target.write_bytes(b"before\n")
    moved_root = tmp_path / "moved-source"
    workspace = FilesystemWorkspace(root)
    original_remove = vars(workspace_module)["remove_file_anchored"]
    moved = False

    def racing_remove(
        remove_root: Path,
        expected_identity: tuple[int, int],
        parts: tuple[str, ...],
    ) -> None:
        nonlocal moved
        original_remove(remove_root, expected_identity, parts)
        root.rename(moved_root)
        moved = True

    monkeypatch.setattr(workspace_module, "remove_file_anchored", racing_remove)

    with pytest.raises(WorkspaceError) as captured:
        workspace.delete(WorkspacePath("module.bsl"))

    assert moved
    assert captured.value.kind is WorkspaceErrorKind.LINK_ESCAPE
    assert not (moved_root / "module.bsl").exists()


def test_otmpfile_operational_errors_are_not_capability_failures() -> None:
    for error_number in (errno.ENOSPC, errno.EACCES, errno.EMFILE, errno.EIO):
        assert not safe_io._is_otmpfile_unavailable(OSError(error_number, "operational failure"))


def test_otmpfile_unsupported_errors_are_capability_failures() -> None:
    unsupported = {
        errno.EINVAL,
        errno.EISDIR,
        errno.ENOSYS,
        getattr(errno, "EOPNOTSUPP", errno.EINVAL),
        getattr(errno, "ENOTSUP", errno.EINVAL),
    }
    for error_number in unsupported:
        assert safe_io._is_otmpfile_unavailable(OSError(error_number, "unsupported"))


def test_existing_single_file_allowed_root_never_widens_to_directory(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    allowed = root / "module.bsl"
    allowed.write_bytes(b"baseline\n")
    workspace = FilesystemWorkspace(
        root,
        allowed_roots=(WorkspacePath("module.bsl"),),
    )

    workspace.delete(WorkspacePath("module.bsl"))

    with pytest.raises(WorkspaceError) as captured:
        workspace.write_bytes(WorkspacePath("module.bsl/child.bsl"), b"escape\n")

    assert captured.value.kind is WorkspaceErrorKind.OUTSIDE_WORKSPACE
    assert not (root / "module.bsl").exists()
