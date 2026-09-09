from __future__ import annotations

import asyncio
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
    EvidenceKind,
    EvidenceRef,
    FailureKind,
    OperationControls,
    OperationStatus,
    Retryability,
)
from tools.onec import TestScenarioId as ScenarioId

_STRUCTURED_OUTCOMES = frozenset(
    {
        EnterpriseOutcome.PASSED,
        EnterpriseOutcome.ASSERTION_FAILED,
        EnterpriseOutcome.APPLICATION_ERROR,
    }
)


class CleanupBackend:
    def __init__(self, outcome: EnterpriseOutcome, evidence_root: Path) -> None:
        self._outcome = outcome
        self._evidence_root = evidence_root

    def availability_reason(self) -> str | None:
        return None

    async def run(
        self, scenario: AcceptanceScenario, controls: OperationControls
    ) -> EnterpriseBackendResult:
        del scenario, controls
        passed = self._outcome is EnterpriseOutcome.PASSED
        evidence: tuple[EvidenceRef, ...] = ()
        if self._outcome in _STRUCTURED_OUTCOMES:
            self._evidence_root.mkdir(parents=True, exist_ok=True)
            path = self._evidence_root / f"{self._outcome.value}.json"
            path.write_text("{}", encoding="utf-8")
            evidence = (
                EvidenceRef(
                    evidence_id=f"enterprise:{self._outcome.value}",
                    kind=EvidenceKind.TEST_RESULT,
                    location=str(path),
                    media_type="application/json",
                ),
            )
        return EnterpriseBackendResult(
            self._outcome,
            0.1,
            "cleanup not confirmed",
            steps=(EnterpriseStepResult("ready", passed, "step result"),),
            evidence=evidence,
            execution_started=True,
            cleanup_confirmed=False,
        )

    async def close(self) -> None:
        pass


class RetryCloseBackend(CleanupBackend):
    def __init__(self, evidence_root: Path) -> None:
        super().__init__(EnterpriseOutcome.PASSED, evidence_root)
        self.close_attempts = 0

    async def close(self) -> None:
        self.close_attempts += 1
        if self.close_attempts == 1:
            raise asyncio.CancelledError


def _scenario() -> AcceptanceScenario:
    return AcceptanceScenario(
        scenario_id=ScenarioId("fixture.cleanup"),
        name="Cleanup handling",
        steps=(AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
    )


@pytest.mark.asyncio
async def test_cleanup_failure_cannot_turn_pass_into_success(tmp_path: Path) -> None:
    scenario = _scenario()
    evidence_root = tmp_path / "evidence"
    result = await EnterpriseAcceptanceAdapter(
        (scenario,),
        CleanupBackend(EnterpriseOutcome.PASSED, evidence_root),
        evidence_root=evidence_root,
    ).run_test(scenario.scenario_id)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None and result.failure.kind is FailureKind.INTERNAL
    assert result.value is None


@pytest.mark.asyncio
async def test_cleanup_failure_preserves_primary_assertion_failure(tmp_path: Path) -> None:
    scenario = _scenario()
    evidence_root = tmp_path / "evidence"
    result = await EnterpriseAcceptanceAdapter(
        (scenario,),
        CleanupBackend(EnterpriseOutcome.ASSERTION_FAILED, evidence_root),
        evidence_root=evidence_root,
    ).run_test(scenario.scenario_id)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None and result.failure.kind is FailureKind.ACCEPTANCE_TEST
    assert any(item.code == "enterprise.cleanup-unconfirmed" for item in result.diagnostics)


@pytest.mark.parametrize(
    "outcome",
    (
        EnterpriseOutcome.TIMEOUT,
        EnterpriseOutcome.PUBLICATION_ERROR,
        EnterpriseOutcome.BROWSER_ERROR,
    ),
)
@pytest.mark.asyncio
async def test_unconfirmed_cleanup_never_advertises_safe_retry(
    tmp_path: Path,
    outcome: EnterpriseOutcome,
) -> None:
    scenario = _scenario()
    evidence_root = tmp_path / "evidence"
    result = await EnterpriseAcceptanceAdapter(
        (scenario,), CleanupBackend(outcome, evidence_root), evidence_root=evidence_root
    ).run_test(scenario.scenario_id)

    assert result.failure is not None
    assert result.failure.retryability is Retryability.NEVER


@pytest.mark.asyncio
async def test_close_can_retry_after_cancellation(tmp_path: Path) -> None:
    scenario = _scenario()
    backend = RetryCloseBackend(tmp_path / "evidence")
    adapter = EnterpriseAcceptanceAdapter((scenario,), backend, evidence_root=tmp_path / "evidence")

    with pytest.raises(asyncio.CancelledError):
        await adapter.close()
    await adapter.close()
    await adapter.close()

    assert backend.close_attempts == 2
