from __future__ import annotations

from pathlib import Path

import pytest

from integrations.enterprise import EnterpriseAcceptanceAdapter
from integrations.enterprise._types import (
    EnterpriseBackendResult,
    EnterpriseOutcome,
    EnterpriseStepResult,
)
from tools.acceptance import (
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
    AcceptanceTools,
)
from tools.onec import EvidenceKind, EvidenceRef, OperationControls, OperationStatus, TestScenarioId


class DynamicBackend:
    def __init__(self, evidence_root: Path) -> None:
        self.evidence_root = evidence_root
        self.scenarios: list[AcceptanceScenario] = []

    def availability_reason(self) -> str | None:
        return None

    async def run(
        self,
        scenario: AcceptanceScenario,
        controls: OperationControls,
    ) -> EnterpriseBackendResult:
        assert controls.timeout_seconds is not None and controls.timeout_seconds > 0
        self.scenarios.append(scenario)
        result_path = self.evidence_root / "dynamic-result.json"
        result_path.write_text('{"status":"passed"}', encoding="utf-8")
        return EnterpriseBackendResult(
            EnterpriseOutcome.PASSED,
            0.01,
            "dynamic behavior passed",
            steps=tuple(
                EnterpriseStepResult(step.step_id, True, f"observed {step.kind.value}")
                for step in scenario.steps
            ),
            evidence=(
                EvidenceRef(
                    "dynamic-result",
                    EvidenceKind.TEST_RESULT,
                    str(result_path),
                    media_type="application/json",
                ),
            ),
            execution_started=True,
        )

    async def close(self) -> None:
        pass


@pytest.mark.asyncio
async def test_dynamic_acceptance_dispatches_typed_scenario_without_registry_hardcoding(
    tmp_path: Path,
) -> None:
    backend = DynamicBackend(tmp_path)
    adapter = EnterpriseAcceptanceAdapter((), backend, evidence_root=tmp_path)
    acceptance: AcceptanceTools = adapter
    scenario = AcceptanceScenario(
        TestScenarioId("task.dynamic.acceptance"),
        "Verify task-derived UI behavior",
        (
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep("section", AcceptanceStepKind.ASSERT_SECTION_PRESENT, "Продажи"),
            AcceptanceStep("command", AcceptanceStepKind.ASSERT_COMMAND_PRESENT, "Создать"),
        ),
    )

    result = await acceptance.run_acceptance(scenario)

    assert result.status is OperationStatus.SUCCEEDED
    assert backend.scenarios == [scenario]
    assert result.value is not None and result.value.scenario == scenario.scenario_id
    assert tuple(item.step_id for item in result.value.steps) == ("ready", "section", "command")
    assert all(item.passed for item in result.value.steps)
    assert result.evidence[0].sha256 is not None
