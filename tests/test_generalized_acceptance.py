from __future__ import annotations

from dataclasses import replace
from typing import cast

import pytest

from agent.plan_codec import plan_from_dict, plan_to_dict
from agent.planned_acceptance import (
    PlannedEnterpriseVerification,
    decode_acceptance_scenario,
)
from agent.planner import Planner
from agent.state import TaskStatus
from agent.verifier import _test_observation_mismatch
from integrations.llm import ScriptedModel, ScriptedStep
from tests.test_planner import _bundle, _plan, _response, _state, _tools
from tools.acceptance import AcceptanceMutationMode, AcceptanceStepKind
from tools.onec import ConfigurationTarget, SourcePath, TestObservation, TestStepObservation


def test_model_acceptance_scenario_identity_binds_plan_revision_and_semantics() -> None:
    acceptance = {
        "name": "Verify exact value",
        "preconditions": ["Disposable TEST contains the fixture."],
        "steps": [
            {"step_id": "ready", "kind": "web-client-ready"},
            {
                "step_id": "value",
                "kind": "assert-field-value-equals",
                "target": "Итог",
                "expected": "42",
            },
        ],
        "screenshot_on_failure": True,
    }

    first = decode_acceptance_scenario(
        "enterprise-check",
        acceptance,
        plan_revision=1,
    )
    identical = decode_acceptance_scenario(
        "enterprise-check",
        acceptance,
        plan_revision=1,
    )
    revised = decode_acceptance_scenario(
        "enterprise-check",
        acceptance,
        plan_revision=2,
    )
    changed = decode_acceptance_scenario(
        "enterprise-check",
        {
            **acceptance,
            "steps": [
                {"step_id": "ready", "kind": "web-client-ready"},
                {
                    "step_id": "value",
                    "kind": "assert-field-value-equals",
                    "target": "Итог",
                    "expected": "43",
                },
            ],
        },
        plan_revision=1,
    )

    assert first.scenario_id == identical.scenario_id
    assert first.scenario_id != revised.scenario_id
    assert first.scenario_id != changed.scenario_id
    assert first.scenario_id.value.startswith("enterprise-check:r1:")


def test_stale_bound_browser_pass_is_rejected_after_replan() -> None:
    acceptance = {
        "name": "Verify exact value",
        "preconditions": ["Disposable TEST contains the fixture."],
        "steps": [
            {"step_id": "ready", "kind": "web-client-ready"},
            {
                "step_id": "value",
                "kind": "assert-field-value-equals",
                "target": "Итог",
                "expected": "42",
            },
        ],
        "screenshot_on_failure": True,
    }
    previous = decode_acceptance_scenario(
        "enterprise-check",
        acceptance,
        plan_revision=1,
    )
    current = decode_acceptance_scenario(
        "enterprise-check",
        acceptance,
        plan_revision=2,
    )
    stale_pass = TestObservation(
        previous.scenario_id,
        True,
        "stale pass",
        steps=(
            TestStepObservation("ready", True, "web client ready"),
            TestStepObservation("value", True, "field value equals expected", "42"),
        ),
    )

    mismatch = _test_observation_mismatch(
        stale_pass,
        current.scenario_id,
        current,
    )

    assert mismatch is not None
    assert "different scenario" in mismatch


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
    bundle = _bundle(state)
    raw_plan["provenance_ids"] = ["evidence-1", "object-evidence"]
    object_evidence = replace(
        bundle.snippets[0],
        snippet_id="object-evidence",
        text="Repository discovery resolved Catalog.GoldenItem.",
        source_path=None,
        target=ConfigurationTarget("Catalog", "GoldenItem"),
    )
    bundle = replace(bundle, snippets=(*bundle.snippets, object_evidence))
    tools, raw = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, bundle, now="2026-08-14T00:00:00Z")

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
    bundle = _bundle(state)
    raw_plan["provenance_ids"] = ["evidence-1", "object-evidence"]
    resolved = ConfigurationTarget("Catalog", "GoldenItem")
    object_evidence = replace(
        bundle.snippets[0],
        snippet_id="object-evidence",
        text="Repository discovery resolved Catalog.GoldenItem.",
        source_path=None,
        target=resolved,
    )
    bundle = replace(bundle, snippets=(*bundle.snippets, object_evidence))
    tools, raw = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, bundle, now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.EXECUTING
    assert result.plan is not None
    planned = result.plan.verification_steps[0]
    assert isinstance(planned, PlannedEnterpriseVerification)
    assert planned.acceptance is not None
    assert planned.acceptance.steps[1].kind is AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM
    assert planned.acceptance.steps[1].target == "Catalog.GoldenItem"
    assert planned.acceptance.mutation_mode is AcceptanceMutationMode.MAY_COMMIT
    assert raw.mutations == []


