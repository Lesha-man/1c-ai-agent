from __future__ import annotations

from typing import cast

import pytest

from agent.final_review_runtime import final_review_report_payload
from agent.orchestrator import OrchestrationDecision, RepairOrchestrator
from agent.retry import RetryController
from agent.state import TaskStatus
from integrations.runtime_final_review import attach_runtime_final_review
from tests.executor_test_support import (
    NOW,
    PATH,
    FakeTools,
    FakeWorkspace,
    _edit,
    _failure,
    _state_and_plan,
)
from tests.test_final_review_lifecycle import REPAIRED, RepairModel, SequencedReviewModel
from tools.onec import (
    CapabilityName,
    FailureKind,
    OneCTools,
    OperationControls,
    OperationResult,
    Retryability,
)
from tools.workspace import Workspace, WorkspacePath


class VerificationFailsOnceTools(FakeTools):
    """Fail only the first authoritative Designer check, after executor pre-check PASS."""

    def __init__(self, workspace: FakeWorkspace) -> None:
        super().__init__(workspace)
        self._check_calls = 0

    async def check_configuration(
        self,
        controls: OperationControls,
    ) -> OperationResult[None]:
        self._check_calls += 1
        if self._check_calls == 2:
            del controls
            self.calls.append("check_configuration")
            return _failure(
                CapabilityName.CHECK_CONFIGURATION,
                FailureKind.CONFIGURATION_CHECK,
                retryability=Retryability.NEVER,
            )
        return await super().check_configuration(controls)


@pytest.mark.asyncio
async def test_authoritative_failure_repairs_then_requires_fresh_review_pass() -> None:
    workspace = FakeWorkspace()
    tools = VerificationFailsOnceTools(workspace)
    state, plan = _state_and_plan()
    repair_model = RepairModel()
    review_model = SequencedReviewModel(("pass", "pass"), call_log=tools.calls)
    orchestrator = RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(repair_model),
    )
    attach_runtime_final_review(
        orchestrator,
        cast(Workspace, workspace),
        review_model,
    )

    result = await orchestrator.run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.COMPLETED
    assert result.state.status is TaskStatus.COMPLETED
    assert len(result.state.attempts) == 2
    assert result.state.attempts[0].failure_diagnosis is not None
    assert repair_model.calls == 1
    assert review_model.calls == 2
    assert tools.calls.count("load_changes") == 2
    review_indices = [
        index for index, call in enumerate(tools.calls) if call == "adversarial_review"
    ]
    load_indices = [index for index, call in enumerate(tools.calls) if call == "load_changes"]
    assert review_indices[0] < load_indices[0]
    assert review_indices[1] < load_indices[1]
    assert workspace.read_bytes(WorkspacePath(PATH.value)).decode() == REPAIRED
    summary = final_review_report_payload(result.state)
    assert summary["verification_failures_requiring_repair"] == 1
