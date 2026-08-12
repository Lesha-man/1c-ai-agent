from __future__ import annotations

import os
from pathlib import Path

import pytest

from integrations.workspace import FilesystemWorkspace
from tests.workspace_test_support import write_nested_or_skip_if_capability_unavailable
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


@pytest.mark.parametrize(
    "allowed_root",
    [WorkspacePath("src/deep"), WorkspacePath("src/deep/module.bsl")],
)
def test_nested_allowed_root_traverses_existing_ancestors_for_write_and_rollback(
    tmp_path: Path, allowed_root: WorkspacePath
) -> None:
    root = tmp_path / "source"
    target = root / "src" / "deep" / "module.bsl"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"baseline\n")

    workspace = FilesystemWorkspace(root, allowed_roots=(allowed_root,))
    snapshot = workspace.create_attempt_snapshot()
    write_nested_or_skip_if_capability_unavailable(
        workspace,
        WorkspacePath("src/deep/module.bsl"),
        b"attempt\n",
    )

    with pytest.raises(WorkspaceError) as outside:
        workspace.write_bytes(WorkspacePath("src/other.bsl"), b"outside\n")
    assert outside.value.kind is WorkspaceErrorKind.OUTSIDE_WORKSPACE

    workspace.rollback_attempt(snapshot)
    assert target.read_bytes() == b"baseline\n"


@pytest.mark.skipif(os.name != "nt", reason="nested missing-parent creation uses Windows handles")
def test_nested_allowed_root_can_create_traversal_ancestors_without_widening_write_scope(
    tmp_path: Path,
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    workspace = FilesystemWorkspace(
        root,
        allowed_roots=(WorkspacePath("src/deep"),),
    )

    workspace.write_bytes(WorkspacePath("src/deep/module.bsl"), b"created\n")
    assert (root / "src" / "deep" / "module.bsl").read_bytes() == b"created\n"

    with pytest.raises(WorkspaceError) as ancestor_write:
        workspace.write_bytes(WorkspacePath("src"), b"not-a-target\n")
    assert ancestor_write.value.kind is WorkspaceErrorKind.OUTSIDE_WORKSPACE
