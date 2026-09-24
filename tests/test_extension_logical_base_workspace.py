from __future__ import annotations

from pathlib import Path

import pytest

from agent.change_policy import MutationTarget
from integrations.extension_scoped_workspace import ExtensionScopedRuntimeWorkspace
from tools.workspace import WorkspaceError, WorkspacePath


def _workspace(tmp_path: Path) -> tuple[ExtensionScopedRuntimeWorkspace, Path, Path]:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir()
    extension.mkdir()
    (base / "module.bsl").write_bytes(b"base\n")
    (extension / "module.bsl").write_bytes(b"extension\n")
    workspace = ExtensionScopedRuntimeWorkspace(
        base,
        extension,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )
    return workspace, base, extension


def test_extension_workspace_exposes_base_as_read_only_logical_context(tmp_path: Path) -> None:
    workspace, _, _ = _workspace(tmp_path)
    path = WorkspacePath("module.bsl")
    workspace.bind_target(MutationTarget.EXTENSION)

    assert workspace.read_bytes(path) == b"extension\n"
    assert workspace.read_logical_bytes(path) == b"base\n"
    assert workspace.read_logical_bytes(WorkspacePath("missing.bsl")) is None


def test_reopened_extension_workspace_keeps_logical_base_reader(tmp_path: Path) -> None:
    workspace, base, extension = _workspace(tmp_path)
    baseline = workspace.create_task_baseline()
    workspace.bind_policy("1" * 64, MutationTarget.EXTENSION)
    checkpoint = workspace.create_attempt_snapshot()

    reopened = ExtensionScopedRuntimeWorkspace.reopen(
        base,
        extension,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
        workspace_id=workspace.workspace_id,
        snapshots=(baseline, checkpoint),
        task_baseline=baseline,
    )
    reopened.bind_policy("1" * 64, MutationTarget.EXTENSION)

    assert isinstance(reopened, ExtensionScopedRuntimeWorkspace)
    assert reopened.read_bytes(WorkspacePath("module.bsl")) == b"extension\n"
    assert reopened.read_logical_bytes(WorkspacePath("module.bsl")) == b"base\n"


def test_form_workspace_uses_logical_paths_while_public_diff_stays_namespaced(
    tmp_path: Path,
) -> None:
    workspace, _, extension = _workspace(tmp_path)
    workspace.create_task_baseline()
    workspace.bind_target(MutationTarget.EXTENSION)
    public_before = workspace.create_attempt_snapshot()
    projected = workspace.form_mutation_workspace()
    projected.create_task_baseline()
    form_before = projected.create_attempt_snapshot()

    path = WorkspacePath("module.bsl")
    projected.write_bytes(path, b"form changed\n")

    form_diff = projected.diff(form_before)
    public_diff = workspace.diff(public_before)

    assert tuple(item.path.value for item in form_diff.stats) == ("module.bsl",)
    assert tuple(item.path.value for item in public_diff.stats) == ("extension/module.bsl",)

    projected.rollback_attempt(form_before)
    assert (extension / "module.bsl").read_bytes() == b"extension\n"


def test_extension_attempt_does_not_materialize_immutable_base_for_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, _, _ = _workspace(tmp_path)
    workspace.create_task_baseline()
    workspace.bind_target(MutationTarget.EXTENSION)
    projected = workspace.form_mutation_workspace()
    projected.create_task_baseline()

    def forbidden(_snapshot: object) -> None:
        raise AssertionError("immutable base must not be prepared for extension rollback")

    monkeypatch.setattr(workspace._base, "prepare_full_rollback", forbidden)

    snapshot = projected.create_attempt_snapshot()

    assert snapshot.workspace_id == projected.workspace_id


def test_metadata_workspace_restores_extension_but_fails_closed_on_immutable_base_drift(
    tmp_path: Path,
) -> None:
    workspace, base, extension = _workspace(tmp_path)
    workspace.bind_target(MutationTarget.EXTENSION)
    projected = workspace.metadata_mutation_workspace()

    projected.create_task_baseline()
    pre_materialization = projected.create_attempt_snapshot()
    projected.write_bytes(WorkspacePath("Configuration.xml"), b"extension-config\n")
    projected.write_bytes(WorkspacePath("Catalogs/GoldenItem.xml"), b"borrowed\n")
    (base / "unexpected-base.txt").write_bytes(b"unexpected\n")

    materialized = projected.create_attempt_snapshot()
    initial_diff = projected.diff(pre_materialization)
    assert tuple(item.path.value for item in initial_diff.stats) == (
        "Catalogs/GoldenItem.xml",
        "Configuration.xml",
    )

    projected.write_bytes(WorkspacePath("Catalogs/GoldenItem.xml"), b"edited\n")
    edit_diff = projected.diff(materialized)
    assert tuple(item.path.value for item in edit_diff.stats) == ("Catalogs/GoldenItem.xml",)

    with pytest.raises(WorkspaceError, match="immutable base changed during extension mutation"):
        projected.rollback_attempt(materialized)

    assert not (extension / "Configuration.xml").exists()
    assert not (extension / "Catalogs" / "GoldenItem.xml").exists()
    assert (base / "unexpected-base.txt").read_bytes() == b"unexpected\n"
    assert (extension / "module.bsl").read_bytes() == b"extension\n"
    assert (base / "module.bsl").read_bytes() == b"base\n"
