from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from agent._planner_types import Plan
from agent.authoring import InitialAuthoringDecision, InitialAuthoringResult
from agent.change_policy import ChangeMode, MutationTarget
from agent.state import PlanRevision, TaskState
from integrations.change_mode import (
    ChangeModeError,
    ChangeTargetStore,
    PolicyAwareInitialAuthor,
    change_target_fingerprint,
    extension_eligibility,
)
from integrations.scoped_workspace import ScopedRuntimeWorkspace
from tests.executor_test_support import NOW, PATH, _state_and_plan
from tools.model import DEFAULT_MODEL_CONTROLS, ModelControls
from tools.workspace import WorkspacePath, WorkspaceSnapshot

_SAFE_PATH = "Ext/ManagedApplicationModule.bsl"


class _Author:
    async def author(
        self,
        state: TaskState,
        plan: Plan,
        *,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> InitialAuthoringResult:
        del state, plan, controls
        return InitialAuthoringResult(InitialAuthoringDecision.SUCCEEDED, (), "delegated")


class _CheckpointStore:
    def __init__(self) -> None:
        self.snapshots: list[WorkspaceSnapshot] = []

    def save_checkpoint(
        self,
        state: TaskState,
        checkpoint: WorkspaceSnapshot,
        *,
        updated_at: str,
    ) -> object:
        assert updated_at == state.updated_at
        self.snapshots.append(checkpoint)
        return object()


def _safe_plan(plan: Plan) -> Plan:
    return replace(
        plan,
        resources=tuple(
            replace(item, reference=_SAFE_PATH) if item.mutating else item
            for item in plan.resources
        ),
    )


def _workspace(tmp_path: Path, *, include_source: bool = True) -> ScopedRuntimeWorkspace:
    tmp_path.mkdir(parents=True, exist_ok=True)
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir()
    extension.mkdir()

    base_server = base / PATH.value
    base_server.parent.mkdir(parents=True)
    base_server.write_bytes(b"base")
    extension_server = extension / PATH.value
    extension_server.parent.mkdir(parents=True)
    extension_server.write_bytes(b"extension")

    base_safe = base / _SAFE_PATH
    base_safe.parent.mkdir(parents=True, exist_ok=True)
    base_safe.write_bytes(b"base-safe")
    if include_source:
        extension_safe = extension / _SAFE_PATH
        extension_safe.parent.mkdir(parents=True, exist_ok=True)
        extension_safe.write_bytes(b"extension-safe")

    return ScopedRuntimeWorkspace(
        base,
        extension,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )


def _replanned_state(state: TaskState) -> TaskState:
    return replace(
        state,
        plan_revisions=(
            *state.plan_revisions,
            PlanRevision(2, "plan-26", NOW, "accepted replan"),
        ),
    )


def test_repository_eligibility_requires_certified_extension_owned_bsl(
    tmp_path: Path,
) -> None:
    _, plan = _state_and_plan()
    safe_plan = _safe_plan(plan)
    supported = extension_eligibility(safe_plan, _workspace(tmp_path / "yes"))
    unsupported = extension_eligibility(
        safe_plan,
        _workspace(tmp_path / "no", include_source=False),
    )
    assert supported.supported
    assert not unsupported.supported
    assert _SAFE_PATH in unsupported.reason


def test_repository_eligibility_rejects_server_common_module_even_when_owned(
    tmp_path: Path,
) -> None:
    _, plan = _state_and_plan()
    unsupported = extension_eligibility(plan, _workspace(tmp_path))
    assert not unsupported.supported
    assert PATH.value in unsupported.reason
    assert "safe extension attachment mode" in unsupported.reason


@pytest.mark.asyncio
async def test_policy_author_checkpoints_extension_target_before_delegating(
    tmp_path: Path,
) -> None:
    state, plan = _state_and_plan()
    plan = _safe_plan(plan)
    workspace = _workspace(tmp_path)
    workspace.create_task_baseline()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    checkpoints = _CheckpointStore()
    author = PolicyAwareInitialAuthor(
        _Author(),
        workspace,
        store,
        checkpoints,
        mode=ChangeMode.EXTENSION_FIRST,
        allow_direct_fallback=False,
    )

    result = await author.author(state, plan)

    assert result.decision is InitialAuthoringDecision.SUCCEEDED
    assert workspace.mutation_target is MutationTarget.EXTENSION
    assert workspace.policy_fingerprint is not None
    assert len(checkpoints.snapshots) == 1
    record = store.load()
    assert record is not None and record.mutation_target is MutationTarget.EXTENSION
    assert workspace.policy_fingerprint == change_target_fingerprint(record)
    assert (
        store.assert_resume(
            state=state,
            mode=ChangeMode.EXTENSION_FIRST,
            workspace=workspace,
        )
        == record
    )


def test_blocked_decision_is_durable_and_can_be_replanned(tmp_path: Path) -> None:
    _, plan = _state_and_plan()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_ONLY,
        target=None,
        plan=plan,
        reason="template does not own path",
    )
    record = store.load()
    assert record is not None and record.mutation_target is None
    store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_ONLY,
        target=MutationTarget.EXTENSION,
        plan=plan,
        reason="new validated plan is extension-safe",
    )
    selected = store.load()
    assert selected is not None and selected.mutation_target is MutationTarget.EXTENSION


