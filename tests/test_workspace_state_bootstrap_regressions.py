from __future__ import annotations

from pathlib import Path

import pytest

import integrations._workspace_impl as impl_module
import integrations.workspace as workspace_module
from integrations._workspace_atomic import capture_root_identity
from integrations._workspace_state_init import initialize_owned_state
from integrations.workspace import FilesystemWorkspace
from tools.workspace import WorkspaceError, WorkspaceErrorKind


def test_state_replacement_before_anchored_bootstrap_is_not_mutated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    state = tmp_path / "state"
    original_state = tmp_path / "original-state"
    replaced = False

    def racing_initialize(
        state_root: Path,
        expected_identity: tuple[int, int],
        marker_name: str,
        marker_value: str,
    ) -> tuple[int, int]:
        nonlocal replaced
        if not replaced:
            state_root.rename(original_state)
            state_root.mkdir()
            (state_root / "caller-owned.txt").write_bytes(b"keep\n")
            replaced = True
        return initialize_owned_state(
            state_root,
            expected_identity,
            marker_name,
            marker_value,
        )

    monkeypatch.setattr(impl_module, "initialize_owned_state", racing_initialize)

    with pytest.raises(WorkspaceError) as captured:
        FilesystemWorkspace(root, state_root=state)

    assert captured.value.kind is WorkspaceErrorKind.INVALID_PATH
    assert replaced
    assert (state / "caller-owned.txt").read_bytes() == b"keep\n"
    assert not (state / ".onec-agent-workspace-owned").exists()
    assert not (state / "blobs").exists()


def test_state_replacement_before_subclass_capture_is_not_accepted_or_cleaned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    state = tmp_path / "state"
    original_state = tmp_path / "original-state"
    replaced = False

    def racing_capture(path: Path) -> tuple[int, int]:
        nonlocal replaced
        if path == state and not replaced:
            state.rename(original_state)
            state.mkdir()
            (state / "caller-owned.txt").write_bytes(b"keep\n")
            replaced = True
        return capture_root_identity(path)

    monkeypatch.setattr(workspace_module, "capture_root_identity", racing_capture)

    with pytest.raises(WorkspaceError) as captured:
        FilesystemWorkspace(root, state_root=state)

    assert captured.value.kind is WorkspaceErrorKind.INVALID_PATH
    assert replaced
    assert (state / "caller-owned.txt").read_bytes() == b"keep\n"
    assert not (state / ".onec-agent-workspace-owned").exists()
    assert not (state / "blobs").exists()
    assert (original_state / ".onec-agent-workspace-owned").is_file()
    assert (original_state / "blobs").is_dir()
