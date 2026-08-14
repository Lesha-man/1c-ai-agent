from __future__ import annotations

import hashlib
import threading
from dataclasses import replace
from typing import cast

import pytest

from agent._executor_record import record_operation
from agent._planner_state import apply_plan
from agent.discovery import resolve_source_resource
from agent.executor import CodeExecutor, ExecutionDecision, ExecutionResult, SourceEdit
from agent.planner import Plan
from agent.state import AttemptStatus, BlockerKind, TaskState, TaskStatus
from tests.executor_test_support import (
    NOW,
    ORIGINAL,
    PATH,
    UPDATED,
    FakeTools,
    FakeWorkspace,
    _cap,
    _execute,
    _failure,
    _state_and_plan,
    _target,
)
from tools.onec import (
    CapabilityName,
    Diagnostic,
    FailureKind,
    MutationEffect,
    OneCTools,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
    SourcePath,
)
from tools.onec import MutationState as ToolMutationState
from tools.workspace import Workspace, WorkspaceDiff, WorkspacePath, WorkspaceSnapshot


async def _run(
    workspace: FakeWorkspace,
    tools: FakeTools,
    state: TaskState,
    plan: Plan,
    edits: tuple[SourceEdit, ...],
    *,
    attempt_id: str = "attempt-codex",
    now: str = NOW,
) -> ExecutionResult:
    return await CodeExecutor(cast(OneCTools, tools), cast(Workspace, workspace)).execute(
        state,
        plan,
        edits,
        attempt_id=attempt_id,
        now=now,
    )


def _state_for_plan(plan: Plan) -> TaskState:
    state = TaskState.create(
        task_id=plan.task_id,
        goal=plan.task_goal,
        created_at=NOW,
    )
    state = state.transition(TaskStatus.PLANNING, updated_at=NOW)
    return apply_plan(state, plan, now=NOW)


@pytest.mark.asyncio
async def test_extension_source_is_rejected_before_snapshot_or_mutation() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    _, base = _state_and_plan()
    extension_path = SourcePath("Extensions/Vendor/CommonModules/Calculation/Ext/Module.bsl")
    resource = replace(base.resources[0], reference=extension_path.value)
    plan = replace(base, resources=(resource,))
    state = _state_for_plan(plan)
    edit = SourceEdit(extension_path, hashlib.sha256(ORIGINAL).hexdigest(), UPDATED)

    result = await _run(workspace, tools, state, plan, (edit,))

    assert result.decision is ExecutionDecision.BLOCKED
    assert "extension source edits" in result.reason
    assert workspace.snapshot_count == 0
    assert tools.calls == []


@pytest.mark.asyncio
async def test_durable_plan_digest_rejects_same_identity_with_changed_plan_content() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    altered = replace(plan, rationale="Different executable plan content under the same ID.")

    result = await _run(
        workspace,
        tools,
        state,
        altered,
        (SourceEdit(PATH, hashlib.sha256(ORIGINAL).hexdigest(), UPDATED),),
    )

    assert result.decision is ExecutionDecision.BLOCKED
    assert "durable plan revision digest" in result.reason
    assert workspace.snapshot_count == 0
    assert tools.calls == []


@pytest.mark.asyncio
async def test_foreign_plan_is_rejected_before_unavailable_capability_blocker() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    tools.capability_overrides[CapabilityName.LOAD_CHANGES] = _cap(
        CapabilityName.LOAD_CHANGES,
        MutationEffect.INFOBASE,
        partial=True,
        available=False,
        unavailable_reason="provider intentionally unavailable",
    )
    state, plan = _state_and_plan()
    foreign = replace(plan, task_id="foreign-task")

    result = await _run(
        workspace,
        tools,
        state,
        foreign,
        (SourceEdit(PATH, hashlib.sha256(ORIGINAL).hexdigest(), UPDATED),),
    )

    assert result.decision is ExecutionDecision.BLOCKED
    assert "current TaskState plan" in result.reason
    assert "provider intentionally unavailable" not in result.reason
    assert tools.calls == []


@pytest.mark.asyncio
async def test_unavailable_capability_reason_is_preserved_for_valid_plan() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    tools.capability_overrides[CapabilityName.LOAD_CHANGES] = _cap(
        CapabilityName.LOAD_CHANGES,
        MutationEffect.INFOBASE,
        partial=True,
        available=False,
        unavailable_reason="native MCP load provider is not configured",
    )

    result = await _execute(tools, workspace)

    assert result.decision is ExecutionDecision.BLOCKED
    assert "native MCP load provider is not configured" in result.reason
    assert tools.calls == []


