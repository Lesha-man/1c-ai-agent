from __future__ import annotations

import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import cast

import pytest

from agent.change_policy import ChangeMode
from integrations import local_runtime_base
from integrations._initial_baseline import InitialBaselineCancelled, capture_initial_baseline
from integrations.cow_workspace import CopyOnWriteFilesystemWorkspace
from integrations.local_runtime_base import LocalRuntimeError
from integrations.local_runtime_config import LocalRuntimeConfig
from integrations.resumable_workspace import ResumableFilesystemWorkspace
from integrations.scoped_workspace import ScopedRuntimeWorkspace
from tools.onec import CancellationToken, OperationControls
from tools.workspace import WorkspacePath


class _EventCancellation:
    def __init__(self, event: threading.Event) -> None:
        self._event = event

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()


class _SlowResumableWorkspace(ResumableFilesystemWorkspace):
    def __init__(self, workspace_root: Path, *, state_root: Path) -> None:
        self.scan_started = threading.Event()
        self.scan_release = threading.Event()
        super().__init__(workspace_root, state_root=state_root)

    def _add_scanned_file(
        self,
        candidate: Path,
        found: dict[WorkspacePath, tuple[str, int, bytes]],
        include_bytes: bool,
    ) -> None:
        self.scan_started.set()
        if not self.scan_release.wait(timeout=30.0):
            raise AssertionError("test scan release was not signalled")
        super()._add_scanned_file(candidate, found, include_bytes)


def _write_configuration_tree(root: Path, *, count: int = 16) -> None:
    root.mkdir()
    for index in range(count):
        path = root / "CommonModules" / f"Module{index:03d}" / "Ext" / "Module.bsl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"Procedure Test{index}()\nEndProcedure\n",
            encoding="utf-8",
        )


def test_controlled_initial_baseline_cancels_inflight_parallel_scan_and_retries(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    _write_configuration_tree(source)
    workspace = _SlowResumableWorkspace(source, state_root=tmp_path / "state")
    cancelled = threading.Event()
    controls = OperationControls(
        timeout_seconds=30.0,
        cancellation=cast(CancellationToken, _EventCancellation(cancelled)),
    )
    try:
        with ThreadPoolExecutor(max_workers=1) as caller:
            future = caller.submit(capture_initial_baseline, workspace, controls)
            assert workspace.scan_started.wait(timeout=2.0)
            cancelled.set()
            workspace.scan_release.set()
            with pytest.raises(InitialBaselineCancelled, match="cancelled"):
                future.result(timeout=5.0)

        assert workspace._task_baseline is None
        assert not any(
            thread.is_alive() and thread.name.startswith("onec-initial-baseline")
            for thread in threading.enumerate()
        )

        cancelled.clear()
        baseline = capture_initial_baseline(
            workspace,
            OperationControls(timeout_seconds=30.0),
        )
        assert len(baseline.files) == 16
        assert workspace.create_task_baseline() == baseline
    finally:
        workspace.cleanup()


def test_controlled_initial_baseline_preserves_scoped_full_workspace_semantics(
    tmp_path: Path,
) -> None:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    _write_configuration_tree(base, count=2)
    _write_configuration_tree(extension, count=1)
    workspace = ScopedRuntimeWorkspace(
        base,
        extension,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )
    try:
        baseline = capture_initial_baseline(
            workspace,
            OperationControls(timeout_seconds=30.0),
        )
        paths = {item.path.value for item in baseline.files}
        assert paths == {
            "base_configuration/CommonModules/Module000/Ext/Module.bsl",
            "base_configuration/CommonModules/Module001/Ext/Module.bsl",
            "extension/CommonModules/Module000/Ext/Module.bsl",
        }
        assert workspace.create_task_baseline() == baseline
    finally:
        workspace.cleanup()


def test_controlled_initial_baseline_uses_lazy_cow_for_scoped_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    _write_configuration_tree(base, count=2)
    _write_configuration_tree(extension, count=1)
    workspace = ScopedRuntimeWorkspace(
        base,
        extension,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )
    assert isinstance(workspace._base, CopyOnWriteFilesystemWorkspace)
    assert isinstance(workspace._extension, CopyOnWriteFilesystemWorkspace)

    def unexpected_read(*_args: object, **_kwargs: object) -> bytes:
        raise AssertionError("lazy scoped baseline must not read source file contents")

    monkeypatch.setattr(workspace._base, "read_bytes", unexpected_read)
    monkeypatch.setattr(workspace._extension, "read_bytes", unexpected_read)
    try:
        baseline = capture_initial_baseline(
            workspace,
            OperationControls(timeout_seconds=30.0),
        )
        assert len(baseline.files) == 3
        assert workspace.create_task_baseline() == baseline
    finally:
        workspace.cleanup()


def test_new_local_session_bounds_initial_baseline_before_model_setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    _write_configuration_tree(source, count=1)
    config = LocalRuntimeConfig(
        workspace_root=source,
        task_root=tmp_path / "tasks",
        mcp_root=tmp_path / "mcp",
        skills_root=tmp_path / "skills",
        python_executable=Path(sys.executable),
        onec_executable=tmp_path / "1cv8.exe",
        provider="openai",
        model="gpt-test",
        api_key_env="OPENAI_API_KEY",
        reasoning_effort="medium",
        source_origin="test",
        source_revision="revision",
        operation_timeout_seconds=1e-9,
        change_mode=ChangeMode.DIRECT,
    )
    monkeypatch.setattr(
        local_runtime_base,
        "resolve_onec_executable",
        lambda _path: (config.onec_executable, None),
    )
    monkeypatch.setattr(
        local_runtime_base,
        "create_runtime_model",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("model setup must not run after baseline timeout")
        ),
    )

    with pytest.raises(LocalRuntimeError, match="initial workspace baseline exceeded its timeout"):
        local_runtime_base.create_new_local_session(
            config,
            task_id="task-0001",
            goal="Change one module",
            now="2026-08-30T11:00:00Z",
        )

    paths = config.task_paths("task-0001")
    assert not paths.task_dir.exists()
    if os.name == "nt":
        assert not paths.workspace_state_root.exists()
    else:
        assert paths.workspace_state_root.is_dir()
        entries = {item.name for item in paths.workspace_state_root.iterdir()}
        assert entries <= {"blobs"}
        blobs = paths.workspace_state_root / "blobs"
        if blobs.exists():
            assert not any(blobs.iterdir())
