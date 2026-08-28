from __future__ import annotations

import json

import pytest

from integrations.enterprise._cc1c_execution import (
    _complete_protocol_stdout,
    _with_outer_error,
)
from integrations.enterprise._cc1c_process import WindowsOwnedTreeRunner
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


def test_parser_extracts_structured_step_marker_with_observed_value() -> None:
    stdout = json.dumps(
        {
            "ok": True,
            "output": (
                'ONEC_AI_STEP={"step_id":"value","passed":true,'
                '"summary":"value matched","observed_value":"ООО Север"}'
            ),
            "elapsed": 0.2,
        }
    )

    parsed = _parse_web_test_output(stdout)

    assert parsed is not None
    steps, ok, error = parsed
    assert ok is True and error == ""
    assert steps[0].step_id == "value" and steps[0].passed
    assert steps[0].observed_value == "ООО Север"


@pytest.mark.parametrize("field", ("step_id", "summary"))
def test_parser_rejects_non_string_step_fields(field: str) -> None:
    item: dict[str, object] = {
        "step_id": "ready",
        "passed": True,
        "summary": "ready",
    }
    item[field] = 1
    stdout = json.dumps(
        {
            "ok": True,
            "output": "ONEC_AI_STEP=" + json.dumps(item),
            "error": "",
        }
    )

    assert _parse_web_test_output(stdout) is None


def test_parser_rejects_non_string_observed_value() -> None:
    stdout = json.dumps(
        {
            "ok": True,
            "output": (
                'ONEC_AI_STEP={"step_id":"value","passed":true,'
                '"summary":"value matched","observed_value":1}'
            ),
            "error": "",
        }
    )

    assert _parse_web_test_output(stdout) is None


def test_protocol_payload_is_not_lost_to_diagnostic_tail_bound() -> None:
    marker = 'ONEC_AI_STEP={"step_id":"ready","passed":true,"summary":"ready"}'
    stdout = json.dumps(
        {
            "ok": True,
            "output": ("noise\n" * 3000) + marker,
            "error": "",
        }
    )
    assert len(stdout) > 8192
    runner = WindowsOwnedTreeRunner(capture_chars=64)

    outcome = runner._outcome(0, stdout.encode("utf-8"), b"")
    protocol_stdout = _complete_protocol_stdout(outcome)

    assert len(outcome.stdout) <= 64
    assert protocol_stdout is not None
    assert protocol_stdout == stdout
    assert _parse_web_test_output(protocol_stdout) is not None


def test_runtime_error_summary_preserves_specific_bounded_outer_error() -> None:
    summary = _with_outer_error(
        "application/runtime error",
        "TypeError: Cannot read properties of undefined\n    at generated-scenario:1:2",
    )

    assert "TypeError: Cannot read properties of undefined" in summary
    assert "\n" not in summary
    assert len(summary) < 600


def test_assertion_marker_does_not_duplicate_specific_step_summary() -> None:
    assert (
        _with_outer_error("required field not present", "ONEC_AI_ASSERTION:field")
        == "required field not present"
    )
