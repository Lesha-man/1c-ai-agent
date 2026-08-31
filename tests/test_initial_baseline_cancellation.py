from __future__ import annotations

import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import pytest

from agent.change_policy import ChangeMode
from integrations import _initial_baseline, local_runtime_base
from integrations._initial_baseline import InitialBaselineCancelled, capture_initial_baseline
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
        super().__init__(workspace_root, state_root=state_root)

    def _add_scanned_file(
        self,
        candidate: Path,
        found: dict[WorkspacePath, tuple[str, int, bytes]],
        include_bytes: bool,
    ) -> None:
        self.scan_started.set()
        time.sleep(0.02)
        super()._add_scanned_file(candidate, found, include_bytes)


class _InstrumentedMetadataWorkspace(ResumableFilesystemWorkspace):
    def __init__(self, workspace_root: Path, *, state_root: Path) -> None:
        self.metadata_threads: set[int] = set()
        self._metadata_threads_lock = threading.Lock()
        super().__init__(workspace_root, state_root=state_root)

    def _add_metadata_file(
        self,
        candidate: Path,
        found: dict[WorkspacePath, tuple[int, int, int, int, int]],
    ) -> None:
        with self._metadata_threads_lock:
            self.metadata_threads.add(threading.get_ident())
        time.sleep(0.01)
        super()._add_metadata_file(candidate, found)


def _write_configuration_tree(root: Path, *, count: int = 64) -> None:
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
        assert len(baseline.files) == 64
        assert workspace.create_task_baseline() == baseline
    finally:
        workspace.cleanup()


def test_controlled_initial_baseline_collects_metadata_generation_in_parallel(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    _write_configuration_tree(source)
    workspace = _InstrumentedMetadataWorkspace(source, state_root=tmp_path / "state")
    try:
        baseline = capture_initial_baseline(
            workspace,
            OperationControls(timeout_seconds=30.0),
        )

        assert len(baseline.files) == 64
        assert len(workspace.metadata_threads) > 1
        assert workspace.create_task_baseline() == baseline
    finally:
        workspace.cleanup()


def test_exact_scan_batches_are_bounded_and_preserve_order(tmp_path: Path) -> None:
    candidates = [
        tmp_path / f"Group{index // 10}" / f"File{index:03d}.xml"
        for index in range(130)
    ]

    batches = _initial_baseline._exact_candidate_batches(candidates)

    assert tuple(len(batch) for batch in batches) == (64, 64, 2)
    assert tuple(item for batch in batches for item in batch) == tuple(candidates)


@pytest.mark.skipif(os.name != "nt", reason="Windows anchored batch reuse")
def test_controlled_initial_baseline_reuses_windows_root_and_top_level_handles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    _write_configuration_tree(source, count=48)
    workspace = ResumableFilesystemWorkspace(source, state_root=tmp_path / "state")
    original_root_open = vars(_initial_baseline)["_win_open_read_root"]
    original_directory_open = vars(_initial_baseline)["_open_windows_directory"]
    root_opens = 0
    common_modules_opens = 0

    def counted_root_open(api: Any, root: Path) -> Any:
        nonlocal root_opens
        root_opens += 1
        return original_root_open(api, root)

    def counted_directory_open(api: Any, parent: Any, name: str) -> Any:
        nonlocal common_modules_opens
        if name == "CommonModules":
            common_modules_opens += 1
        return original_directory_open(api, parent, name)

    monkeypatch.setattr(_initial_baseline, "_win_open_read_root", counted_root_open)
    monkeypatch.setattr(
        _initial_baseline,
        "_open_windows_directory",
        counted_directory_open,
    )
    try:
        baseline = capture_initial_baseline(
            workspace,
            OperationControls(timeout_seconds=30.0),
        )

        assert len(baseline.files) == 48
        assert root_opens == 1
        assert common_modules_opens == 1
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
