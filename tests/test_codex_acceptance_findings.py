from __future__ import annotations

import hashlib
from copy import deepcopy
from dataclasses import replace
from typing import cast

import pytest

from agent._planner_state import apply_plan
from agent.executor import CodeExecutor
from agent.planned_acceptance import PlannedEnterpriseVerification
from agent.planner import Planner
from agent.state import TaskState, TaskStatus
from agent.verifier import AcceptanceVerifier, VerificationOutcome
from integrations.llm import ScriptedModel, ScriptedStep
from tests.executor_test_support import NOW, FakeWorkspace, _edit, _success_check
from tests.test_acceptance_retry import _enterprise_state_and_plan
from tests.test_planner import FakeTools, _bundle, _plan, _response, _state, _tools
from tests.test_structured_acceptance_retry import (
    SequencedStructuredAcceptanceTools,
    _scenario,
)
from tools.model import ModelFinishReason, RawModelResponse, RawToolCall
from tools.onec import (
    CapabilityName,
    FailureKind,
    OneCTools,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceKind,
    ResourceRef,
    Retryability,
    SourcePath,
    TestObservation,
    TestStepObservation,
    TextSnapshot,
)
from tools.workspace import Workspace


class SpecificationTools(FakeTools):
    def __init__(self, content: str) -> None:
        super().__init__()
        self._content = content

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls,
    ) -> OperationResult[TextSnapshot]:
        del controls
        content = self._content
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=TextSnapshot(
                path,
                content,
                hashlib.sha256(content.encode()).hexdigest(),
            ),
        )


@pytest.mark.asyncio
async def test_model_plan_requires_one_consolidated_enterprise_scenario() -> None:
    state = _state()
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    verifications = cast(list[dict[str, object]], raw_plan["verification_steps"])
    second = deepcopy(verifications[0])
    second["verification_id"] = "accept-2"
    second["criterion_ids"] = ["criterion-2"]
    verifications.append(second)
    criteria = cast(list[dict[str, object]], raw_plan["acceptance_criteria"])
    criteria.append(
        {
            "criterion_id": "criterion-2",
            "requirement": "The second observable Enterprise outcome is satisfied.",
            "verification_kind": "enterprise",
        }
    )
    tools, raw = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, _bundle(state), now=NOW)

    assert result.state.status is TaskStatus.BLOCKED
    assert result.plan is None
    assert "consolidate all Enterprise criteria" in result.reason
    assert raw.mutations == []


@pytest.mark.asyncio
async def test_empty_expected_value_is_grounded_by_explicit_blank_goal() -> None:
    state = _state("The field Итог must be blank.")
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    acceptance = cast(dict[str, object], verification["acceptance"])
    steps = cast(list[dict[str, object]], acceptance["steps"])
    steps[-1]["expected"] = ""
    tools, _ = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, _bundle(state), now=NOW)

    assert result.state.status is TaskStatus.EXECUTING
    assert result.plan is not None


@pytest.mark.asyncio
async def test_follow_up_content_can_ground_independent_expected_value() -> None:
    state = _state("The field Итог must equal the value in the independent specification.")
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    raw_plan["provenance_ids"] = ["evidence-1", "followup-spec"]
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    acceptance = cast(dict[str, object], verification["acceptance"])
    steps = cast(list[dict[str, object]], acceptance["steps"])
    steps[-1]["expected"] = "314"
    raw_tools = SpecificationTools('{"expected":"314"}')
    model = ScriptedModel(
        (
            ScriptedStep(
                response=RawModelResponse(
                    ModelFinishReason.TOOL_CALLS,
                    tool_calls=(RawToolCall("spec", "read_text", '{"path":"docs/spec.txt"}'),),
                )
            ),
            ScriptedStep(response=_response(payload)),
        )
    )

    result = await Planner(model, cast(OneCTools, raw_tools)).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.state.status is TaskStatus.EXECUTING
    assert result.plan is not None
    assert raw_tools.mutations == []