@pytest.mark.asyncio
async def test_model_planned_object_create_form_rejects_goal_only_unresolved_target() -> None:
    state = _state(
        "Open the Catalog.GoldenItem create form and verify the Наименование field is usable."
    )
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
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
    tools, _ = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, _bundle(state), now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.BLOCKED
    assert result.plan is None
    assert "not resolved by cited repository discovery/metadata evidence" in result.reason


@pytest.mark.asyncio
async def test_model_planned_object_create_form_rejects_non_browser_object_type() -> None:
    state = _state(
        "Open CommonModule.Calculation as an object create form and verify field X is usable."
    )
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    verification["acceptance"] = {
        "name": "Reject unsupported browser object type",
        "preconditions": ["Disposable TEST contains the discovered resource."],
        "steps": [
            {"step_id": "ready", "kind": "web-client-ready"},
            {
                "step_id": "open",
                "kind": "open-object-create-form",
                "target": "CommonModule.Calculation",
            },
            {
                "step_id": "field",
                "kind": "assert-field-usable",
                "target": "X",
            },
        ],
        "screenshot_on_failure": True,
    }
    tools, _ = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, _bundle(state), now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.BLOCKED
    assert result.plan is None
    assert "not resolved by cited repository discovery/metadata evidence" in result.reason


