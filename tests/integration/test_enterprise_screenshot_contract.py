from __future__ import annotations

from integrations.enterprise import (
    AcceptanceEvidence,
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
)
from integrations.enterprise._types import (
    EnterpriseBackendResult,
    EnterpriseOutcome,
    EnterpriseStepResult,
)
from integrations.enterprise._validation import validate_backend_result
from tools.onec import EvidenceKind, EvidenceRef
from tools.onec import TestScenarioId as ScenarioId


def _result_evidence() -> EvidenceRef:
    return EvidenceRef(
        "result",
        EvidenceKind.TEST_RESULT,
        "result.json",
        media_type="application/json",
    )


def test_requested_failure_screenshot_is_required() -> None:
    scenario = AcceptanceScenario(
        scenario_id=ScenarioId("fixture.screenshot"),
        name="Screenshot contract",
        steps=(AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
        expected_evidence=(
            AcceptanceEvidence.STRUCTURED_STEPS,
            AcceptanceEvidence.SCREENSHOT_ON_FAILURE,
        ),
    )
    missing = EnterpriseBackendResult(
        EnterpriseOutcome.ASSERTION_FAILED,
        0.1,
        "failed",
        steps=(EnterpriseStepResult("ready", False, "failed"),),
        evidence=(_result_evidence(),),
        execution_started=True,
    )

    assert validate_backend_result(scenario, missing) == (
        "failure result requires requested SCREENSHOT evidence"
    )

    present = EnterpriseBackendResult(
        EnterpriseOutcome.ASSERTION_FAILED,
        0.1,
        "failed",
        steps=(EnterpriseStepResult("ready", False, "failed"),),
        evidence=(
            _result_evidence(),
            EvidenceRef("shot", EvidenceKind.SCREENSHOT, "shot.png", media_type="image/png"),
        ),
        execution_started=True,
    )
    assert validate_backend_result(scenario, present) is None
