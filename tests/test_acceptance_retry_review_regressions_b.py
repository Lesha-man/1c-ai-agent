from __future__ import annotations

import hashlib
import json
import math
from dataclasses import replace
from typing import cast

import pytest

from agent._executor_validate import validate_preflight
from agent._planner_state import apply_plan
from agent.executor import CodeExecutor, SourceEdit
from agent.orchestrator import RepairOrchestrator, _ensure_repair_budget
from agent.planner import Plan
from agent.retry import CorrectiveDecision, RetryController
from agent.state import (
    AttemptRecord,
    AttemptStatus,
    EvidenceKind,
    EvidenceRef,
    TaskState,
    TaskStateError,
    TaskStatus,
)
from agent.verifier import (
    AcceptanceVerifier,
    CriterionVerificationResult,
    VerificationOutcome,
    failure_signature,
)
from tests.executor_test_support import (
    NOW,
    PATH,
    UPDATED,
    FakeTools,
    FakeWorkspace,
    _edit,
    _state_and_plan,
    _success_check,
)
from tests.test_acceptance_retry import (
    REPAIRED,
    ScriptedRepairModel,
    SequencedCheckTools,
    _failed_check,
)
from tools.onec import (
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    SourcePath,
)
from tools.workspace import Workspace, WorkspacePath


def _state_for_plan(plan: Plan) -> TaskState:
    state = TaskState.create(task_id=plan.task_id, goal=plan.task_goal, created_at=NOW)
    state = state.transition(TaskStatus.PLANNING, updated_at=NOW)
    return apply_plan(state, plan, now=NOW)


def test_failure_signature_normalizes_run_root_but_preserves_source_location() -> None:
    same_location_a = CriterionVerificationResult(
        "criterion",
        1,
        VerificationOutcome.FAILED,
        (),
        "Compile error /tmp/run-a/CommonModules/M/Ext/Module.bsl:17:3 undefined symbol 42",
    )
    same_location_b = CriterionVerificationResult(
        "criterion",
        1,
        VerificationOutcome.FAILED,
        (),
        "Compile error /tmp/run-b/CommonModules/M/Ext/Module.bsl:17:3 undefined symbol 42",
    )
    different_location = CriterionVerificationResult(
        "criterion",
        1,
        VerificationOutcome.FAILED,
        (),
        "Compile error /tmp/run-c/CommonModules/M/Ext/Module.bsl:40:3 undefined symbol 42",
    )

    assert failure_signature((same_location_a,)) == failure_signature((same_location_b,))
    assert failure_signature((same_location_a,)) != failure_signature((different_location,))


def test_code_only_preflight_supports_targeted_retry_scope_across_metadata_objects() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    _, base = _state_and_plan()
    primary = next(item for item in base.resources if item.mutating)
    secondary_path = SourcePath("CommonModules/Второй/Ext/Module.bsl")
    secondary = replace(
        primary,
        resource_id="source-secondary",
        reference=secondary_path.value,
        purpose="second authorized source",
    )
    steps = tuple(
        replace(step, resource_ids=(*step.resource_ids, secondary.resource_id))
        if primary.resource_id in step.resource_ids
        else step
        for step in base.implementation_steps
    )
    plan = replace(
        base,
        plan_id="plan-multi-object-partial-load",
        resources=(*base.resources, secondary),
        implementation_steps=steps,
    )
    state = _state_for_plan(plan)
    all_edits = (
        _edit(),
        SourceEdit(secondary_path, "0" * 64, "Procedure Secondary()\nEndProcedure\n"),
    )

    first_paths, first_scope = validate_preflight(
        state, plan, all_edits, tools.capabilities()
    )
    assert set(first_paths) == {PATH, secondary_path}
    assert len(first_scope.resources) == 2

    prior = AttemptRecord(
        1,
        "prior-attempt",
        plan.revision,
        NOW,
        NOW,
        AttemptStatus.FAILED,
        failure_diagnosis="prior deterministic failure",
    )
    retry_state = replace(state, attempts=(prior,))
    retry_paths, retry_scope = validate_preflight(
        retry_state, plan, (_edit(),), tools.capabilities()
    )

    assert retry_paths == (PATH,)
    assert len(retry_scope.resources) == 1
    assert retry_scope.resources[0] in first_scope.resources


def test_nonfinite_repair_budgets_are_rejected() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    model = ScriptedRepairModel([])
    for invalid in (math.inf, -math.inf, math.nan):
        with pytest.raises(ValueError, match="finite and positive"):
            RepairOrchestrator(
                cast(OneCTools, tools),
                cast(Workspace, workspace),
                RetryController(model),
                max_loop_seconds=invalid,
            )


