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
from tools.onec import EvidenceKind, EvidenceRef, FailureKind, OperationControls, OperationStatus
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


def scenario() -> AcceptanceScenario:
    return AcceptanceScenario(
        scenario_id=ScenarioId("fixture.web-ready"),
        name="Fixture ready",
        steps=(AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
    )


def evidence(root: Path) -> EvidenceRef:
    root.mkdir()
    path = root / "result.json"
    path.write_text("{}", encoding="utf-8")
    return EvidenceRef(
        evidence_id="enterprise:result",
        kind=EvidenceKind.TEST_RESULT,
        location=str(path),
        media_type="application/json",
    )


@pytest.mark.asyncio
async def test_pass_requires_structured_steps_and_evidence(tmp_path: Path) -> None:
    item = scenario()
    root = tmp_path / "evidence"
    backend = Backend(
        EnterpriseBackendResult(
            EnterpriseOutcome.PASSED,
            0.1,
            "passed",
            steps=(EnterpriseStepResult("ready", True, "ready"),),
            evidence=(evidence(root),),
            execution_started=True,
        )
    )
    result = await EnterpriseAcceptanceAdapter((item,), backend, evidence_root=root).run_test(
        item.scenario_id
    )

    assert result.status is OperationStatus.SUCCEEDED
    assert result.value is not None and result.value.passed
    assert result.evidence[0].sha256 is not None


@pytest.mark.asyncio
async def test_assertion_failure_is_non_retryable(tmp_path: Path) -> None:
    item = scenario()
    root = tmp_path / "evidence"
    backend = Backend(
        EnterpriseBackendResult(
            EnterpriseOutcome.ASSERTION_FAILED,
            0.1,
            "missing section",
            steps=(EnterpriseStepResult("ready", False, "missing section"),),
            evidence=(evidence(root),),
            execution_started=True,
        )
    )
    result = await EnterpriseAcceptanceAdapter((item,), backend, evidence_root=root).run_test(
        item.scenario_id
    )

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.ACCEPTANCE_TEST
    assert result.failure.retryability.value == "never"
