from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

import integrations._workspace_safe_io as safe_io
import integrations.workspace as workspace_module
from integrations.workspace import FilesystemWorkspace
from tests.workspace_test_support import write_nested_or_skip_if_capability_unavailable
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

    write_nested_or_skip_if_capability_unavailable(
        workspace,
        WorkspacePath("new/module.bsl"),
        b"created\n",
    )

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
        assert [entry.name for entry in state_root.iterdir()] == ["blobs"]
        assert list((state_root / "blobs").iterdir()) == []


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


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux root relocation regression")
def test_linux_root_move_after_root_level_publish_is_reported_ambiguous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    (root / "module.bsl").write_bytes(b"before\n")
    moved_root = tmp_path / "moved-source"
    workspace = FilesystemWorkspace(root)
    original_write = getattr(workspace_module, "write_source_anchored")
    moved = False

    def racing_write(
        write_root: Path,
        expected_identity: tuple[int, int],
        parts: tuple[str, ...],
        content: bytes,
    ) -> None:
        nonlocal moved
        original_write(write_root, expected_identity, parts, content)
        root.rename(moved_root)
        moved = True

    monkeypatch.setattr(workspace_module, "write_source_anchored", racing_write)

    try:
        workspace.write_bytes(WorkspacePath("module.bsl"), b"after\n")
    except WorkspaceError as exc:
        if not moved and (
            "private replacement inode is unavailable" in str(exc)
            or "requires O_TMPFILE" in str(exc)
        ):
            pytest.skip(f"Linux private publication is unavailable: {exc}")
        captured = exc
    else:
        pytest.fail("root relocation after publication must not be reported as success")

    assert moved
    assert captured.kind is WorkspaceErrorKind.LINK_ESCAPE
    assert (moved_root / "module.bsl").read_bytes() == b"after\n"
