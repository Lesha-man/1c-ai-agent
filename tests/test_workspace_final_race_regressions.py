from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

import integrations._workspace_safe_io as safe_io
import integrations.workspace as workspace_module
from integrations.workspace import FilesystemWorkspace
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


@pytest.mark.skipif(os.name != "nt", reason="Windows supports held-handle nested parent creation")
def test_windows_anchored_write_creates_missing_parent_directories(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    workspace = FilesystemWorkspace(root)

    workspace.write_bytes(WorkspacePath("new/deep/module.bsl"), b"created\n")

    assert (root / "new" / "deep" / "module.bsl").read_bytes() == b"created\n"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux confined publication")
def test_linux_write_creates_one_missing_parent_directly_under_root(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    workspace = FilesystemWorkspace(root)

    try:
        workspace.write_bytes(WorkspacePath("new/module.bsl"), b"created\n")
    except WorkspaceError as exc:
        if "Landlock" in str(exc) or "confined Linux workspace publication" in str(exc):
            pytest.skip(f"kernel-confined Linux publication unavailable: {exc}")
        raise

    assert (root / "new" / "module.bsl").read_bytes() == b"created\n"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux openat2 containment")
def test_linux_write_fails_closed_before_creating_multiple_missing_parents(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    workspace = FilesystemWorkspace(root)

    with pytest.raises(WorkspaceError) as captured:
        workspace.write_bytes(WorkspacePath("new/deep/module.bsl"), b"must not escape\n")

    assert captured.value.kind is WorkspaceErrorKind.LINK_ESCAPE
    assert not (root / "new").exists()


def test_delete_does_not_use_pathlib_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    target = root / "module.bsl"
    target.write_bytes(b"delete me\n")
    workspace = FilesystemWorkspace(root)

    def forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("path-based unlink must not be used for workspace deletion")

    monkeypatch.setattr(Path, "unlink", forbidden)
    workspace.delete(WorkspacePath("module.bsl"))

    assert not target.exists()


def test_rollback_deletes_added_files_through_anchored_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    (root / "base.bsl").write_bytes(b"base\n")
    workspace = FilesystemWorkspace(root)
    snapshot = workspace.create_attempt_snapshot()
    (root / "extra.bsl").write_bytes(b"extra\n")

    def forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("rollback must not use Path.unlink for added files")

    monkeypatch.setattr(Path, "unlink", forbidden)
    workspace.rollback_attempt(snapshot)

    assert not (root / "extra.bsl").exists()
    assert (root / "base.bsl").read_bytes() == b"base\n"


def test_cleanup_does_not_use_recursive_path_rmtree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    (root / "module.bsl").write_bytes(b"baseline\n")
    workspace = FilesystemWorkspace(root)
    workspace.create_task_baseline()
    state_root = workspace.state_root

    def forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("cleanup must not recursively re-resolve the state path")

    monkeypatch.setattr(workspace_module.shutil, "rmtree", forbidden)
    workspace.cleanup()

    if os.name == "nt":
        assert not state_root.exists()
    else:
        assert state_root.is_dir()
        assert list(state_root.iterdir()) == []


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux confined publication")
def test_linux_write_fails_if_parent_moves_before_confined_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    parent = root / "src"
    parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    workspace = FilesystemWorkspace(root)
    original_publish = safe_io.publish_linux_tmpfile
    moved = False

    def racing_publish(
        publish_root: Path,
        expected_identity: tuple[int, int],
        tmp_fd: int,
        parts: tuple[str, ...],
    ) -> None:
        nonlocal moved
        parent.rename(outside / "src")
        moved = True
        original_publish(publish_root, expected_identity, tmp_fd, parts)

    monkeypatch.setattr(safe_io, "publish_linux_tmpfile", racing_publish)

    with pytest.raises(WorkspaceError):
        workspace.write_bytes(WorkspacePath("src/module.bsl"), b"must stay inside\n")

    assert moved
    assert not (outside / "src" / "module.bsl").exists()