@pytest.mark.asyncio
async def test_wrong_operation_tag_on_load_blocks_before_designer_check() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    scope = OperationScope.partial((ResourceRef.from_target(_target()),))
    tools.load_result = OperationResult(
        CapabilityName.WRITE_TEXT,
        OperationStatus.SUCCEEDED,
        0.01,
        scope,
        affected_resources=scope.resources,
    )

    result = await _execute(tools, workspace)

    assert result.decision is ExecutionDecision.BLOCKED
    assert "operation 'write_text'" in result.reason
    assert tools.calls == ["write_text", "load_changes"]


@pytest.mark.asyncio
async def test_known_mutated_load_requires_exact_affected_resources() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    scope = OperationScope.partial((ResourceRef.from_target(_target()),))
    tools.load_result = OperationResult(
        CapabilityName.LOAD_CHANGES,
        OperationStatus.FAILED,
        0.01,
        scope,
        failure=OperationFailure(
            FailureKind.LOAD,
            "load mutated the object before reporting failure",
            Retryability.AFTER_RECONCILIATION,
            ToolMutationState.MUTATED,
        ),
    )

    result = await _execute(tools, workspace)

    assert result.decision is ExecutionDecision.BLOCKED
    assert "exact authorized affected resources" in result.reason
    assert not result.rolled_back
    assert tools.calls == ["write_text", "load_changes"]


@pytest.mark.asyncio
async def test_failure_diff_is_captured_before_source_rollback() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    tools.unauthorized_write = True

    result = await _execute(tools, workspace)

    assert result.decision is ExecutionDecision.BLOCKED
    assert result.rolled_back
    assert result.diff is not None
    changed = {item.path.value for item in result.diff.stats}
    assert PATH.value in changed
    assert "CommonModules/Other/Ext/Module.bsl" in changed
    assert workspace.read_bytes(WorkspacePath(PATH.value)) == ORIGINAL


@pytest.mark.asyncio
async def test_failed_state_diff_error_becomes_unknown_safety_blocker() -> None:
    workspace = FakeWorkspace()
    workspace.fail_diff = True
    tools = FakeTools(workspace)
    tools.write_result = _failure(CapabilityName.WRITE_TEXT, FailureKind.INTERNAL)

    result = await _execute(tools, workspace)

    assert result.decision is ExecutionDecision.UNKNOWN
    assert result.state.status is TaskStatus.BLOCKED
    assert result.state.attempts[-1].status is AttemptStatus.UNKNOWN
    assert result.state.blocker is not None
    assert result.state.blocker.kind is BlockerKind.SAFETY_BOUNDARY
    assert "failed-state workspace diff unavailable" in result.reason


@pytest.mark.asyncio
async def test_final_source_attestation_rejects_authorized_path_drift_after_check() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    tools.check_written_override = b"Procedure Calculation()\n    Result = 999;\nEndProcedure\n"

    result = await _execute(tools, workspace)

    assert result.decision is ExecutionDecision.BLOCKED
    assert "final source bytes changed" in result.reason
    assert tools.calls == ["write_text", "load_changes", "check_configuration"]
    assert not result.rolled_back


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attempt_id", "now"),
    [("", NOW), ("attempt-invalid-time", "not-a-timestamp")],
)
async def test_invalid_attempt_metadata_returns_structured_block_without_snapshots(
    attempt_id: str,
    now: str,
) -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()

    result = await _run(
        workspace,
        tools,
        state,
        plan,
        (SourceEdit(PATH, hashlib.sha256(ORIGINAL).hexdigest(), UPDATED),),
        attempt_id=attempt_id,
        now=now,
    )

    assert result.decision is ExecutionDecision.BLOCKED
    assert workspace.snapshot_count == 0
    assert tools.calls == []


def test_long_provider_diagnostic_is_preserved_in_durable_chunks() -> None:
    state, plan = _state_and_plan()
    state = state.start_attempt(
        attempt_id="attempt-diagnostic",
        plan_revision=plan.revision,
        started_at=NOW,
        intended_scope=(PATH.value,),
    )
    message = "X" * 4096
    scope = OperationScope.partial((ResourceRef.from_source_path(PATH),))
    result: OperationResult[None] = OperationResult(
        CapabilityName.WRITE_TEXT,
        OperationStatus.FAILED,
        0.01,
        scope,
        failure=OperationFailure(
            FailureKind.INTERNAL,
            message,
            Retryability.SAFE,
            ToolMutationState.NOT_MUTATED,
        ),
    )

    recorded, _ = record_operation(
        state,
        attempt_id="attempt-diagnostic",
        operation_id="write-long-diagnostic",
        result=result,
        now=NOW,
    )

    attempt = recorded.current_attempt
    assert attempt is not None
    outcome = attempt.tool_outcomes[-1]
    assert outcome.diagnostic_truncated
    chunks = [
        item
        for evidence_id in outcome.evidence_ids
        for item in recorded.evidence
        if item.evidence_id == evidence_id and item.source.endswith(".diagnostic-chunk")
    ]
    assert len(chunks) >= 2
    restored = "".join(item.summary.split(": ", 1)[1] for item in chunks)
    assert restored == message


