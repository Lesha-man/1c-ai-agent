from __future__ import annotations

from typing import cast

import pytest

from agent.orchestrator import OrchestrationDecision, RepairOrchestrator
from agent.retry import RetryController
from agent.state import AttemptStatus, TaskStatus
from integrations.llm.scripted import ScriptedModel
from tests.test_form_executor import (
    FakeFormTools,
    FakePlatformTools,
    FormWorkspace,
    _state_and_plan,
)
from tools.forms import AddBoundInputFieldRequest, FormEditResult, FormTools
from tools.onec import (
    CapabilityName,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceKind,
    ResourceRef,
    TestObservation,
    TestScenarioId,
)
from tools.workspace import Workspace


class FailOnceFormTools(FakeFormTools):
    def __init__(self, workspace: FormWorkspace) -> None:
        super().__init__(workspace)
        self._edit_attempts = 0

    async def add_bound_input_field(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls,
    ) -> FormEditResult:
        self._edit_attempts += 1
        self.mode = "validation-failure" if self._edit_attempts == 1 else "success"
        return await super().add_bound_input_field(request, controls)


class AcceptancePlatformTools(FakePlatformTools):
    async def run_test(
        self,
        scenario: TestScenarioId,
        controls: OperationControls,
    ) -> OperationResult[TestObservation]:
        del controls
        self.calls.append("run_test")
        scope = OperationScope.partial(
            (ResourceRef(ResourceKind.TEST_SCENARIO, scenario.value),)
        )
        return OperationResult(
            CapabilityName.RUN_TEST,
            OperationStatus.SUCCEEDED,
            0.01,
            scope,
            value=TestObservation(scenario, True, "managed form field is visible and usable"),
        )


@pytest.mark.asyncio
async def test_controlled_form_failure_retries_semantically_once_and_then_passes() -> None:
    workspace = FormWorkspace()
    platform = AcceptancePlatformTools(workspace)
    forms = FailOnceFormTools(workspace)
    state, plan = _state_and_plan()
    model = ScriptedModel(())
    orchestrator = RepairOrchestrator(
        cast(OneCTools, platform),
        cast(Workspace, workspace),
        RetryController(model),
        form_tools=cast(FormTools, forms),
    )

    result = await orchestrator.run(state, plan, (), now=lambda: state.updated_at)

    assert result.decision is OrchestrationDecision.COMPLETED
    assert result.state.status is TaskStatus.COMPLETED
    assert len(result.state.attempts) == 2
    assert result.state.attempts[0].status is AttemptStatus.FAILED
    assert result.state.attempts[1].status is AttemptStatus.SUCCEEDED
    assert workspace.rollback_count == 1
    assert forms.calls.count("add_bound_input_field") == 2
    assert platform.calls.count("load_changes") == 1
    assert platform.calls[-1] == "run_test"
    assert any(
        item.source == "agent.orchestrator.form-semantic-retry"
        for item in result.state.evidence
    )
    assert model.received_requests == []
