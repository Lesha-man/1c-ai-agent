from __future__ import annotations

import os
from pathlib import Path

import pytest

import integrations.workspace as workspace_module
from integrations.workspace import FilesystemWorkspace
from tests.workspace_test_support import write_nested_or_skip_if_capability_unavailable
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


def test_case_insensitive_exclusion_blocks_windows_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    generated = root / "Generated"
    generated.mkdir(parents=True)
    (generated / "cache.txt").write_bytes(b"generated\n")
    monkeypatch.setattr(workspace_module, "_CASE_INSENSITIVE_PATHS", True)

    workspace = FilesystemWorkspace(
        root,
        excluded_roots=(WorkspacePath("generated"),),
    )
    assert workspace.create_task_baseline().files == ()

    with pytest.raises(WorkspaceError) as captured:
        workspace.write_bytes(WorkspacePath("GENERATED/cache.txt"), b"overwrite\n")
    assert captured.value.kind is WorkspaceErrorKind.OUTSIDE_WORKSPACE
    assert (generated / "cache.txt").read_bytes() == b"generated\n"


def test_anchored_write_does_not_use_path_based_tempfile_or_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    (root / "src").mkdir(parents=True)
    workspace = FilesystemWorkspace(root)

    def forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("path-based atomic write primitive must not be used")

    monkeypatch.setattr(workspace_module.tempfile, "mkstemp", forbidden)
    if os.name == "nt":
        monkeypatch.setattr(workspace_module.os, "replace", forbidden)

    write_nested_or_skip_if_capability_unavailable(
        workspace,
        WorkspacePath("src/module.bsl"),
        b"anchored\n",
    )
    assert (root / "src" / "module.bsl").read_bytes() == b"anchored\n"


@pytest.mark.skipif(os.name != "nt", reason="Windows directory sharing semantics")
def test_anchored_parent_handle_blocks_rename_out_of_workspace(tmp_path: Path) -> None:
    from integrations._workspace_atomic import _windows_open_parent, capture_root_identity

    root = tmp_path / "source"
    parent = root / "src"
    parent.mkdir(parents=True)
    moved = tmp_path / "moved-src"
    identity = capture_root_identity(root)

    with _windows_open_parent(root, identity, ("src",)), pytest.raises(OSError):
        parent.rename(moved)

    parent.rename(moved)
    assert moved.is_dir()
