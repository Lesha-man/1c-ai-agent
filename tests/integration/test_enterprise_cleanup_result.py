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
from tools.onec import (
    FailureKind,
    OperationControls,
    OperationStatus,
)
from tools.onec import (
    TestScenarioId as ScenarioId,
)


class CleanupBackend:
    def __init__(self, outcome: EnterpriseOutcome) -> None:
        self._outcome = outcome

    def availability_reason(self) -> str | None:
        return None

    async def run(
        self, scenario: AcceptanceScenario, controls: OperationControls
    ) -> EnterpriseBackendResult:
        del scenario, controls
        passed = self._outcome is EnterpriseOutcome.PASSED
        return EnterpriseBackendResult(
            self._outcome,
            0.1,
            "cleanup not confirmed",
            steps=(EnterpriseStepResult("ready", passed, "step result"),),
            execution_started=True,
            cleanup_confirmed=False,
        )

    async def close(self) -> None:
        pass


def _scenario() -> AcceptanceScenario:
    return AcceptanceScenario(
        scenario_id=ScenarioId("fixture.cleanup"),
        name="Cleanup handling",
        steps=(AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
    )


@pytest.mark.asyncio
async def test_cleanup_failure_cannot_turn_pass_into_success(tmp_path: Path) -> None:
    scenario = _scenario()
    result = await EnterpriseAcceptanceAdapter(
        (scenario,), CleanupBackend(EnterpriseOutcome.PASSED), evidence_root=tmp_path
    ).run_test(scenario.scenario_id)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None and result.failure.kind is FailureKind.INTERNAL


@pytest.mark.asyncio
async def test_cleanup_failure_preserves_primary_assertion_failure(tmp_path: Path) -> None:
    scenario = _scenario()
    result = await EnterpriseAcceptanceAdapter(
        (scenario,),
        CleanupBackend(EnterpriseOutcome.ASSERTION_FAILED),
        evidence_root=tmp_path,
    ).run_test(scenario.scenario_id)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None and result.failure.kind is FailureKind.ACCEPTANCE_TEST
    assert any(item.code == "enterprise.cleanup-unconfirmed" for item in result.diagnostics)
