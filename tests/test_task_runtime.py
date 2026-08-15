from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest

from agent._executor_types import SourceEdit
from agent._orchestrator_types import OrchestrationDecision, OrchestrationResult
from agent._planner_types import PlanningResult
from agent.authoring import (
    InitialAuthoringDecision,
    InitialAuthoringResult,
)
from agent.discovery import DiscoveryBundle, DiscoveryRequest
from agent.runtime import (
    DiscoveryPort,
    InitialAuthoringPort,
    InterruptedRunRecovery,
    OrchestrationPort,
    PlannerPort,
    RuntimeIdentity,
    TaskRunner,
)
from agent.runtime_store import (
    MutationWindowStatus,
    RuntimeManifest,
    RuntimeStoreError,
    TaskRunStore,
    config_fingerprint,
    state_sha256,
)
from agent.state import Blocker, BlockerKind, EvidenceKind, EvidenceRef, TaskState, TaskStatus
from tests.executor_test_support import (
    NOW,
    ORIGINAL,
    PATH,
    UPDATED,
    FakeWorkspace,
    _state_and_plan,
)
from tools.workspace import Workspace, WorkspacePath


class _UnusedDiscovery:
    async def discover(self, *_args: object, **_kwargs: object) -> DiscoveryBundle:
        raise AssertionError("discovery should not run")


class _FailingDiscovery:
    async def discover(self, *_args: object, **_kwargs: object) -> DiscoveryBundle:
        raise RuntimeError("api_key=super-secret")


class _UnusedPlanner:
    async def plan(self, *_args: object, **_kwargs: object) -> PlanningResult:
        raise AssertionError("planner should not run")


class _UnusedOrchestrator:
    async def run(self, *_args: object, **_kwargs: object) -> OrchestrationResult:
        raise AssertionError("orchestrator should not run")


class _BlockingAuthor:
    async def author(self, *_args: object, **_kwargs: object) -> InitialAuthoringResult:
        return InitialAuthoringResult(
            InitialAuthoringDecision.BLOCKED,
            (),
            "authoring intentionally blocked",
        )


class _SuccessfulAuthor:
    async def author(self, *_args: object, **_kwargs: object) -> InitialAuthoringResult:
        edit = SourceEdit(PATH, hashlib.sha256(ORIGINAL).hexdigest(), UPDATED)
        return InitialAuthoringResult(
            InitialAuthoringDecision.SUCCEEDED,
            (edit,),
            "edit authored",
        )


class _CrashingOrchestrator:
    def __init__(self, workspace: FakeWorkspace) -> None:
        self._workspace = workspace

    async def run(self, *_args: object, **_kwargs: object) -> OrchestrationResult:
        self._workspace.write_bytes(WorkspacePath(PATH.value), UPDATED.encode("utf-8"))
        raise RuntimeError("api_key=super-secret")


class _ReturningOrchestrator:
    def __init__(self, workspace: FakeWorkspace) -> None:
        self._workspace = workspace

    async def run(self, state: object, *_args: object, **_kwargs: object) -> OrchestrationResult:
        assert isinstance(state, TaskState)
        self._workspace.write_bytes(WorkspacePath(PATH.value), UPDATED.encode("utf-8"))
        blocked = state.transition(
            TaskStatus.BLOCKED,
            updated_at=NOW,
            blocker=Blocker(BlockerKind.SAFETY_BOUNDARY, "synthetic blocked result"),
        )
        return OrchestrationResult(
            OrchestrationDecision.BLOCKED,
            blocked,
            "synthetic blocked result",
        )


@dataclass
class _Recovery:
    calls: int = 0

    async def recover_disposable_environment(self, *_args: object, **_kwargs: object) -> str:
        self.calls += 1
        return "fresh disposable TEST environment recreated"


def _identity() -> RuntimeIdentity:
    return RuntimeIdentity(
        config_fingerprint({"provider": "scripted", "model": "fake"}),
        "fixture",
        "revision-1",
    )


def _runner(
    workspace: FakeWorkspace,
    *,
    discovery: object | None = None,
    planner: object | None = None,
    authoring: object | None = None,
    orchestrator: object | None = None,
    recovery: _Recovery | None = None,
) -> TaskRunner:
    return TaskRunner(
        cast(DiscoveryPort, discovery or _UnusedDiscovery()),
        cast(PlannerPort, planner or _UnusedPlanner()),
        cast(InitialAuthoringPort, authoring or _BlockingAuthor()),
        cast(OrchestrationPort, orchestrator or _UnusedOrchestrator()),
        cast(Workspace, workspace),
        _identity(),
        interrupted_recovery=cast(InterruptedRunRecovery | None, recovery),
    )


def _store_for_executing_state(tmp_path: Path, workspace: FakeWorkspace) -> TaskRunStore:
    state, plan = _state_and_plan()
    store = TaskRunStore(tmp_path / state.task_id)
    baseline = workspace.create_task_baseline()
    manifest = RuntimeManifest(
        task_id=state.task_id,
        workspace_id=workspace.workspace_id,
        workspace_root=str(workspace.root.resolve(strict=False)),
        config_fingerprint=_identity().config_fingerprint,
        source_origin="fixture",
        source_revision="revision-1",
        baseline=baseline,
        checkpoint=baseline,
        checkpoint_state_sha256=state_sha256(state),
        created_at=state.created_at,
        updated_at=state.updated_at,
    )
    store.initialize(state, manifest)
    store.save_plan(plan)
    return store