@pytest.mark.asyncio
async def test_model_planned_object_create_form_ignores_unobserved_plan_resource_target() -> None:
    state = _state(
        "Open the Catalog.GoldenItem create form and verify the Наименование field is usable."
    )
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    resources = cast(list[dict[str, object]], raw_plan["resources"])
    resources.append(
        {
            "resource_id": "browser-target",
            "kind": "configuration-target",
            "reference": "Catalog.GoldenItem",
            "mutating": False,
            "justification": "Model-declared target must not create discovery authority.",
            "evidence_ids": ["evidence-1"],
        }
    )
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    verification["acceptance"] = {
        "name": "Reject self-authorized browser target",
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
    tools, _ = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, _bundle(state), now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.BLOCKED
    assert result.plan is None
    assert "not resolved by cited repository discovery/metadata evidence" in result.reason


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
@pytest.mark.parametrize(
    ("goal", "requirement"),
    [
        (
            "Run Пересчитать; Итог must equal 42 and remain stored in the database after reopening.",
            "After reopening, the persisted business state keeps Итог equal to 42.",
        ),
        (
            "Save the new catalog item.",
            "Save the new catalog item before completing the task.",
        ),
        (
            "The item still exists when the client is opened again.",
            "The item still exists when the client is opened again.",
        ),
        (
            "Записать документ.",
            "Записать документ перед завершением задачи.",
        ),
    ],
)
async def test_browser_only_plan_cannot_claim_persisted_business_state(
    goal: str,
    requirement: str,
) -> None:
    state = _state(goal)
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    criteria = cast(list[dict[str, object]], raw_plan["acceptance_criteria"])
    criteria[0]["requirement"] = requirement
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    verification["acceptance"] = {
        "name": "UI-only observation is insufficient for persisted state",
        "preconditions": ["The fixture document is open in disposable TEST."],
        "steps": [
            {"step_id": "ready", "kind": "web-client-ready"},
            {
                "step_id": "open",
                "kind": "open-object-create-form",
                "target": "Catalog.GoldenItem",
            },
            {
                "step_id": "command-present",
                "kind": "assert-command-present",
                "target": "Пересчитать",
            },
            {"step_id": "run", "kind": "open-command", "target": "Пересчитать"},
            {
                "step_id": "value",
                "kind": "assert-field-value-equals",
                "target": "Итог",
                "expected": "42",
            },
        ],
        "screenshot_on_failure": True,
    }
    tools, _ = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, _bundle(state), now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.BLOCKED
    assert result.plan is None
    assert "independent authoritative state assertion" in result.reason


@pytest.mark.asyncio
async def test_model_planned_semantic_command_derives_may_commit_without_generic_click() -> None:
    state = _state(
        "Open Catalog.GoldenItem, run Пересчитать, and verify Итог equals 42 in disposable TEST."
    )
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    verification["acceptance"] = {
        "name": "Verify recalculation behavior",
        "preconditions": ["The fixture document is open in disposable TEST."],
        "steps": [
            {"step_id": "ready", "kind": "web-client-ready"},
            {
                "step_id": "open",
                "kind": "open-object-create-form",
                "target": "Catalog.GoldenItem",
            },
            {
                "step_id": "command-present",
                "kind": "assert-command-present",
                "target": "Пересчитать",
            },
            {"step_id": "run", "kind": "open-command", "target": "Пересчитать"},
            {
                "step_id": "value",
                "kind": "assert-field-value-equals",
                "target": "Итог",
                "expected": "42",
            },
        ],
        "screenshot_on_failure": True,
    }
    bundle = _bundle(state)
    raw_plan["provenance_ids"] = ["evidence-1", "object-evidence"]
    object_evidence = replace(
        bundle.snippets[0],
        snippet_id="object-evidence",
        text="Repository discovery resolved Catalog.GoldenItem.",
        source_path=None,
        target=ConfigurationTarget("Catalog", "GoldenItem"),
    )
    bundle = replace(bundle, snippets=(*bundle.snippets, object_evidence))
    tools, raw = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, bundle, now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.EXECUTING
    assert result.plan is not None
    planned = result.plan.verification_steps[0]
    assert isinstance(planned, PlannedEnterpriseVerification)
    assert planned.acceptance is not None
    assert planned.acceptance.mutation_mode is AcceptanceMutationMode.MAY_COMMIT
    assert planned.acceptance.steps[3].kind is AcceptanceStepKind.OPEN_COMMAND
    assert plan_from_dict(plan_to_dict(result.plan)) == result.plan
    assert raw.mutations == []


@pytest.mark.asyncio
async def test_model_planned_open_command_requires_prior_semantic_command_attestation() -> None:
    state = _state(
        "Open Catalog.GoldenItem, run Пересчитать, and verify Итог equals 42 in disposable TEST."
    )
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    verification["acceptance"] = {
        "name": "Blind command invocation is not allowed",
        "preconditions": ["The fixture document is open in disposable TEST."],
        "steps": [
            {"step_id": "ready", "kind": "web-client-ready"},
            {
                "step_id": "open",
                "kind": "open-object-create-form",
                "target": "Catalog.GoldenItem",
            },
            {"step_id": "run", "kind": "open-command", "target": "Пересчитать"},
            {
                "step_id": "value",
                "kind": "assert-field-value-equals",
                "target": "Итог",
                "expected": "42",
            },
        ],
        "screenshot_on_failure": True,
    }
    tools, _ = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, _bundle(state), now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.BLOCKED
    assert result.plan is None
    assert "requires an earlier assert-command-present" in result.reason


@pytest.mark.asyncio
async def test_model_planned_open_command_requires_explicit_object_form_context() -> None:
    state = _state("Run Пересчитать and verify Итог equals 42.")
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    verification["acceptance"] = {
        "name": "Reject command without exact form context",
        "preconditions": ["Disposable TEST is available."],
        "steps": [
            {"step_id": "ready", "kind": "web-client-ready"},
            {
                "step_id": "command-present",
                "kind": "assert-command-present",
                "target": "Пересчитать",
            },
            {"step_id": "run", "kind": "open-command", "target": "Пересчитать"},
            {
                "step_id": "value",
                "kind": "assert-field-value-equals",
                "target": "Итог",
                "expected": "42",
            },
        ],
        "screenshot_on_failure": True,
    }
    tools, _ = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, _bundle(state), now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.BLOCKED
    assert result.plan is None
    assert "open-object-create-form semantic context" in result.reason


@pytest.mark.asyncio
async def test_model_planned_navigation_invalidates_object_form_command_context() -> None:
    state = _state(
        "Open Catalog.GoldenItem, then navigate to Продажи; do not run Пересчитать on stale context."
    )
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    verification = cast(list[dict[str, object]], raw_plan["verification_steps"])[0]
    verification["acceptance"] = {
        "name": "Reject stale object form command context",
        "preconditions": ["Disposable TEST contains Catalog.GoldenItem."],
        "steps": [
            {"step_id": "ready", "kind": "web-client-ready"},
            {
                "step_id": "open",
                "kind": "open-object-create-form",
                "target": "Catalog.GoldenItem",
            },
            {
                "step_id": "command-present",
                "kind": "assert-command-present",
                "target": "Пересчитать",
            },
            {"step_id": "away", "kind": "navigate-section", "target": "Продажи"},
            {"step_id": "run", "kind": "open-command", "target": "Пересчитать"},
            {
                "step_id": "section",
                "kind": "assert-section-present",
                "target": "Продажи",
            },
        ],
        "screenshot_on_failure": True,
    }
    bundle = _bundle(state)
    raw_plan["provenance_ids"] = ["evidence-1", "object-evidence"]
    object_evidence = replace(
        bundle.snippets[0],
        snippet_id="object-evidence",
        text="Repository discovery resolved Catalog.GoldenItem.",
        source_path=None,
        target=ConfigurationTarget("Catalog", "GoldenItem"),
    )
    bundle = replace(bundle, snippets=(*bundle.snippets, object_evidence))
    tools, _ = _tools()

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, bundle, now="2026-08-14T00:00:00Z")

    assert result.state.status is TaskStatus.BLOCKED
    assert result.plan is None
    assert "open-object-create-form semantic context" in result.reason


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
