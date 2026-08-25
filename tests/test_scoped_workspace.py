from __future__ import annotations

from pathlib import Path

import pytest

from agent.change_policy import MutationTarget
from integrations.resumable_workspace import ResumableFilesystemWorkspace
from integrations.scoped_workspace import ScopedRuntimeWorkspace, copy_extension_source
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


def _workspace(tmp_path: Path) -> tuple[ScopedRuntimeWorkspace, Path, Path]:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir()
    extension.mkdir()
    (base / "module.bsl").write_bytes(b"base\n")
    (extension / "module.bsl").write_bytes(b"extension\n")
    workspace = ScopedRuntimeWorkspace(
        base,
        extension,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )
    return workspace, base, extension


def test_scoped_workspace_rolls_back_base_and_extension_together(tmp_path: Path) -> None:
    workspace, base, extension = _workspace(tmp_path)
    baseline = workspace.create_task_baseline()
    workspace.bind_target(MutationTarget.BASE_CONFIGURATION)
    workspace.write_bytes(WorkspacePath("module.bsl"), b"base changed\n")
    workspace.bind_target(MutationTarget.EXTENSION)
    workspace.write_bytes(WorkspacePath("module.bsl"), b"extension changed\n")

    diff = workspace.diff(baseline)
    assert [item.path.value for item in diff.stats] == ["module.bsl", "extension/module.bsl"]

    workspace.rollback_attempt(baseline)
    assert (base / "module.bsl").read_bytes() == b"base\n"
    assert (extension / "module.bsl").read_bytes() == b"extension\n"


def test_scoped_workspace_resume_restores_policy_and_child_snapshots(tmp_path: Path) -> None:
    workspace, base, extension = _workspace(tmp_path)
    baseline = workspace.create_task_baseline()
    workspace.bind_policy("1" * 64, MutationTarget.EXTENSION)
    checkpoint = workspace.create_attempt_snapshot()
    workspace_id = workspace.workspace_id

    reopened = ScopedRuntimeWorkspace.reopen(
        base,
        extension,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
        workspace_id=workspace_id,
        snapshots=(baseline, checkpoint),
        task_baseline=baseline,
    )

    assert reopened.workspace_id == workspace_id
    assert reopened.policy_fingerprint == "1" * 64
    reopened.bind_policy("1" * 64, MutationTarget.EXTENSION)
    assert reopened.mutation_target is MutationTarget.EXTENSION
    reopened.rollback_attempt(checkpoint)


def test_logical_read_remains_bound_to_base_when_extension_is_selected(tmp_path: Path) -> None:
    workspace, _, _ = _workspace(tmp_path)
    path = WorkspacePath("module.bsl")
    workspace.bind_target(MutationTarget.EXTENSION)

    assert workspace.read_bytes(path) == b"extension\n"
    assert workspace.read_logical_bytes(path) == b"base\n"
    assert workspace.read_logical_bytes(WorkspacePath("missing.bsl")) is None


def test_extension_has_only_maps_confirmed_missing_file_to_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, _, _ = _workspace(tmp_path)
    missing = WorkspacePath("missing.bsl")
    assert workspace.extension_has(missing) is False

    def denied(self: ResumableFilesystemWorkspace, path: WorkspacePath) -> bytes:
        try:
            raise PermissionError("denied")
        except PermissionError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.READ_FAILED,
                "workspace file cannot be read",
                path=path,
            ) from exc

    monkeypatch.setattr(ResumableFilesystemWorkspace, "read_bytes", denied)
    with pytest.raises(WorkspaceError, match="cannot be read"):
        workspace.extension_has(WorkspacePath("module.bsl"))


def test_scope_summary_does_not_infer_scope_from_path_prefix(tmp_path: Path) -> None:
    workspace, base, _ = _workspace(tmp_path)
    nested = base / "extension"
    nested.mkdir()
    (nested / "module.bsl").write_bytes(b"base nested\n")
    baseline = workspace.create_task_baseline()

    workspace.bind_target(MutationTarget.BASE_CONFIGURATION)
    workspace.write_bytes(WorkspacePath("extension/module.bsl"), b"base nested changed\n")
    workspace.bind_target(MutationTarget.EXTENSION)
    workspace.write_bytes(WorkspacePath("module.bsl"), b"extension changed\n")

    summary = workspace.diff_scope_summary(baseline)

    assert summary[MutationTarget.BASE_CONFIGURATION.value] == {
        "changed_files": 1,
        "paths": ["extension/module.bsl"],
    }
    assert summary[MutationTarget.EXTENSION.value] == {
        "changed_files": 1,
        "paths": ["extension/module.bsl"],
    }


def test_copy_extension_source_is_independent_from_template(tmp_path: Path) -> None:
    template = tmp_path / "template"
    template.mkdir()
    (template / "Configuration.xml").write_bytes(b"template")
    destination = tmp_path / "owned"
    copy_extension_source(template, destination)
    (destination / "Configuration.xml").write_bytes(b"owned")
    assert (template / "Configuration.xml").read_bytes() == b"template"


def test_copy_extension_source_rejects_template_destination_overlap(tmp_path: Path) -> None:
    destination = tmp_path / "owned"

    with pytest.raises(WorkspaceError, match="must not overlap"):
        copy_extension_source(tmp_path, destination)

    assert not destination.exists()


def test_copy_extension_source_rejects_overlap_hidden_by_ancestor_alias(
    tmp_path: Path,
) -> None:
    actual = tmp_path / "actual"
    template = actual / "template"
    template.mkdir(parents=True)
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(actual, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlink creation is unavailable")
    destination = template / "owned"

    with pytest.raises(WorkspaceError, match="must not overlap"):
        copy_extension_source(alias / "template", destination)

    assert not destination.exists()
