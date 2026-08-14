from __future__ import annotations

import hashlib
from typing import cast

import pytest

from agent.executor import CodeExecutor, ExecutionDecision, SourceEdit
from agent.state import (
    AttemptStatus,
    BlockerKind,
    TaskState,
    TaskStatus,
    ToolOutcome,
    ToolOutcomeStatus,
)
from agent.state import (
    MutationState as StateMutationState,
)
from tests.executor_test_support import (
    NOW,
    ORIGINAL,
    OTHER,
    PATH,
    UPDATED,
    FakeTools,
    FakeWorkspace,
    _execute,
    _failure,
    _state_and_plan,
)
from tools.onec import (
    CapabilityName,
    FailureKind,
    OneCTools,
    OperationResult,
    OperationScope,
    OperationStatus,
    Retryability,
)
from tools.onec import (
    EvidenceKind as ToolEvidenceKind,
)
from tools.onec import (
    EvidenceRef as ToolEvidenceRef,
)
from tools.onec import (
    MutationState as ToolMutationState,
)
from tools.workspace import Workspace, WorkspacePath


def test_in_progress_mutating_outcome_is_serializable_before_next_step() -> None:
    state, plan = _state_and_plan()
    state = state.start_attempt(
        attempt_id="attempt-progress",
        plan_revision=plan.revision,
        started_at=NOW,
        intended_scope=(PATH.value,),
    )
    outcome = ToolOutcome(
        "write-1",
        CapabilityName.WRITE_TEXT,
        ToolOutcomeStatus.SUCCEEDED,
        StateMutationState.KNOWN_SUCCEEDED,
        NOW,
    )
    state = state.record_attempt_progress(
        attempt_id="attempt-progress",
        updated_at=NOW,
        tool_outcome=outcome,
        changed_resources=(PATH.value,),
    )
    restored = TaskState.from_json(state.to_json())
    assert restored.current_attempt is not None
    assert restored.current_attempt.tool_outcomes == (outcome,)
    assert restored.current_attempt.changed_resources == (PATH.value,)


@pytest.mark.asyncio
async def test_success_runs_write_partial_load_and_single_designer_check() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    result = await _execute(tools, workspace)
    assert result.decision is ExecutionDecision.SUCCEEDED
    assert tools.calls == ["write_text", "load_changes", "check_configuration"]
    assert result.state.status is TaskStatus.VERIFYING
    attempt = result.state.attempts[-1]
    assert attempt.status is AttemptStatus.SUCCEEDED
    assert [item.capability for item in attempt.tool_outcomes] == [
        CapabilityName.WRITE_TEXT,
        CapabilityName.LOAD_CHANGES,
        CapabilityName.CHECK_CONFIGURATION,
    ]
    assert result.diff is not None
    assert [item.path.value for item in result.diff.stats] == [PATH.value]
    assert result.source_mutations[0].before_sha256 == hashlib.sha256(ORIGINAL).hexdigest()
    assert result.source_mutations[0].after_sha256 == hashlib.sha256(UPDATED.encode()).hexdigest()
    assert result.state.current_attempt is None
    TaskState.from_json(result.state.to_json())


@pytest.mark.asyncio
async def test_source_validation_failure_rolls_back_and_stops() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    tools.write_result = _failure(
        CapabilityName.WRITE_TEXT,
        FailureKind.SOURCE_VALIDATION,
        retryability=Retryability.NEVER,
    )
    result = await _execute(tools, workspace)
    assert result.decision is ExecutionDecision.FAILED
    assert result.rolled_back
    assert tools.calls == ["write_text"]
    assert workspace.read_bytes(WorkspacePath(PATH.value)) == ORIGINAL


@pytest.mark.asyncio
async def test_generic_write_failure_rolls_back_and_stops() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    tools.write_result = _failure(CapabilityName.WRITE_TEXT, FailureKind.INTERNAL)
    result = await _execute(tools, workspace)
    assert result.decision is ExecutionDecision.FAILED
    assert result.rolled_back
    assert tools.calls == ["write_text"]


@pytest.mark.asyncio
async def test_known_not_mutated_load_failure_restores_source_and_skips_check() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    tools.load_result = _failure(CapabilityName.LOAD_CHANGES, FailureKind.LOAD)
    result = await _execute(tools, workspace)
    assert result.decision is ExecutionDecision.FAILED
    assert result.rolled_back
    assert tools.calls == ["write_text", "load_changes"]
    assert workspace.read_bytes(WorkspacePath(PATH.value)) == ORIGINAL


