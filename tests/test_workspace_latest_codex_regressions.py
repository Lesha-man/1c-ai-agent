from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from integrations import _workspace_atomic as atomic
from integrations import _workspace_safe_io as safe_io
from integrations.workspace import FilesystemWorkspace
from tools.workspace import WorkspacePath


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux private-inode write")
def test_linux_hardlink_created_during_write_keeps_old_external_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    target = root / "module.bsl"
    target.write_bytes(b"before")
    external = tmp_path / "external-link.bsl"
    workspace = FilesystemWorkspace(root)
    original_write_all = safe_io._write_all
    linked = False

    def link_old_inode_then_write(fd: int, content: bytes) -> None:
        nonlocal linked
        if not linked:
            os.link(target, external)
            linked = True
        original_write_all(fd, content)

    monkeypatch.setattr(safe_io, "_write_all", link_old_inode_then_write)

    workspace.write_bytes(WorkspacePath("module.bsl"), b"after")

    assert target.read_bytes() == b"after"
    assert external.read_bytes() == b"before"
    assert target.stat().st_ino != external.stat().st_ino


@pytest.mark.skipif(os.name != "nt", reason="Windows read-access regression")
def test_windows_read_parent_requests_no_mutation_rights(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "source"
    target = root / "nested" / "module.bsl"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"read-only path")
    workspace = FilesystemWorkspace(root)
    original_open_relative = atomic._win_open_relative
    requested: list[int] = []

    def recording_open_relative(
        api: object,
        parent: object,
        name: str,
        *,
        desired: int,
        disposition: int,
        options: int,
    ) -> object:
        requested.append(desired)
        return original_open_relative(
            api,
            parent,
            name,
            desired=desired,
            disposition=disposition,
            options=options,
        )

    monkeypatch.setattr(atomic, "_win_open_relative", recording_open_relative)

    assert workspace.read_bytes(WorkspacePath("nested/module.bsl")) == b"read-only path"

    forbidden = atomic._FILE_ADD_FILE | atomic._FILE_ADD_SUBDIRECTORY | atomic._DELETE
    assert requested
    assert all(desired & forbidden == 0 for desired in requested)


@pytest.mark.skipif(os.name != "nt", reason="Windows binary descriptor regression")
def test_windows_source_snapshot_and_marker_are_byte_exact(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    source = root / "module.bsl"
    original = b"A\r\nB\x1aC\r\n"
    replacement = b"X\r\nY\x1aZ\r\n"
    source.write_bytes(original)
    workspace = FilesystemWorkspace(root)

    baseline = workspace.create_task_baseline()
    assert workspace.read_bytes(WorkspacePath("module.bsl")) == original
    blob = workspace.state_root / "blobs" / baseline.files[0].sha256
    assert blob.read_bytes() == original
    assert workspace._ownership_marker.read_bytes().endswith(b"\n")
    assert not workspace._ownership_marker.read_bytes().endswith(b"\r\n")

    workspace.write_bytes(WorkspacePath("module.bsl"), replacement)
    assert source.read_bytes() == replacement
    assert workspace.read_bytes(WorkspacePath("module.bsl")) == replacement


@pytest.mark.skipif(os.name == "nt", reason="POSIX final state-directory retention")
def test_posix_cleanup_never_removes_substituted_final_state_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    state = tmp_path / "state"
    workspace = FilesystemWorkspace(root, state_root=state)
    original_state = tmp_path / "original-state"
    original_read_marker = atomic._read_marker_fd
    substituted = False

    def substitute_after_state_fd_is_open(parent_fd: int, name: str) -> bytes:
        nonlocal substituted
        if not substituted:
            state.rename(original_state)
            state.mkdir()
            (state / "caller-owned.txt").write_bytes(b"keep")
            substituted = True
        return original_read_marker(parent_fd, name)

    monkeypatch.setattr(atomic, "_read_marker_fd", substitute_after_state_fd_is_open)

    workspace.cleanup()

    assert (state / "caller-owned.txt").read_bytes() == b"keep"
    assert original_state.is_dir()
    assert [entry.name for entry in original_state.iterdir()] == ["blobs"]
    assert list((original_state / "blobs").iterdir()) == []
