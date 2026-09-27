from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent.change_policy import ChangeMode, MutationTarget
from agent.report import FinalReport
from agent.runtime import RuntimeRunResult
from agent.runtime_store import TaskRunStore
from agent.state import TaskState
from integrations import local_runtime_extension_mode as extension_runtime
from integrations.llm import RuntimeModel
from integrations.local_runtime_config import LocalRuntimeConfig, LocalTaskPaths
from integrations.local_runtime_extension_mode import LocalRuntimeSession
from integrations.resumable_workspace import ResumableFilesystemWorkspace
from integrations.scoped_workspace import ScopedRuntimeWorkspace
from tools.workspace import WorkspacePath, WorkspaceSnapshot

NOW = "2026-08-31T06:30:00Z"


class _ManifestStore:
    def __init__(self, baseline: WorkspaceSnapshot) -> None:
        self._baseline = baseline

    def load_manifest(self) -> object:
        return SimpleNamespace(baseline=self._baseline)


class _Model:
    def provenance(self) -> object:
        return SimpleNamespace(provider="test", model="test", sdk_version="test")


def _workspace(tmp_path: Path) -> ScopedRuntimeWorkspace:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir()
    extension.mkdir()
    (base / "Base.bsl").write_text("before\n", encoding="utf-8")
    (extension / "Extension.bsl").write_text("before\n", encoding="utf-8")
    return ScopedRuntimeWorkspace(
        base,
        extension,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )


def _count_child_diffs(
    workspace: ScopedRuntimeWorkspace,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, int]:
    counts = {"base": 0, "extension": 0}
    base_diff = workspace._base.diff
    extension_diff = workspace._extension.diff

    def counted_base(*args: Any, **kwargs: Any) -> Any:
        counts["base"] += 1
        return base_diff(*args, **kwargs)

    def counted_extension(*args: Any, **kwargs: Any) -> Any:
        counts["extension"] += 1
        return extension_diff(*args, **kwargs)

    monkeypatch.setattr(workspace._base, "diff", counted_base)
    monkeypatch.setattr(workspace._extension, "diff", counted_extension)
    return counts


def test_scoped_diff_with_scope_summary_scans_each_scope_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = _workspace(tmp_path)
    baseline = workspace.create_task_baseline()
    workspace.write_bytes(WorkspacePath("Base.bsl"), b"after\n")
    workspace.bind_target(MutationTarget.EXTENSION)
    workspace.write_bytes(WorkspacePath("Extension.bsl"), b"after\n")
    counts = _count_child_diffs(workspace, monkeypatch)

    diff, scopes = workspace.diff_with_scope_summary(baseline)

    assert counts == {"base": 1, "extension": 1}
    assert [item.path.value for item in diff.stats] == [
        "Base.bsl",
        "extension/Extension.bsl",
    ]
    assert scopes == {
        "base_configuration": {"changed_files": 1, "paths": ["Base.bsl"]},
        "extension": {"changed_files": 1, "paths": ["extension/Extension.bsl"]},
    }


def test_extension_finalize_uses_authoritative_namespaced_changed_resources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = _workspace(tmp_path)
    baseline = workspace.create_task_baseline()
    workspace.bind_target(MutationTarget.EXTENSION)
    workspace.write_bytes(WorkspacePath("Extension.bsl"), b"after\n")

    monkeypatch.setattr(
        extension_runtime,
        "build_final_report",
        lambda *_args, **_kwargs: FinalReport(
            {
                "changed_resources": ["Extension.bsl", "extension/Extension.bsl"],
                "attempts": [{"changed_resources": ["Extension.bsl"]}],
            }
        ),
    )

    session = object.__new__(LocalRuntimeSession)
    session.workspace = cast(ResumableFilesystemWorkspace, workspace)
    session.store = cast(TaskRunStore, _ManifestStore(baseline))
    session.paths = cast(LocalTaskPaths, SimpleNamespace(task_dir=tmp_path))
    session.config = cast(
        LocalRuntimeConfig,
        SimpleNamespace(change_mode=ChangeMode.EXTENSION_FIRST),
    )
    session.model = cast(RuntimeModel, _Model())
    session.environment = cast(
        Any,
        SimpleNamespace(validate_immutable_sources=lambda: None),
    )

    state = TaskState.create(task_id="extension-finalize-paths", goal="test", created_at=NOW)
    finalized = session.finalize(RuntimeRunResult(state, "complete"))
    payload = finalized.report.to_dict()

    assert payload["changed_resources"] == ["extension/Extension.bsl"]
    attempts = cast(list[dict[str, object]], payload["attempts"])
    assert attempts[0]["changed_resources"] == ["Extension.bsl"]


def test_extension_finalize_reuses_one_structural_scoped_diff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = _workspace(tmp_path)
    baseline = workspace.create_task_baseline()
    workspace.write_bytes(WorkspacePath("Base.bsl"), b"after\n")
    workspace.bind_target(MutationTarget.EXTENSION)
    workspace.write_bytes(WorkspacePath("Extension.bsl"), b"after\n")
    counts = _count_child_diffs(workspace, monkeypatch)

    session = object.__new__(LocalRuntimeSession)
    session.workspace = cast(ResumableFilesystemWorkspace, workspace)
    session.store = cast(TaskRunStore, _ManifestStore(baseline))
    session.paths = cast(LocalTaskPaths, SimpleNamespace(task_dir=tmp_path))
    session.config = cast(LocalRuntimeConfig, SimpleNamespace(change_mode=ChangeMode.DIRECT))
    session.model = cast(RuntimeModel, _Model())
    session.environment = cast(
        Any,
        SimpleNamespace(validate_immutable_sources=lambda: None),
    )
    state = TaskState.create(task_id="extension-finalize", goal="test", created_at=NOW)

    finalized = session.finalize(RuntimeRunResult(state, "complete"))

    assert counts == {"base": 1, "extension": 1}
    payload = finalized.report.to_dict()
    assert payload["diff_scopes"] == {
        "base_configuration": {"changed_files": 1, "paths": ["Base.bsl"]},
        "extension": {"changed_files": 1, "paths": ["extension/Extension.bsl"]},
    }