@pytest.mark.asyncio
async def test_successful_load_with_broader_reported_scope_blocks_before_check() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    tools.load_result = OperationResult(
        CapabilityName.LOAD_CHANGES,
        OperationStatus.SUCCEEDED,
        0.02,
        OperationScope.full(),
        evidence=(
            ToolEvidenceRef(
                "load-native-full",
                ToolEvidenceKind.NATIVE_RESULT,
                "memory://load-result-full",
            ),
        ),
    )
    result = await _execute(tools, workspace)
    assert result.decision is ExecutionDecision.BLOCKED
    assert not result.rolled_back
    assert tools.calls == ["write_text", "load_changes"]
    assert result.state.blocker is not None
    assert result.state.blocker.kind is BlockerKind.SAFETY_BOUNDARY


@pytest.mark.asyncio
async def test_designer_failure_preserves_loaded_diff_for_later_verifier() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    tools.check_result = _failure(
        CapabilityName.CHECK_CONFIGURATION,
        FailureKind.CONFIGURATION_CHECK,
        retryability=Retryability.NEVER,
    )
    result = await _execute(tools, workspace)
    assert result.decision is ExecutionDecision.FAILED
    assert not result.rolled_back
    assert tools.calls == ["write_text", "load_changes", "check_configuration"]
    assert workspace.read_bytes(WorkspacePath(PATH.value)) == UPDATED.encode()
    assert result.state.status is TaskStatus.VERIFYING


@pytest.mark.asyncio
async def test_unauthorized_extra_workspace_mutation_blocks_before_load_and_rolls_back() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    tools.unauthorized_write = True
    result = await _execute(tools, workspace)
    assert result.decision is ExecutionDecision.BLOCKED
    assert result.rolled_back
    assert tools.calls == ["write_text"]
    assert result.state.status is TaskStatus.BLOCKED
    assert result.state.blocker is not None
    assert result.state.blocker.kind is BlockerKind.SAFETY_BOUNDARY
    assert workspace.read_bytes(OTHER).startswith(b"Procedure Other")


@pytest.mark.asyncio
async def test_write_success_with_wrong_published_bytes_blocks_before_load() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    tools.written_override = b"Procedure Calculation()\n    Result = 999;\nEndProcedure\n"
    result = await _execute(tools, workspace)
    assert result.decision is ExecutionDecision.BLOCKED
    assert result.rolled_back
    assert tools.calls == ["write_text"]
    assert workspace.read_bytes(WorkspacePath(PATH.value)) == ORIGINAL


@pytest.mark.asyncio
async def test_unknown_load_mutation_blocks_without_rollback_or_blind_check() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    tools.load_result = _failure(
        CapabilityName.LOAD_CHANGES,
        FailureKind.UNKNOWN_STATE,
        mutation=ToolMutationState.UNKNOWN,
        status=OperationStatus.UNKNOWN,
        retryability=Retryability.AFTER_RECONCILIATION,
    )
    result = await _execute(tools, workspace)
    assert result.decision is ExecutionDecision.UNKNOWN
    assert not result.rolled_back
    assert tools.calls == ["write_text", "load_changes"]
    assert workspace.read_bytes(WorkspacePath(PATH.value)) == UPDATED.encode()
    assert result.state.status is TaskStatus.BLOCKED
    assert result.state.attempts[-1].status is AttemptStatus.UNKNOWN
    assert result.state.blocker is not None
    assert result.state.blocker.kind is BlockerKind.SAFETY_BOUNDARY


@pytest.mark.asyncio
async def test_stale_expected_source_sha_blocks_before_any_mutation() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    stale = SourceEdit(PATH, "0" * 64, UPDATED)
    result = await CodeExecutor(cast(OneCTools, tools), cast(Workspace, workspace)).execute(
        state,
        plan,
        (stale,),
        attempt_id="attempt-1",
        now=NOW,
    )
    assert result.decision is ExecutionDecision.FAILED
    assert tools.calls == []
    assert result.rolled_back
    assert workspace.read_bytes(WorkspacePath(PATH.value)) == ORIGINAL
