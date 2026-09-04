from __future__ import annotations

from pathlib import Path

import pytest

from integrations.enterprise import (
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
    EnterpriseAcceptanceAdapter,
)
from integrations.enterprise._cc1c_process import TreeProcessOutcome
from integrations.enterprise._cc1c_terminal import process_terminal
from integrations.enterprise._types import EnterpriseBackendResult, EnterpriseOutcome
from tools.onec import Diagnostic, FailureKind, OperationControls
from tools.onec import TestScenarioId as ScenarioId


class _Backend:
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


def test_process_terminal_preserves_safe_native_process_status() -> None:
    result = process_terminal(
        EnterpriseOutcome.PUBLICATION_ERROR,
        0.0,
        "publication failed",
        TreeProcessOutcome(
            started=True,
            exit_code=1,
            stdout="native stdout",
            stderr="native stderr",
        ),
    )

    assert result.diagnostics
    diagnostic = result.diagnostics[0]
    assert diagnostic.code == "enterprise.process-status"
    assert "exit_code=1" in diagnostic.message
    assert "stdout_present=true" in diagnostic.message
    assert "stderr_present=true" in diagnostic.message
    assert diagnostic.raw_excerpt == ""
    assert "native stdout" not in diagnostic.message
    assert "native stderr" not in diagnostic.message


@pytest.mark.asyncio
async def test_backend_diagnostics_reach_operation_result(tmp_path: Path) -> None:
    scenario = AcceptanceScenario(
        scenario_id=ScenarioId("fixture.diagnostics"),
        name="Diagnostics",
        steps=(AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
    )
    backend = _Backend(
        EnterpriseBackendResult(
            EnterpriseOutcome.PUBLICATION_ERROR,
            0.1,
            "publication failed",
            diagnostics=(
                Diagnostic.bounded("enterprise.process-output", "native", "stderr detail"),
            ),
        )
    )

    result = await EnterpriseAcceptanceAdapter(
        (scenario,), backend, evidence_root=tmp_path
    ).run_test(scenario.scenario_id)

    assert result.failure is not None and result.failure.kind is FailureKind.TOOL_STARTUP
    assert any(item.raw_excerpt == "stderr detail" for item in result.diagnostics)
