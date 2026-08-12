from __future__ import annotations

import os
from pathlib import Path

import pytest

import integrations._workspace_atomic as atomic
import integrations._workspace_safe_io as safe_io
import integrations.workspace as workspace_module
from integrations.workspace import FilesystemWorkspace
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


def test_public_read_does_not_use_pathlib_read_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    target = root / "module.bsl"
    target.write_bytes(b"anchored read\n")
    workspace = FilesystemWorkspace(root)

    def forbidden(*_args: object, **_kwargs: object) -> bytes:
        raise AssertionError("Path.read_bytes must not perform workspace reads")

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    assert workspace.read_bytes(WorkspacePath("module.bsl")) == b"anchored read\n"


def test_snapshot_scan_does_not_use_pathlib_read_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    (root / "module.bsl").write_bytes(b"snapshot read\n")
    workspace = FilesystemWorkspace(root)

    def forbidden(*_args: object, **_kwargs: object) -> bytes:
        raise AssertionError("Path.read_bytes must not perform snapshot reads")

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    baseline = workspace.create_task_baseline()
    assert len(baseline.files) == 1
    assert baseline.files[0].path == WorkspacePath("module.bsl")


def test_blob_persistence_does_not_use_path_based_tempfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    (root / "module.bsl").write_bytes(b"snapshot bytes\n")
    workspace = FilesystemWorkspace(root)

    def forbidden(*_args: object, **_kwargs: object) -> tuple[int, str]:
        raise AssertionError("path-based tempfile must not persist snapshot blobs")

    monkeypatch.setattr(workspace_module.tempfile, "mkstemp", forbidden)
    baseline = workspace.create_task_baseline()
    assert len(baseline.files) == 1


def test_hardlinked_source_write_is_platform_safe(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    external = tmp_path / "external.bsl"
    external.write_bytes(b"external bytes\n")
    target = root / "module.bsl"
    os.link(external, target)
    workspace = FilesystemWorkspace(root)

    if not safe_io._IS_LINUX:
        with pytest.raises(WorkspaceError) as captured:
            workspace.write_bytes(WorkspacePath("module.bsl"), b"workspace replacement\n")
        assert captured.value.kind is WorkspaceErrorKind.LINK_ESCAPE
        assert target.read_bytes() == b"external bytes\n"
        assert external.read_bytes() == b"external bytes\n"
        return

    try:
        workspace.write_bytes(WorkspacePath("module.bsl"), b"workspace replacement\n")
    except WorkspaceError as exc:
        if "private replacement" in str(exc) or "O_TMPFILE" in str(exc):
            pytest.skip("Linux filesystem does not support private O_TMPFILE publication")
        raise

    assert target.read_bytes() == b"workspace replacement\n"
    assert external.read_bytes() == b"external bytes\n"
    assert target.stat().st_ino != external.stat().st_ino


@pytest.mark.skipif(not safe_io._IS_LINUX, reason="Linux openat2 containment")
def test_linux_anchored_read_rejects_parent_move_before_final_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    parent = root / "src"
    parent.mkdir(parents=True)
    (parent / "module.bsl").write_bytes(b"inside\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    workspace = FilesystemWorkspace(root)
    original = atomic._linux_open_beneath
    moved = False

    def racing_open(root_fd: int, relative: str, flags: int, mode: int = 0) -> int:
        nonlocal moved
        if not moved and relative == "src/module.bsl" and not flags & os.O_WRONLY:
            parent.rename(outside / "src")
            moved = True
        return int(original(root_fd, relative, flags, mode))

    monkeypatch.setattr(atomic, "_linux_open_beneath", racing_open)
    with pytest.raises(WorkspaceError):
        workspace.read_bytes(WorkspacePath("src/module.bsl"))
    assert moved


@pytest.mark.skipif(os.name == "nt", reason="POSIX fallback behavior")
def test_non_linux_posix_source_io_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    (root / "module.bsl").write_bytes(b"before\n")
    workspace = FilesystemWorkspace(root)
    monkeypatch.setattr(safe_io, "_IS_LINUX", False)

    with pytest.raises(WorkspaceError) as read_error:
        workspace.read_bytes(WorkspacePath("module.bsl"))
    assert read_error.value.kind is WorkspaceErrorKind.LINK_ESCAPE

    with pytest.raises(WorkspaceError) as write_error:
        workspace.write_bytes(WorkspacePath("module.bsl"), b"after\n")
    assert write_error.value.kind is WorkspaceErrorKind.LINK_ESCAPE
    assert (root / "module.bsl").read_bytes() == b"before\n"
