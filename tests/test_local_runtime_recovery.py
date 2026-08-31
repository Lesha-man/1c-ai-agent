from __future__ import annotations

import sys
from pathlib import Path
from typing import cast

import pytest

from agent._planner_types import Plan
from agent.retry import has_unresolved_unknown_mutation
from agent.state import (
    AttemptStatus,
    Blocker,
    BlockerKind,
    EvidenceKind,
    EvidenceRef,
    MutationState,
    TaskState,
    TaskStatus,
    ToolOutcome,
    ToolOutcomeStatus,
)
from integrations import local_runtime
from integrations.disposable_onec import DisposableOneCEnvironment
from integrations.effective_source import EffectiveSourceTools
from integrations.local_runtime import _EnvironmentBindings, _LocalRecovery
from integrations.local_runtime_config import LocalRuntimeConfig, LocalTaskPaths
from integrations.onec_cli import OneCCliAdapter
from integrations.runtime_tools import ProductOneCTools
from tests.executor_test_support import NOW, ORIGINAL, PATH, UPDATED, FakeWorkspace, _state_and_plan
from tools.onec import CapabilityName, FailureKind, Retryability
from tools.workspace import Workspace, WorkspacePath

RECOVERED = "2026-08-14T04:01:00Z"


class _FakeMcp:
    def __init__(self) -> None:
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


class _FakeCli:
    pass


class _FakeEnvironment:
    def __init__(self) -> None:
        self.recreate_calls = 0

    async def recreate(self, _controls: object) -> None:
        self.recreate_calls += 1


class _FakeProductTools:
    def __init__(self) -> None:
        self.replacements: list[tuple[object, object]] = []

    def replace_test_environment(self, *, mcp: object, cli: object) -> None:
        self.replacements.append((mcp, cli))


def _config(tmp_path: Path) -> LocalRuntimeConfig:
    return LocalRuntimeConfig(
        workspace_root=tmp_path / "source",
        task_root=tmp_path / "tasks",
        mcp_root=tmp_path / "mcp",
        skills_root=tmp_path / "skills",
        python_executable=Path(sys.executable),
        onec_executable=None,
        provider="openai",
        model="gpt-test",
        api_key_env="OPENAI_API_KEY",
        reasoning_effort="medium",
        source_origin="test",
        source_revision="revision",
    )


def _unknown_state(status: TaskStatus) -> tuple[TaskState, Plan]:
    state, plan = _state_and_plan()
    attempt_id = "unknown-attempt"
    operation_id = "unknown-load"
    evidence = EvidenceRef(
        evidence_id="unknown-load-evidence",
        kind=EvidenceKind.IMPLEMENTATION,
        source="runtime.test",
        recorded_at=NOW,
        summary="load result was lost",
        attempt_id=attempt_id,
        operation_id=operation_id,
    )
    state = state.add_evidence(evidence, updated_at=NOW)
    state = state.start_attempt(
        attempt_id=attempt_id,
        plan_revision=plan.revision,
        started_at=NOW,
        intended_scope=(PATH.value,),
    )
    outcome = ToolOutcome(
        operation_id=operation_id,
        capability=CapabilityName.LOAD_CHANGES,
        status=ToolOutcomeStatus.UNKNOWN,
        mutation_state=MutationState.UNKNOWN,
        recorded_at=NOW,
        evidence_ids=(evidence.evidence_id,),
        failure_kind=FailureKind.UNKNOWN_STATE,
        retryability=Retryability.AFTER_RECONCILIATION,
        diagnostic="load state is unknown",
    )
    state = state.finish_attempt(
        attempt_id=attempt_id,
        finished_at=NOW,
        status=AttemptStatus.UNKNOWN,
        changed_resources=(PATH.value,),
        tool_outcomes=(outcome,),
        failure_diagnosis="load state is unknown",
    )
    if status is TaskStatus.BLOCKED:
        state = state.transition(
            TaskStatus.BLOCKED,
            updated_at=NOW,
            blocker=Blocker(BlockerKind.SAFETY_BOUNDARY, "unknown load requires reconciliation"),
        )
    else:
        state = state.transition(TaskStatus.VERIFYING, updated_at=NOW)
    return state, plan


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected_status", "expect_rollback"),
    [
        (TaskStatus.BLOCKED, TaskStatus.PLANNING, True),
        (TaskStatus.VERIFYING, TaskStatus.VERIFYING, False),
    ],
)
async def test_local_reconciler_recreates_test_and_records_unknown_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: TaskStatus,
    expected_status: TaskStatus,
    expect_rollback: bool,
) -> None:
    workspace = FakeWorkspace()
    workspace.create_task_baseline()
    workspace.write_bytes(WorkspacePath(PATH.value), UPDATED.encode("utf-8"))
    state, plan = _unknown_state(status)
    environment = _FakeEnvironment()
    tools = _FakeProductTools()
    old_mcp = _FakeMcp()
    new_mcp = _FakeMcp()
    new_cli = _FakeCli()
    invalidations: list[str] = []
    replacement = _EnvironmentBindings(
        cast(EffectiveSourceTools, new_mcp),
        cast(OneCCliAdapter, new_cli),
        lambda: invalidations.append("new"),
    )
    monkeypatch.setattr(local_runtime, "_build_onec_bindings", lambda *_args: replacement)
    recovery = _LocalRecovery(
        cast(DisposableOneCEnvironment, environment),
        cast(ProductOneCTools, tools),
        _config(tmp_path),
        LocalTaskPaths(
            tmp_path / "task",
            tmp_path / "workspace-state",
            tmp_path / "onec-run",
            tmp_path / "evidence",
        ),
        cast(Workspace, workspace),
        _EnvironmentBindings(
            cast(EffectiveSourceTools, old_mcp),
            cast(OneCCliAdapter, _FakeCli()),
            lambda: invalidations.append("old"),
        ),
    )

    reconciled = await recovery.reconcile(state, plan, now=RECOVERED)
    recovery.invalidate_source_search()

    assert old_mcp.close_calls == 1
    assert environment.recreate_calls == 1
    assert tools.replacements == [(new_mcp, new_cli)]
    assert cast(object, recovery.mcp) is new_mcp
    assert invalidations == ["new"]
    assert reconciled.status is expected_status
    assert reconciled.blocker is None
    assert not has_unresolved_unknown_mutation(reconciled)
    assert len(reconciled.mutation_resolutions) == 1
    resolution = reconciled.mutation_resolutions[0]
    assert resolution.resolved_state is MutationState.KNOWN_FAILED
    assert resolution.evidence_ids
    reconciliation_evidence = next(
        item for item in reconciled.evidence if item.evidence_id == resolution.evidence_ids[0]
    )
    assert reconciliation_evidence.source == "integrations.local_runtime.reconcile"
    if expect_rollback:
        assert workspace.read_bytes(WorkspacePath(PATH.value)) == ORIGINAL
    else:
        assert workspace.read_bytes(WorkspacePath(PATH.value)) == UPDATED.encode("utf-8")
