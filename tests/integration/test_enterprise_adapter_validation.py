from __future__ import annotations

from pathlib import Path

import pytest

from integrations.enterprise import (
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
    EnterpriseAcceptanceAdapter,
)
from integrations.enterprise._types import (
    EnterpriseBackendResult,
    EnterpriseOutcome,
    EnterpriseStepResult,
)
from tools.onec import EvidenceKind, EvidenceRef, FailureKind, OperationControls
from tools.onec import TestScenarioId as ScenarioId


class Backend:
    def __init__(self, result: EnterpriseBackendResult) -> None:
        self.result = result

    def availability_reason(self) -> str | None:
        return None

    async def run(
        self, scenario: AcceptanceScenario, controls: OperationControls
    ) -> EnterpriseBackendResult:
        del scenario, controls
        return self.result

    async def close(self) -> None:
        pass


@pytest.mark.asyncio
async def test_reordered_step_evidence_is_rejected(tmp_path: Path) -> None:
    scenario = AcceptanceScenario(
        scenario_id=ScenarioId("fixture.steps"),
        name="Ordered steps",
        steps=(
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep("section", AcceptanceStepKind.ASSERT_SECTION_PRESENT, "Main"),
        ),
    )
    backend = Backend(
        EnterpriseBackendResult(
            EnterpriseOutcome.PASSED,
            0.1,
            "bad order",
            steps=(
                EnterpriseStepResult("section", True, "section"),
                EnterpriseStepResult("ready", True, "ready"),
            ),
            execution_started=True,
        )
    )
    result = await EnterpriseAcceptanceAdapter(
        (scenario,), backend, evidence_root=tmp_path
    ).run_test(scenario.scenario_id)

    assert result.failure is not None and result.failure.kind is FailureKind.INTERNAL


@pytest.mark.asyncio
async def test_executed_failure_requires_structured_result_evidence(tmp_path: Path) -> None:
    scenario = AcceptanceScenario(
        scenario_id=ScenarioId("fixture.failure-evidence"),
        name="Failed execution evidence",
        steps=(AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
    )
    backend = Backend(
        EnterpriseBackendResult(
            EnterpriseOutcome.ASSERTION_FAILED,
            0.1,
            "assertion failed",
            steps=(EnterpriseStepResult("ready", False, "failed"),),
            execution_started=True,
        )
    )

    result = await EnterpriseAcceptanceAdapter(
        (scenario,), backend, evidence_root=tmp_path
    ).run_test(scenario.scenario_id)

    assert result.failure is not None and result.failure.kind is FailureKind.INTERNAL


@pytest.mark.asyncio
async def test_evidence_outside_configured_root_is_rejected(tmp_path: Path) -> None:
    scenario = AcceptanceScenario(
        scenario_id=ScenarioId("fixture.evidence"),
        name="Evidence boundary",
        steps=(AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
    )
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    backend = Backend(
        EnterpriseBackendResult(
            EnterpriseOutcome.PASSED,
            0.1,
            "passed",
            steps=(EnterpriseStepResult("ready", True, "ready"),),
            evidence=(
                EvidenceRef(
                    evidence_id="outside",
                    kind=EvidenceKind.TEST_RESULT,
                    location=str(outside),
                    media_type="application/json",
                ),
            ),
            execution_started=True,
        )
    )
    result = await EnterpriseAcceptanceAdapter(
        (scenario,), backend, evidence_root=tmp_path / "allowed"
    ).run_test(scenario.scenario_id)

    assert result.failure is not None and result.failure.kind is FailureKind.INTERNAL
