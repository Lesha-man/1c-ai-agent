from __future__ import annotations

from pathlib import Path

import pytest

from integrations.enterprise import (
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
    EnterpriseAcceptanceAdapter,
)
from integrations.enterprise._types import EnterpriseBackendResult, EnterpriseOutcome
from tools.onec import FailureKind, OperationControls
from tools.onec import TestScenarioId as ScenarioId


class Backend:
    def __init__(self) -> None:
        self.calls = 0

    def availability_reason(self) -> str | None:
        return None

    async def run(
        self, scenario: AcceptanceScenario, controls: OperationControls
    ) -> EnterpriseBackendResult:
        del scenario, controls
        self.calls += 1
        return EnterpriseBackendResult(EnterpriseOutcome.PASSED, 0.0, "unused")

    async def close(self) -> None:
        pass


@pytest.mark.asyncio
async def test_unknown_scenario_does_not_dispatch(tmp_path: Path) -> None:
    scenario = AcceptanceScenario(
        scenario_id=ScenarioId("fixture.known"),
        name="Known scenario",
        steps=(AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
    )
    backend = Backend()
    adapter = EnterpriseAcceptanceAdapter((scenario,), backend, evidence_root=tmp_path)

    result = await adapter.run_test(ScenarioId("fixture.missing"))

    assert result.failure is not None and result.failure.kind is FailureKind.INVALID_INPUT
    assert backend.calls == 0
