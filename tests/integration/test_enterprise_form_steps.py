from __future__ import annotations

import json

import pytest

from integrations.enterprise._cc1c_protocol import _compile_scenario
from integrations.enterprise.scenario import AcceptanceScenario, AcceptanceStep, AcceptanceStepKind
from tools.onec import TestScenarioId as ScenarioId


def _scenario(*steps: AcceptanceStep) -> AcceptanceScenario:
    return AcceptanceScenario(
        scenario_id=ScenarioId("fixture.form-field"),
        name="Open a form and verify one usable field",
        steps=steps,
    )


def test_form_acceptance_steps_require_targets() -> None:
    for kind in (
        AcceptanceStepKind.NAVIGATE_LINK,
        AcceptanceStepKind.CLICK_ELEMENT,
        AcceptanceStepKind.ASSERT_FIELD_USABLE,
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
    assert "getFormState()" in code
    assert "const f=s&&s.form" in code
    assert "Array.isArray(f.fields)" in code
    assert ".fields.find(v=>v.name===t)" in code
    assert "x.disabled===true" in code
    assert "x.readonly===true" in code
    assert json.dumps('Field "quoted"\\name', ensure_ascii=False) in code
    assert "eval(" not in code
    assert "require(" not in code


def test_field_assertion_reports_presence_disabled_and_readonly_separately() -> None:
    code = _compile_scenario(
        _scenario(AcceptanceStep("field", AcceptanceStepKind.ASSERT_FIELD_USABLE, "Комментарий"))
    )

    assert "required field not present" in code
    assert "required field is disabled" in code
    assert "required field is read-only" in code
    assert "required field present and usable" in code
