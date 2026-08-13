from __future__ import annotations

import json

from integrations.enterprise._cc1c_protocol import _compile_scenario, _parse_web_test_output
from integrations.enterprise.scenario import AcceptanceScenario, AcceptanceStep, AcceptanceStepKind
from tools.onec import TestScenarioId as ScenarioId


def test_semantic_compiler_json_escapes_targets_without_eval() -> None:
    scenario = AcceptanceScenario(
        scenario_id=ScenarioId("fixture.safe"),
        name="Safe compiler",
        steps=(
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep(
                "section",
                AcceptanceStepKind.ASSERT_SECTION_PRESENT,
                'Section "quoted"\\name',
            ),
        ),
    )

    code = _compile_scenario(scenario)

    assert "ONEC_AI_STEP=" in code
    assert json.dumps('Section "quoted"\\name', ensure_ascii=False) in code
    assert "eval(" not in code
    assert "require(" not in code


def test_parser_extracts_structured_step_marker() -> None:
    stdout = json.dumps(
        {
            "ok": True,
            "output": 'ONEC_AI_STEP={"step_id":"ready","passed":true,"summary":"ready"}',
            "elapsed": 0.2,
        }
    )

    parsed = _parse_web_test_output(stdout)

    assert parsed is not None
    steps, ok, error = parsed
    assert ok is True and error == ""
    assert steps[0].step_id == "ready" and steps[0].passed
