from __future__ import annotations

from pathlib import Path

from agent.change_policy import MutationTarget
from integrations.scoped_workspace import ScopedRuntimeWorkspace, copy_extension_source
from tools.workspace import WorkspacePath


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


def test_copy_extension_source_is_independent_from_template(tmp_path: Path) -> None:
    template = tmp_path / "template"
    template.mkdir()
    (template / "Configuration.xml").write_bytes(b"template")
    destination = tmp_path / "owned"
    copy_extension_source(template, destination)
    (destination / "Configuration.xml").write_bytes(b"owned")
    assert (template / "Configuration.xml").read_bytes() == b"template"