def test_nonfinite_persisted_repair_budget_is_rejected() -> None:
    state, _ = _state_and_plan()
    payload = json.dumps(
        {
            "max_attempts": state.max_attempts,
            "max_loop_seconds": math.inf,
            "max_model_turns": 3,
            "started_epoch_seconds": 1.0,
        }
    )
    state = state.add_evidence(
        EvidenceRef(
            "bad-budget",
            EvidenceKind.IMPLEMENTATION,
            "agent.orchestrator.repair-budget",
            NOW,
            payload,
        ),
        updated_at=NOW,
    )

    with pytest.raises(TaskStateError, match="invalid limits"):
        _ensure_repair_budget(state, max_model_turns=3, max_loop_seconds=600.0, now=NOW)


@pytest.mark.asyncio
async def test_retry_blocks_when_complete_source_cannot_fit_context() -> None:
    workspace = FakeWorkspace()
    tools = SequencedCheckTools(workspace, [_success_check(), _failed_check()])
    state, plan = _state_and_plan()
    execution = await CodeExecutor(
        cast(OneCTools, tools), cast(Workspace, workspace)
    ).execute(state, plan, (_edit(),), attempt_id="attempt-large-source", now=NOW)
    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
        execution.state, plan, now=NOW
    )
    workspace.write_bytes(WorkspacePath(PATH.value), ("x" * 8_001).encode("utf-8"))
    model = ScriptedRepairModel([])

    action = await RetryController(model).propose(
        report.state,
        plan,
        report,
        workspace=cast(Workspace, workspace),
    )

    assert action.decision is CorrectiveDecision.BLOCKED
    assert "whole-file corrective context limit" in action.justification
    assert model.calls == 0


class _RecordingLoadTools(FakeTools):
    def __init__(self, workspace: FakeWorkspace) -> None:
        super().__init__(workspace)
        self.loaded_paths: list[tuple[SourcePath, ...]] = []

    async def load_changes(
        self,
        paths: tuple[SourcePath, ...],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[None]:
        self.loaded_paths.append(tuple(paths))
        return await super().load_changes(paths, scope, controls)


@pytest.mark.asyncio
async def test_executor_applies_only_targeted_paths_on_multi_file_retry() -> None:
    workspace = FakeWorkspace()
    tools = _RecordingLoadTools(workspace)
    _, base = _state_and_plan()
    primary = next(item for item in base.resources if item.mutating)
    secondary_path = SourcePath("CommonModules/Второй/Ext/Module.bsl")
    secondary = replace(
        primary,
        resource_id="source-secondary-runtime",
        reference=secondary_path.value,
        purpose="second authorized source",
    )
    steps = tuple(
        replace(step, resource_ids=(*step.resource_ids, secondary.resource_id))
        if primary.resource_id in step.resource_ids
        else step
        for step in base.implementation_steps
    )
    plan = replace(
        base,
        plan_id="plan-multi-object-runtime-retry",
        resources=(*base.resources, secondary),
        implementation_steps=steps,
    )
    state = _state_for_plan(plan)
    secondary_before = b"Procedure Secondary()\nEndProcedure\n"
    secondary_after = "Procedure Secondary()\n    Value = 1;\nEndProcedure\n"
    workspace.write_bytes(WorkspacePath(secondary_path.value), secondary_before)
    first = await CodeExecutor(
        cast(OneCTools, tools), cast(Workspace, workspace)
    ).execute(
        state,
        plan,
        (
            _edit(),
            SourceEdit(
                secondary_path,
                hashlib.sha256(secondary_before).hexdigest(),
                secondary_after,
            ),
        ),
        attempt_id="multi-first",
        now=NOW,
    )
    assert first.decision.value == "succeeded"
    retry_state = first.state.transition(TaskStatus.RETRYING, updated_at=NOW).transition(
        TaskStatus.EXECUTING, updated_at=NOW
    )

    second = await CodeExecutor(
        cast(OneCTools, tools), cast(Workspace, workspace)
    ).execute(
        retry_state,
        plan,
        (
            SourceEdit(
                PATH,
                hashlib.sha256(UPDATED.encode("utf-8")).hexdigest(),
                REPAIRED,
            ),
        ),
        attempt_id="multi-retry",
        now=NOW,
    )

    assert second.decision.value == "succeeded"
    assert tools.loaded_paths[-1] == (PATH,)
    assert workspace.read_bytes(WorkspacePath(secondary_path.value)).decode() == secondary_after