@pytest.mark.asyncio
async def test_follow_up_content_from_mutating_source_cannot_be_expected_oracle() -> None:
    state = _state("The field Итог must match an independently established specification value.")
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    raw_plan["provenance_ids"] = ["evidence-1", "followup-spec"]
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    acceptance = cast(dict[str, object], verification["acceptance"])
    steps = cast(list[dict[str, object]], acceptance["steps"])
    steps[-1]["expected"] = "314"
    raw_tools = SpecificationTools('{"expected":"314"}')
    model = ScriptedModel(
        (
            ScriptedStep(
                response=RawModelResponse(
                    ModelFinishReason.TOOL_CALLS,
                    tool_calls=(
                        RawToolCall(
                            "spec",
                            "read_text",
                            '{"path":"CommonModules/Calculation/Ext/Module.bsl"}',
                        ),
                    ),
                )
            ),
            ScriptedStep(response=_response(payload)),
            ScriptedStep(response=_response(payload)),
        )
    )
    discovery = replace(
        _bundle(state),
        unresolved_questions=("Independent specification lookup is required.",),
    )

    result = await Planner(model, cast(OneCTools, raw_tools)).plan(
        state,
        discovery,
        now=NOW,
    )

    assert result.state.status is TaskStatus.BLOCKED
    assert result.plan is None
    assert "independent cited visible evidence" in result.reason
    assert len(model.received_requests) == 3
    assert raw_tools.mutations == []


def _reordered_partial_failure() -> OperationResult[TestObservation]:
    scenario = _scenario()
    scope = OperationScope.partial(
        (ResourceRef(ResourceKind.TEST_SCENARIO, scenario.scenario_id.value),)
    )
    return OperationResult(
        CapabilityName.RUN_TEST,
        OperationStatus.FAILED,
        0.01,
        scope,
        value=TestObservation(
            scenario.scenario_id,
            False,
            "malformed partial observation order",
            steps=(
                TestStepObservation(
                    "value",
                    False,
                    "field value differs from expected",
                    observed_value="2",
                ),
            ),
        ),
        failure=OperationFailure(
            FailureKind.ACCEPTANCE_TEST,
            "field value differs from expected",
            Retryability.NEVER,
        ),
    )


@pytest.mark.asyncio
async def test_failed_partial_observation_must_match_planned_order_before_publication() -> None:
    workspace = FakeWorkspace()
    tools = SequencedStructuredAcceptanceTools(
        workspace,
        [_success_check(), _success_check()],
        [_reordered_partial_failure()],
    )
    _, legacy_plan = _enterprise_state_and_plan()
    scenario = _scenario()
    structured = PlannedEnterpriseVerification(
        "enterprise-check",
        legacy_plan.verification_steps[-1].kind,
        "Run task-derived structured Enterprise acceptance.",
        ("source",),
        ("criterion-enterprise",),
        CapabilityName.RUN_TEST,
        scenario,
    )
    plan = replace(
        legacy_plan,
        verification_steps=(*legacy_plan.verification_steps[:-1], structured),
    )
    state = TaskState.create(
        task_id=plan.task_id,
        goal=plan.task_goal,
        created_at=NOW,
    )
    state = state.transition(TaskStatus.PLANNING, updated_at=NOW)
    state = apply_plan(state, plan, now=NOW)
    execution = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        (_edit(),),
        attempt_id="attempt-1",
        now=NOW,
    )

    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
        execution.state,
        plan,
        now=NOW,
    )

    enterprise = next(
        item for item in report.results if item.criterion_id == "criterion-enterprise"
    )
    assert enterprise.outcome is VerificationOutcome.BLOCKED
    assert "ordered prefix" in enterprise.diagnostic
    evidence = [
        item for item in report.state.evidence if item.criterion_id == "criterion-enterprise"
    ]
    assert evidence
    assert all(item.observation_summary is None for item in evidence)
