from __future__ import annotations

from typing import cast

import pytest

from agent.planned_acceptance import PlannedEnterpriseVerification
from agent.planner import Planner
from agent.state import TaskStatus
from integrations.llm import ScriptedModel, ScriptedStep
from tests.test_planner import _bundle, _plan, _response, _state, _tools
from tools.acceptance import AcceptanceStepKind


@pytest.mark.asyncio
async def test_planner_accepts_state_only_field_assertion_without_ui_actions() -> None:
    state = _state("The field Итог must equal 42")
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    acceptance = cast(dict[str, object], verification["acceptance"])
    acceptance["preconditions"] = [
        "The fixture document is already open in disposable TEST."
    ]
    acceptance["steps"] = [
        {
            "step_id": "value",
            "kind": "assert-field-value-equals",
            "target": "Итог",
            "expected": "42",
        }
    ]
    tools, raw = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, _bundle(state), now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.EXECUTING
    assert result.plan is not None
    planned = result.plan.verification_steps[0]
    assert isinstance(planned, PlannedEnterpriseVerification)
    assert planned.acceptance is not None
    assert tuple(step.kind for step in planned.acceptance.steps) == (
        AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
    )
    assert raw.mutations == []
