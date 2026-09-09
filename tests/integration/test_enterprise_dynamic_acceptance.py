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


class FailingDynamicBackend(DynamicBackend):
    async def run(
        self,
        scenario: AcceptanceScenario,
        controls: OperationControls,
    ) -> EnterpriseBackendResult:
        assert controls.timeout_seconds is not None and controls.timeout_seconds > 0
        self.scenarios.append(scenario)
        result_path = self.evidence_root / "dynamic-failure.json"
        result_path.write_text('{"status":"assertion-failed"}', encoding="utf-8")
        return EnterpriseBackendResult(
            EnterpriseOutcome.ASSERTION_FAILED,
            0.01,
            "dynamic behavior failed",
            steps=(
                EnterpriseStepResult("ready", True, "web client ready"),
                EnterpriseStepResult(
                    "value",
                    False,
                    "field value differs from expected",
                    "ООО Факт",
                ),
            ),
            evidence=(
                EvidenceRef(
                    "dynamic-failure",
                    EvidenceKind.TEST_RESULT,
                    str(result_path),
                    media_type="application/json",
                ),
            ),
            execution_started=True,
        )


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


@pytest.mark.asyncio
async def test_failed_dynamic_acceptance_surfaces_bounded_observed_value_for_repair(
    tmp_path: Path,
) -> None:
    backend = FailingDynamicBackend(tmp_path)
    adapter = EnterpriseAcceptanceAdapter((), backend, evidence_root=tmp_path)
    scenario = AcceptanceScenario(
        TestScenarioId("task.dynamic.failure"),
        "Verify exact field value",
        (
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep(
                "value",
                AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
                "Наименование",
                "ООО Ожидание",
            ),
        ),
    )

    result = await adapter.run_acceptance(scenario)

    assert result.status is OperationStatus.FAILED
    assert result.value is not None
    assert result.value.scenario == scenario.scenario_id
    assert result.value.passed is False
    assert tuple(item.step_id for item in result.value.steps) == ("ready", "value")
    assert result.value.steps[0].passed is True
    assert result.value.steps[1].passed is False
    assert result.value.steps[1].observed_value == "ООО Факт"
    failed_step = next(item for item in result.diagnostics if item.code == "enterprise.failed-step")
    assert "step=value" in failed_step.message
    assert "field value differs from expected" in failed_step.message
    assert "ООО Факт" in failed_step.message
    assert result.evidence[0].sha256 is not None
