from __future__ import annotations

from dataclasses import replace
from typing import cast

import pytest

from agent.plan_codec import plan_from_dict, plan_to_dict
from agent.planned_acceptance import PlannedEnterpriseVerification
from agent.planner import Planner
from agent.state import TaskStatus
from integrations.llm import ScriptedModel, ScriptedStep
from tests.test_planner import _bundle, _plan, _response, _state, _tools
from tools.acceptance import AcceptanceStepKind
from tools.onec import SourcePath


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("assertion_kind", "target", "expected"),
    [
        ("assert-section-present", "Продажи", None),
        ("assert-command-present", "Создать", None),
        ("assert-field-value-equals", "Итог", "42"),
    ],
)
async def test_planner_accepts_materially_different_structured_acceptance_families(
    assertion_kind: str,
    target: str,
    expected: str | None,
) -> None:
    goal = (
        f"The task must expose {target}"
        if expected is None
        else f"The field {target} must equal {expected}"
    )
    state = _state(goal)
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    assertion: dict[str, object] = {
        "step_id": "assertion",
        "kind": assertion_kind,
        "target": target,
    }
    if expected is not None:
        assertion["expected"] = expected
    verification["acceptance"] = {
        "name": "Verify task-derived behavior",
        "preconditions": ["Disposable TEST contains the fixture."],
        "steps": [
            {"step_id": "ready", "kind": "web-client-ready"},
            assertion,
        ],
        "screenshot_on_failure": True,
    }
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
    assert planned.acceptance.steps[-1].kind is AcceptanceStepKind(assertion_kind)
    assert planned.acceptance.steps[-1].expected == expected
    assert raw.mutations == []
    assert plan_from_dict(plan_to_dict(result.plan)) == result.plan


@pytest.mark.asyncio
async def test_model_planned_acceptance_can_open_grounded_object_create_form_without_generic_click() -> (
    None
):
    state = _state(
        "Open the Catalog.GoldenItem create form and verify the Наименование field is usable."
    )
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    criteria = cast(list[dict[str, object]], raw_plan["acceptance_criteria"])
    criteria[0]["requirement"] = (
        "The Catalog.GoldenItem create form exposes a usable Наименование field."
    )
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    verification["acceptance"] = {
        "name": "Verify the object create form",
        "preconditions": ["Disposable TEST contains Catalog.GoldenItem."],
        "steps": [
            {"step_id": "ready", "kind": "web-client-ready"},
            {
                "step_id": "open",
                "kind": "open-object-create-form",
                "target": "Catalog.GoldenItem",
            },
            {
                "step_id": "field",
                "kind": "assert-field-usable",
                "target": "Наименование",
            },
        ],
        "screenshot_on_failure": True,
    }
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
    assert planned.acceptance.steps[1].kind is AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM
    assert planned.acceptance.steps[1].target == "Catalog.GoldenItem"
    assert raw.mutations == []


@pytest.mark.asyncio
async def test_model_planned_enterprise_acceptance_without_independent_assertion_fails_closed() -> (
    None
):
    state = _state()
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    verification["acceptance"] = {
        "name": "Transport-only probe",
        "preconditions": ["Disposable TEST is available."],
        "steps": [{"step_id": "ready", "kind": "web-client-ready"}],
        "screenshot_on_failure": False,
    }
    tools, _ = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, _bundle(state), now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.BLOCKED
    assert result.plan is None
    assert "independent semantic assertion" in result.reason


@pytest.mark.asyncio
async def test_model_planned_enterprise_acceptance_requires_explicit_preconditions() -> None:
    state = _state()
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    acceptance = cast(dict[str, object], verification["acceptance"])
    acceptance["preconditions"] = []
    tools, _ = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, _bundle(state), now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.BLOCKED
    assert result.plan is None
    assert "explicit disposable TEST preconditions" in result.reason


@pytest.mark.asyncio
async def test_model_planned_acceptance_rejects_unbounded_action_escape_hatch() -> None:
    state = _state()
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    verification["acceptance"] = {
        "name": "Unsafe generic click",
        "preconditions": ["Disposable TEST is available."],
        "steps": [
            {"step_id": "ready", "kind": "web-client-ready"},
            {"step_id": "unsafe", "kind": "click-element", "target": "arbitrary-selector"},
        ],
        "screenshot_on_failure": False,
    }
    tools, _ = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, _bundle(state), now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.BLOCKED
    assert result.plan is None


@pytest.mark.asyncio
async def test_expected_value_can_be_grounded_in_independent_cited_visible_evidence() -> None:
    state = _state("Use the documented fixture expectation.")
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    raw_plan["provenance_ids"] = ["evidence-1", "oracle-evidence"]
    bundle = _bundle(state)
    oracle_path = "docs/fixture-expectation.md"
    oracle = replace(
        bundle.snippets[0],
        snippet_id="oracle-evidence",
        text="The fixture field Итог must equal 42.",
        provenance=replace(bundle.snippets[0].provenance, path=oracle_path),
        source_path=SourcePath(oracle_path),
        target=None,
    )
    bundle = replace(bundle, snippets=(*bundle.snippets, oracle))
    tools, _ = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, bundle, now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.EXECUTING
    assert result.plan is not None


@pytest.mark.asyncio
async def test_expected_value_cannot_use_mutating_source_as_its_oracle() -> None:
    state = _state("Use the documented fixture expectation.")
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    raw_plan["provenance_ids"] = ["evidence-1", "oracle-evidence"]
    bundle = _bundle(state)
    self_oracle = replace(
        bundle.snippets[0],
        snippet_id="oracle-evidence",
        text="The fixture field Итог must equal 42.",
        target=None,
    )
    bundle = replace(bundle, snippets=(*bundle.snippets, self_oracle))
    tools, _ = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, bundle, now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.BLOCKED
    assert result.plan is None
    assert "independent cited visible evidence" in result.reason


@pytest.mark.asyncio
async def test_expected_value_must_be_grounded_in_user_goal() -> None:
    state = _state()
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    acceptance = cast(dict[str, object], verification["acceptance"])
    steps = cast(list[dict[str, object]], acceptance["steps"])
    steps[-1]["expected"] = "999"
    tools, _ = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, _bundle(state), now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.BLOCKED
    assert result.plan is None
    assert "expected value" in result.reason
    assert "not grounded in the user goal" in result.reason