@pytest.mark.asyncio
async def test_orchestration_failure_leaves_durable_ambiguous_window(tmp_path: Path) -> None:
    workspace = FakeWorkspace()
    state, _ = _state_and_plan()
    store = _store_for_executing_state(tmp_path, workspace)
    runner = _runner(
        workspace,
        authoring=_SuccessfulAuthor(),
        orchestrator=_CrashingOrchestrator(workspace),
    )

    result = await runner.run(
        store,
        DiscoveryRequest(state.goal, ("Calculation",)),
        now=lambda: NOW,
    )

    assert result.ambiguous_mutation is True
    assert "super-secret" not in result.reason
    assert "RuntimeError" in result.reason
    assert store.load_state() == state
    marker = store.load_mutation_window()
    assert marker is not None
    assert marker.pre_state == state
    assert store.mutation_window_status() is MutationWindowStatus.AMBIGUOUS


@pytest.mark.asyncio
async def test_resume_refuses_ambiguous_mutation_without_test_recovery(tmp_path: Path) -> None:
    workspace = FakeWorkspace()
    state, _ = _state_and_plan()
    store = _store_for_executing_state(tmp_path, workspace)
    store.open_mutation_window(state, opened_at=NOW)
    workspace.write_bytes(WorkspacePath(PATH.value), UPDATED.encode("utf-8"))

    result = await _runner(workspace).run(
        store,
        DiscoveryRequest(state.goal, ("Calculation",)),
        now=lambda: NOW,
    )

    assert result.ambiguous_mutation is True
    assert result.runtime_blocked is True
    assert store.mutation_window_status() is MutationWindowStatus.AMBIGUOUS
    assert workspace.read_bytes(WorkspacePath(PATH.value)) == UPDATED.encode("utf-8")


@pytest.mark.asyncio
async def test_resume_recovers_torn_post_state_to_pre_call_checkpoint(tmp_path: Path) -> None:
    workspace = FakeWorkspace()
    state, _ = _state_and_plan()
    store = _store_for_executing_state(tmp_path, workspace)
    store.open_mutation_window(state, opened_at=NOW)
    workspace.write_bytes(WorkspacePath(PATH.value), UPDATED.encode("utf-8"))
    bogus = state.add_evidence(
        EvidenceRef(
            evidence_id="torn-post-state",
            kind=EvidenceKind.IMPLEMENTATION,
            source="runtime.test",
            recorded_at=NOW,
            summary="state write happened before checkpoint write",
        ),
        updated_at=NOW,
    )
    store.save_state(bogus)
    recovery = _Recovery()

    result = await _runner(workspace, recovery=recovery).run(
        store,
        DiscoveryRequest(state.goal, ("Calculation",)),
        now=lambda: NOW,
    )

    assert recovery.calls == 1
    assert workspace.rollback_count == 1
    assert result.state.status is TaskStatus.BLOCKED
    assert "torn-post-state" not in {item.evidence_id for item in result.state.evidence}
    assert any(item.source == "agent.runtime" for item in result.state.evidence)
    assert store.mutation_window_status() is MutationWindowStatus.CLOSED


@pytest.mark.asyncio
async def test_discovery_exception_is_sanitized_and_durably_blocked(tmp_path: Path) -> None:
    workspace = FakeWorkspace()
    state, _ = _state_and_plan()
    store = TaskRunStore(tmp_path / state.task_id)
    runner = _runner(workspace, discovery=_FailingDiscovery())
    runner.initialize_task(
        store,
        task_id=state.task_id,
        goal=state.goal,
        now=state.created_at,
        max_attempts=state.max_attempts,
    )

    result = await runner.run(
        store,
        DiscoveryRequest(state.goal, ("Calculation",)),
        now=lambda: NOW,
    )

    persisted = store.load_state()
    assert result.state.status is TaskStatus.BLOCKED
    assert persisted.status is TaskStatus.BLOCKED
    assert persisted.blocker is not None
    assert "RuntimeError" in persisted.blocker.summary
    assert "super-secret" not in persisted.blocker.summary
    assert "super-secret" not in result.reason
    assert store.mutation_window_status() is MutationWindowStatus.CLOSED


@pytest.mark.asyncio
async def test_post_mutation_checkpoint_failure_remains_ambiguous(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = FakeWorkspace()
    state, _ = _state_and_plan()
    store = _store_for_executing_state(tmp_path, workspace)
    runner = _runner(
        workspace,
        authoring=_SuccessfulAuthor(),
        orchestrator=_ReturningOrchestrator(workspace),
    )

    def fail_checkpoint(*_args: object, **_kwargs: object) -> None:
        raise RuntimeStoreError("api_key=super-secret")

    monkeypatch.setattr(store, "save_checkpoint", fail_checkpoint)

    result = await runner.run(
        store,
        DiscoveryRequest(state.goal, ("Calculation",)),
        now=lambda: NOW,
    )

    assert result.ambiguous_mutation is True
    assert result.runtime_blocked is True
    assert "RuntimeStoreError" in result.reason
    assert "super-secret" not in result.reason
    assert store.mutation_window_status() is MutationWindowStatus.AMBIGUOUS


@pytest.mark.asyncio
async def test_runtime_initialization_binds_baseline_and_identity(tmp_path: Path) -> None:
    workspace = FakeWorkspace()
    state, plan = _state_and_plan()
    store = TaskRunStore(tmp_path / state.task_id)
    runner = _runner(workspace)

    created = runner.initialize_task(
        store,
        task_id=state.task_id,
        goal=state.goal,
        now=state.created_at,
        max_attempts=state.max_attempts,
    )

    manifest = store.load_manifest()
    assert created.status is TaskStatus.CREATED
    assert manifest.task_id == state.task_id
    assert manifest.baseline == manifest.checkpoint
    assert manifest.config_fingerprint == _identity().config_fingerprint
    assert store.load_plan() is None
    assert plan.task_goal == created.goal