def test_provider_diagnostic_preserves_native_raw_excerpt() -> None:
    state, plan = _state_and_plan()
    state = state.start_attempt(
        attempt_id="attempt-raw-diagnostic",
        plan_revision=plan.revision,
        started_at=NOW,
        intended_scope=(PATH.value,),
    )
    raw = "1C /Out: syntax error at CommonModules/Calculation/Ext/Module.bsl:2"
    scope = OperationScope.partial((ResourceRef.from_source_path(PATH),))
    result: OperationResult[None] = OperationResult(
        CapabilityName.WRITE_TEXT,
        OperationStatus.FAILED,
        0.01,
        scope,
        diagnostics=(Diagnostic.bounded("E-NATIVE", "owned 1C stderr", raw),),
        failure=OperationFailure(
            FailureKind.INTERNAL,
            "write provider failed",
            Retryability.SAFE,
            ToolMutationState.NOT_MUTATED,
        ),
    )

    recorded, evidence_ids = record_operation(
        state,
        attempt_id="attempt-raw-diagnostic",
        operation_id="write-raw-diagnostic",
        result=result,
        now=NOW,
    )

    attempt = recorded.current_attempt
    assert attempt is not None
    outcome = attempt.tool_outcomes[-1]
    assert outcome.diagnostic is not None
    assert raw in outcome.diagnostic
    assert any(
        raw in item.summary for item in recorded.evidence if item.evidence_id in evidence_ids
    )


def test_accumulation_register_resolution_uses_canonical_loader_type() -> None:
    layer, target = resolve_source_resource(
        SourcePath("AccumulationRegisters/Sales/Ext/ManagerModule.bsl")
    )

    assert layer == "main"
    assert target is not None
    assert target.object_type == "AccumulationRegister"
    assert target.name == "Sales"


class ThreadRecordingWorkspace(FakeWorkspace):
    def __init__(self) -> None:
        super().__init__()
        self.thread_calls: list[tuple[str, int]] = []

    def _record_thread(self, operation: str) -> None:
        self.thread_calls.append((operation, threading.get_ident()))

    def create_task_baseline(self) -> WorkspaceSnapshot:
        self._record_thread("create_task_baseline")
        return super().create_task_baseline()

    def create_attempt_snapshot(self) -> WorkspaceSnapshot:
        self._record_thread("create_attempt_snapshot")
        return super().create_attempt_snapshot()

    def read_bytes(self, path: WorkspacePath) -> bytes:
        self._record_thread("read_bytes")
        return super().read_bytes(path)

    def diff(
        self,
        snapshot: WorkspaceSnapshot,
        *,
        context_lines: int = 3,
        max_patch_chars: int = 200_000,
    ) -> WorkspaceDiff:
        self._record_thread("diff")
        return super().diff(
            snapshot,
            context_lines=context_lines,
            max_patch_chars=max_patch_chars,
        )

    def rollback_attempt(self, snapshot: WorkspaceSnapshot) -> None:
        self._record_thread("rollback_attempt")
        super().rollback_attempt(snapshot)


@pytest.mark.asyncio
async def test_workspace_scans_reads_and_diffs_run_off_event_loop_thread() -> None:
    event_loop_thread = threading.get_ident()
    workspace = ThreadRecordingWorkspace()
    tools = FakeTools(workspace)

    result = await _execute(tools, workspace)

    assert result.decision is ExecutionDecision.SUCCEEDED
    required = {"create_task_baseline", "create_attempt_snapshot", "read_bytes", "diff"}
    assert required <= {name for name, _ in workspace.thread_calls}
    assert all(
        thread_id != event_loop_thread
        for name, thread_id in workspace.thread_calls
        if name in required
    )


@pytest.mark.asyncio
async def test_workspace_rollback_runs_off_event_loop_thread() -> None:
    event_loop_thread = threading.get_ident()
    workspace = ThreadRecordingWorkspace()
    tools = FakeTools(workspace)
    tools.unauthorized_write = True

    result = await _execute(tools, workspace)

    assert result.decision is ExecutionDecision.BLOCKED
    rollback_threads = [
        thread_id for name, thread_id in workspace.thread_calls if name == "rollback_attempt"
    ]
    assert rollback_threads
    assert all(thread_id != event_loop_thread for thread_id in rollback_threads)
