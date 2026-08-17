from __future__ import annotations

from pathlib import Path

import pytest

from agent._planner_types import Plan
from agent.authoring import InitialAuthoringDecision, InitialAuthoringResult
from agent.state import TaskState
from agent.change_policy import ChangeMode, MutationTarget
from integrations.change_mode import (
    ChangeModeError,
    ChangeTargetStore,
    PolicyAwareInitialAuthor,
    extension_eligibility,
)
from integrations.scoped_workspace import ScopedRuntimeWorkspace
from tests.executor_test_support import PATH, _state_and_plan
from tools.model import ModelControls
from tools.workspace import WorkspacePath


class _Author:
    async def author(
        self,
        state: TaskState,
        plan: Plan,
        *,
        controls: ModelControls,
    ) -> InitialAuthoringResult:
        del state, plan, controls
        return InitialAuthoringResult(InitialAuthoringDecision.SUCCEEDED, (), "delegated")


def _workspace(tmp_path: Path, *, include_source: bool = True) -> ScopedRuntimeWorkspace:
    tmp_path.mkdir(parents=True, exist_ok=True)
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir()
    extension.mkdir()
    target = base / PATH.value
    target.parent.mkdir(parents=True)
    target.write_text("base", encoding="utf-8")
    if include_source:
        ext_target = extension / PATH.value
        ext_target.parent.mkdir(parents=True)
        ext_target.write_text("extension", encoding="utf-8")
    return ScopedRuntimeWorkspace(
        base,
        extension,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )


def test_repository_eligibility_requires_existing_extension_owned_bsl(tmp_path: Path) -> None:
    _, plan = _state_and_plan()
    supported = extension_eligibility(plan, _workspace(tmp_path / "yes"))
    unsupported = extension_eligibility(plan, _workspace(tmp_path / "no", include_source=False))
    assert supported.supported
    assert not unsupported.supported
    assert PATH.value in unsupported.reason


@pytest.mark.asyncio
async def test_policy_author_persists_extension_target_before_delegating(tmp_path: Path) -> None:
    state, plan = _state_and_plan()
    workspace = _workspace(tmp_path)
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    author = PolicyAwareInitialAuthor(
        _Author(),
        workspace,
        store,
        mode=ChangeMode.EXTENSION_FIRST,
        allow_direct_fallback=False,
    )
    result = await author.author(state, plan)
    assert result.decision is InitialAuthoringDecision.SUCCEEDED
    assert workspace.mutation_target is MutationTarget.EXTENSION
    record = store.load()
    assert record is not None and record.mutation_target is MutationTarget.EXTENSION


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
    assert store.load().mutation_target is MutationTarget.EXTENSION  # type: ignore[union-attr]


def test_resume_fails_closed_if_change_mode_changes(tmp_path: Path) -> None:
    _, plan = _state_and_plan()
    workspace = _workspace(tmp_path)
    workspace.create_task_baseline()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_FIRST,
        target=MutationTarget.EXTENSION,
        plan=plan,
        reason="safe",
    )
    with pytest.raises(ChangeModeError, match="change mode changed"):
        store.assert_resume(
            task_id=plan.task_id,
            mode=ChangeMode.DIRECT,
            workspace=workspace,
        )
    assert workspace.extension_has(WorkspacePath(PATH.value))
