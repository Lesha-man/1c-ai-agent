from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path

import pytest

import agent.runtime as runtime_module
from agent._executor_types import SourceEdit
from agent.authoring import InitialAuthoringDecision, InitialAuthoringResult
from agent.discovery import DiscoveryRequest
from agent.runtime import RuntimeControls, RuntimeRunResult
from agent.runtime_store import (
    MutationWindowStatus,
    RuntimeManifest,
    RuntimeStoreError,
    TaskRunStore,
    state_sha256,
)
from agent.state import Blocker, BlockerKind, TaskState, TaskStatus
from tests.executor_test_support import NOW, ORIGINAL, PATH, UPDATED, FakeWorkspace, _state_and_plan
from tests.test_task_runtime import _identity, _runner, _store_for_executing_state
from tools.workspace import WorkspacePath


class _RacingAuthor:
    def __init__(self, workspace: FakeWorkspace) -> None:
        self.workspace = workspace

    async def author(self, *_args: object, **_kwargs: object) -> InitialAuthoringResult:
        self.workspace.write_bytes(WorkspacePath(PATH.value), b"external concurrent edit")
        return InitialAuthoringResult(
            InitialAuthoringDecision.SUCCEEDED,
            (SourceEdit(PATH, hashlib.sha256(ORIGINAL).hexdigest(), UPDATED),),
            "authored against the previous checkpoint",
        )


class _NeverOrchestrator:
    def __init__(self) -> None:
        self.calls = 0

    async def run(self, *_args: object, **_kwargs: object) -> object:
        self.calls += 1
        raise AssertionError("orchestrator must not run after checkpoint drift")


@pytest.mark.asyncio
async def test_preflight_rejects_missing_required_plan_before_external_setup(tmp_path: Path) -> None:
    workspace = FakeWorkspace()
    state, _ = _state_and_plan()
    store = _store_for_executing_state(tmp_path, workspace)
    (store.task_dir / "plan.json").unlink()
    runner = _runner(workspace)

    result = await runner.preflight_resume(store)

    assert isinstance(result, RuntimeRunResult)
    assert result.runtime_blocked
    assert "plan" in result.reason
    assert store.mutation_window_status() is MutationWindowStatus.CLOSED
    assert store.load_state() == state


@pytest.mark.asyncio
async def test_checkpoint_is_revalidated_after_authoring_before_mutation_window(
    tmp_path: Path,
) -> None:
    workspace = FakeWorkspace()
    state, _ = _state_and_plan()
    store = _store_for_executing_state(tmp_path, workspace)
    checkpoint_before = store.load_manifest().checkpoint.snapshot_id
    orchestrator = _NeverOrchestrator()
    runner = _runner(
        workspace,
        authoring=_RacingAuthor(workspace),
        orchestrator=orchestrator,
    )

    result = await runner.run(
        store,
        DiscoveryRequest(state.goal, ("Calculation",)),
        now=lambda: NOW,
    )

    assert result.runtime_blocked
    assert "outside the durable task lifecycle" in result.reason
    assert orchestrator.calls == 0
    assert store.mutation_window_status() is MutationWindowStatus.CLOSED
    assert store.load_manifest().checkpoint.snapshot_id == checkpoint_before


@pytest.mark.asyncio
async def test_blocked_durable_task_resumes_through_fresh_planning(tmp_path: Path) -> None:
    workspace = FakeWorkspace()
    state, _ = _state_and_plan()
    store = _store_for_executing_state(tmp_path, workspace)
    blocked = state.transition(
        TaskStatus.BLOCKED,
        updated_at=NOW,
        blocker=Blocker(BlockerKind.MISSING_PREREQUISITE, "operator can now retry"),
    )
    store.save_state(blocked)
    checkpoint = workspace.create_attempt_snapshot()
    store.save_checkpoint(blocked, checkpoint, updated_at=NOW)
    runner = _runner(workspace)

    prepared = await runner._prepare_resume(  # noqa: SLF001
        store,
        now=lambda: NOW,
        controls=RuntimeControls(),
    )

    assert isinstance(prepared, TaskState)
    assert prepared.status is TaskStatus.PLANNING
    assert prepared.blocker is None
    assert store.load_state().status is TaskStatus.PLANNING


@pytest.mark.asyncio
async def test_preflight_workspace_scans_use_thread_offload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = FakeWorkspace()
    store = _store_for_executing_state(tmp_path, workspace)
    runner = _runner(workspace)
    called: list[str] = []

    async def fake_to_thread(
        function: Callable[..., object],
        *args: object,
        **kwargs: object,
    ) -> object:
        called.append(getattr(function, "__name__", "call"))
        return function(*args, **kwargs)

    monkeypatch.setattr(runtime_module.asyncio, "to_thread", fake_to_thread)

    assert await runner.preflight_resume(store) is None
    assert "diff" in called
    assert "create_attempt_snapshot" in called


def test_failed_store_initialization_removes_owned_partial_task_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = FakeWorkspace()
    state, _ = _state_and_plan()
    baseline = workspace.create_task_baseline()
    identity = _identity()
    manifest = RuntimeManifest(
        task_id=state.task_id,
        workspace_id=workspace.workspace_id,
        workspace_root=str(workspace.root.resolve(strict=False)),
        config_fingerprint=identity.config_fingerprint,
        source_origin=identity.source_origin,
        source_revision=identity.source_revision,
        baseline=baseline,
        checkpoint=baseline,
        checkpoint_state_sha256=state_sha256(state),
        created_at=state.created_at,
        updated_at=state.updated_at,
    )
    store = TaskRunStore(tmp_path / "partial-task")
    original_write = store._write_json  # noqa: SLF001

    def fail_manifest(name: str, payload: object) -> None:
        if name == "runtime.json":
            raise RuntimeStoreError("synthetic manifest write failure")
        original_write(name, payload)

    monkeypatch.setattr(store, "_write_json", fail_manifest)

    with pytest.raises(RuntimeStoreError, match="synthetic"):
        store.initialize(state, manifest)

    assert not store.task_dir.exists()