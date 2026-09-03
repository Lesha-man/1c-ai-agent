from __future__ import annotations

from dataclasses import replace
from typing import cast

import pytest

from agent._executor_types import ExecutionDecision
from agent._planner_state import apply_plan
from agent._planner_types import VerificationStep
from agent.executor import CodeExecutor
from agent.state import AcceptanceCriterion, TaskState, TaskStatus, VerificationKind
from tests.executor_test_support import (
    NOW,
    FakeTools,
    FakeWorkspace,
    _cap,
    _edit,
    _state_and_plan,
)
from tools.onec import CapabilityName, MutationEffect, OneCTools
from tools.workspace import Workspace


@pytest.mark.asyncio
async def test_code_executor_keeps_designer_check_for_enterprise_only_plan() -> None:
    _, base_plan = _state_and_plan()
    criterion = AcceptanceCriterion(
        "criterion-enterprise",
        1,
        "The changed module preserves the expected user-visible behavior.",
        VerificationKind.ENTERPRISE,
    )
    plan = replace(
        base_plan,
        task_goal=(
            "When the user runs the flow, the changed module preserves expected behavior"
        ),
        rationale=(
            "Apply the bounded source edit, load it, and verify the user-visible behavior."
        ),
        required_capabilities=(
            CapabilityName.WRITE_TEXT,
            CapabilityName.LOAD_CHANGES,
            CapabilityName.RUN_TEST,
        ),
        verification_steps=(
            VerificationStep(
                "enterprise-check",
                VerificationKind.ENTERPRISE,
                "Verify the user-visible behavior in the disposable TEST.",
                ("source",),
                (criterion.criterion_id,),
                CapabilityName.RUN_TEST,
            ),
        ),
        acceptance_criteria=(criterion,),
    )
    state = TaskState.create(
        task_id=plan.task_id,
        goal=plan.task_goal,
        created_at=NOW,
    ).transition(TaskStatus.PLANNING, updated_at=NOW)
    state = apply_plan(state, plan, now=NOW)

    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    tools.capability_overrides[CapabilityName.RUN_TEST] = _cap(
        CapabilityName.RUN_TEST,
        MutationEffect.INFOBASE,
    )

    result = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        (_edit(),),
        attempt_id="attempt-enterprise-only",
        now=NOW,
    )

    assert result.decision is ExecutionDecision.SUCCEEDED
    assert result.state.status is TaskStatus.VERIFYING
    assert tools.calls == ["write_text", "load_changes", "check_configuration"]