def test_selected_target_survives_replan_and_updates_latest_provenance(tmp_path: Path) -> None:
    _, plan = _state_and_plan()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    selected = store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_FIRST,
        target=MutationTarget.EXTENSION,
        plan=plan,
        reason="safe",
    )
    replanned = replace(plan, plan_id="plan-26", revision=2)

    updated = store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_FIRST,
        target=MutationTarget.EXTENSION,
        plan=replanned,
        reason="still safe",
    )

    assert updated.mutation_target is selected.mutation_target
    assert (updated.plan_id, updated.plan_revision) == ("plan-26", 2)
    assert change_target_fingerprint(updated) == change_target_fingerprint(selected)
    assert store.load() == updated
    with pytest.raises(ChangeModeError, match="different durable mutation target"):
        store.record_decision(
            task_id=plan.task_id,
            mode=ChangeMode.EXTENSION_FIRST,
            target=MutationTarget.BASE_CONFIGURATION,
            plan=replanned,
            reason="fallback requested",
        )


def test_resume_allows_stale_replan_provenance_only_before_mutation(tmp_path: Path) -> None:
    state, plan = _state_and_plan()
    workspace = _workspace(tmp_path)
    workspace.create_task_baseline()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    selected = store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_FIRST,
        target=MutationTarget.EXTENSION,
        plan=plan,
        reason="safe",
    )
    workspace.bind_policy(change_target_fingerprint(selected), MutationTarget.EXTENSION)
    replanned_state = _replanned_state(state)

    assert (
        store.assert_resume(
            state=replanned_state,
            mode=ChangeMode.EXTENSION_FIRST,
            workspace=workspace,
        )
        == selected
    )

    in_progress = replanned_state.start_attempt(
        attempt_id="attempt-2",
        plan_revision=2,
        started_at=NOW,
    )
    with pytest.raises(ChangeModeError, match="latest persisted plan provenance"):
        store.assert_resume(
            state=in_progress,
            mode=ChangeMode.EXTENSION_FIRST,
            workspace=workspace,
        )


def test_sidecar_before_checkpoint_crash_resumes_only_pre_mutation(tmp_path: Path) -> None:
    state, plan = _state_and_plan()
    workspace = _workspace(tmp_path)
    workspace.create_task_baseline()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    selected = store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_FIRST,
        target=MutationTarget.EXTENSION,
        plan=plan,
        reason="safe",
    )

    assert workspace.policy_fingerprint is None
    assert (
        store.assert_resume(
            state=state,
            mode=ChangeMode.EXTENSION_FIRST,
            workspace=workspace,
        )
        == selected
    )
    assert workspace.policy_fingerprint is None

    in_progress = state.start_attempt(
        attempt_id="attempt-1",
        plan_revision=1,
        started_at=NOW,
    )
    with pytest.raises(ChangeModeError, match="missing checkpointed policy provenance"):
        store.assert_resume(
            state=in_progress,
            mode=ChangeMode.EXTENSION_FIRST,
            workspace=workspace,
        )


def test_resume_fails_closed_if_change_mode_changes(tmp_path: Path) -> None:
    state, plan = _state_and_plan()
    workspace = _workspace(tmp_path)
    workspace.create_task_baseline()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    record = store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_FIRST,
        target=MutationTarget.EXTENSION,
        plan=plan,
        reason="safe",
    )
    workspace.bind_policy(change_target_fingerprint(record), MutationTarget.EXTENSION)

    with pytest.raises(ChangeModeError, match="change mode changed"):
        store.assert_resume(
            state=state,
            mode=ChangeMode.DIRECT,
            workspace=workspace,
        )
    assert workspace.extension_has(WorkspacePath(PATH.value))


@pytest.mark.asyncio
async def test_resume_detects_change_target_sidecar_target_tampering(tmp_path: Path) -> None:
    state, plan = _state_and_plan()
    plan = _safe_plan(plan)
    workspace = _workspace(tmp_path)
    workspace.create_task_baseline()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    checkpoints = _CheckpointStore()
    author = PolicyAwareInitialAuthor(
        _Author(),
        workspace,
        store,
        checkpoints,
        mode=ChangeMode.EXTENSION_FIRST,
        allow_direct_fallback=False,
    )
    assert (await author.author(state, plan)).decision is InitialAuthoringDecision.SUCCEEDED

    path = task_dir / "change-target.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["mutation_target"] = MutationTarget.BASE_CONFIGURATION.value
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ChangeModeError, match="checkpointed policy provenance"):
        store.assert_resume(
            state=state,
            mode=ChangeMode.EXTENSION_FIRST,
            workspace=workspace,
        )
