from __future__ import annotations

import json

import pytest

from integrations.enterprise._cc1c_protocol import _compile_scenario
from integrations.enterprise.scenario import (
    AcceptanceMutationMode,
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
)
from tools.onec import TestScenarioId as ScenarioId


def _scenario(
    *steps: AcceptanceStep,
    mutation_mode: AcceptanceMutationMode = AcceptanceMutationMode.READ_ONLY,
) -> AcceptanceScenario:
    return AcceptanceScenario(
        scenario_id=ScenarioId("fixture.form-field"),
        name="Open a form and verify one usable field",
        steps=steps,
        mutation_mode=mutation_mode,
    )


def test_form_acceptance_steps_require_targets() -> None:
    for kind in (
        AcceptanceStepKind.NAVIGATE_LINK,
        AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM,
        AcceptanceStepKind.CLICK_ELEMENT,
        AcceptanceStepKind.OPEN_COMMAND,
        AcceptanceStepKind.SET_FIELD_VALUE,
        AcceptanceStepKind.ASSERT_FIELD_USABLE,
        AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
    ):
        with pytest.raises(ValueError, match="requires target"):
            AcceptanceStep("missing", kind)


def test_compiler_uses_semantic_web_test_helpers_for_form_field() -> None:
    scenario = _scenario(
        AcceptanceStep("navigate", AcceptanceStepKind.NAVIGATE_LINK, "Catalog.GoldenItem"),
        AcceptanceStep("create", AcceptanceStepKind.CLICK_ELEMENT, "Создать"),
        AcceptanceStep("field", AcceptanceStepKind.ASSERT_FIELD_USABLE, 'Field "quoted"\\name'),
    )

    code = _compile_scenario(scenario)

    assert 'navigateLink("Catalog.GoldenItem")' in code
    assert "clickElement(" in code
    assert "const f=await getFormState()" in code
    assert "const f=s&&s.form" not in code
    assert "Array.isArray(f.fields)?f.fields:[]" in code
    assert "fields.find(v=>v.name===t)" in code
    assert "formCount=" in code
    assert "message=" in code
    assert "fields=" in code
    assert "x.disabled===true" in code
    assert "x.readonly===true" in code
    assert json.dumps('Field "quoted"\\name', ensure_ascii=False) in code
    assert "eval(" not in code
    assert "require(" not in code


def test_compiler_owns_create_command_for_semantic_object_create_form_action() -> None:
    scenario = _scenario(
        AcceptanceStep(
            "open",
            AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM,
            "Catalog.GoldenItem",
        ),
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )

    code = _compile_scenario(scenario)

    assert 'navigateLink("Catalog.GoldenItem")' in code
    assert 'clickElement("Создать")' in code
    assert "object create form opening completed" in code
    assert "arbitrary-selector" not in code


def test_compiler_uses_pinned_command_groups_and_semantic_open_helper() -> None:
    scenario = _scenario(
        AcceptanceStep(
            "present",
            AcceptanceStepKind.ASSERT_COMMAND_PRESENT,
            "Golden item",
        ),
        AcceptanceStep("run", AcceptanceStepKind.OPEN_COMMAND, "Golden item"),
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )

    code = _compile_scenario(scenario)

    assert "const raw=await getCommands()" in code
    assert "groups.flatMap(v=>Array.isArray(v)?v:[v])" in code
    assert "typeof v==='string'" in code
    assert 'openCommand("Golden item")' in code
    assert "command opened" in code
    assert "x.name===t" not in code
    assert "arbitrary-selector" not in code


def test_compiler_bounds_each_semantic_step_with_repository_timeout() -> None:
    scenario = _scenario(
        AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
        AcceptanceStep("field", AcceptanceStepKind.ASSERT_FIELD_USABLE, "Комментарий"),
    )

    code = _compile_scenario(scenario)

    assert "const stepTimeout=async(step_id,run)" in code
    assert "60000" in code
    assert 'await stepTimeout("ready",async()=>{' in code
    assert 'await stepTimeout("field",async()=>{' in code
    assert "ONEC_AI_STEP_TIMEOUT:" in code
    assert "semantic step timed out" in code
    assert "clearTimeout(timer)" in code


def test_field_input_uses_exact_resolved_control_and_verifies_applied_value() -> None:
    code = _compile_scenario(
        _scenario(
            AcceptanceStep(
                "set",
                AcceptanceStepKind.SET_FIELD_VALUE,
                "GoldenCode",
                "93",
            ),
            mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
        )
    )

    assert "const f=await getFormState()" in code
    assert "fields.find(v=>v.name===t)" in code
    assert "const input=p.locator('#'+id)" in code
    assert "await input.fill(value)" in code
    assert "await input.press('Tab')" in code
    assert "const after=await getFormState()" in code
    assert "field value was not applied" in code
    assert "field value set" in code
    assert json.dumps("93", ensure_ascii=False) in code
    assert "eval(" not in code
    assert "require(" not in code

    with pytest.raises(ValueError, match="requires expected"):
        AcceptanceStep("set", AcceptanceStepKind.SET_FIELD_VALUE, "GoldenCode")


def test_field_assertion_reports_bounded_state_when_field_is_absent() -> None:
    code = _compile_scenario(
        _scenario(AcceptanceStep("field", AcceptanceStepKind.ASSERT_FIELD_USABLE, "Комментарий"))
    )

    assert "required field not present; " in code
    assert "fields.slice(0,12)" in code
    assert ".slice(0,64)" in code
    assert ".slice(0,160)" in code
    assert "required field is disabled" in code
    assert "required field is read-only" in code
    assert "required field present and usable" in code


def test_field_value_assertion_compares_exact_semantic_value_and_emits_bounded_observation() -> (
    None
):
    code = _compile_scenario(
        _scenario(
            AcceptanceStep(
                "value",
                AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
                'Наименование "контрагента"',
                'ООО "Север"',
            )
        )
    )

    assert "const f=await getFormState()" in code
    assert "const actual=String(field.value??'')" in code
    assert "if(actual!==expected)" in code
    assert "actual.slice(0,1024)" in code
    assert "field value differs from expected" in code
    assert "field value equals expected" in code
    assert json.dumps('Наименование "контрагента"', ensure_ascii=False) in code
    assert json.dumps('ООО "Север"', ensure_ascii=False) in code
    assert "eval(" not in code
    assert "require(" not in code
