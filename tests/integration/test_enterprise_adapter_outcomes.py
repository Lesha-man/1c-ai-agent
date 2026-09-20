from __future__ import annotations

from pathlib import Path

import pytest

from integrations.enterprise import (
    AcceptanceMutationMode,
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
    MutationState,
    OperationControls,
    OperationStatus,
    Retryability,
)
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


def mutating_scenario() -> AcceptanceScenario:
    return AcceptanceScenario(
        scenario_id=ScenarioId("fixture.command"),
        name="Run command and verify result",
        steps=(
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep("run", AcceptanceStepKind.OPEN_COMMAND, "Пересчитать"),
            AcceptanceStep(
                "value",
                AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
                "Итог",
                "42",
            ),
        ),
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )


@pytest.mark.asyncio
async def test_may_commit_success_requires_known_mutation(tmp_path: Path) -> None:
    item = mutating_scenario()
    root = tmp_path / "evidence"
    backend = Backend(
        EnterpriseBackendResult(
            EnterpriseOutcome.PASSED,
            0.1,
            "passed",
            steps=(
                EnterpriseStepResult("ready", True, "ready"),
                EnterpriseStepResult("run", True, "command opened"),
                EnterpriseStepResult("value", True, "value matches", "42"),
            ),
            evidence=(evidence(root),),
            mutation_state=MutationState.MUTATED,
            execution_started=True,
        )
    )
    result = await EnterpriseAcceptanceAdapter((item,), backend, evidence_root=root).run_test(
        item.scenario_id
    )

    assert result.status is OperationStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_conservative_may_commit_success_can_prove_no_mutation(tmp_path: Path) -> None:
    item = AcceptanceScenario(
        scenario_id=ScenarioId("fixture.conservative-command"),
        name="Conservative repository-authored scenario",
        steps=(AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )
    root = tmp_path / "evidence"
    backend = Backend(
        EnterpriseBackendResult(
            EnterpriseOutcome.PASSED,
            0.1,
            "passed without mutation",
            steps=(EnterpriseStepResult("ready", True, "ready"),),
            evidence=(evidence(root),),
            mutation_state=MutationState.NOT_MUTATED,
            execution_started=True,
        )
    )

    result = await EnterpriseAcceptanceAdapter((item,), backend, evidence_root=root).run_test(
        item.scenario_id
    )

    assert result.status is OperationStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_may_commit_failure_after_command_requires_reconciliation(tmp_path: Path) -> None:
    item = mutating_scenario()
    root = tmp_path / "evidence"
    backend = Backend(
        EnterpriseBackendResult(
            EnterpriseOutcome.ASSERTION_FAILED,
            0.1,
            "value mismatch after command",
            steps=(
                EnterpriseStepResult("ready", True, "ready"),
                EnterpriseStepResult("run", True, "command opened"),
                EnterpriseStepResult("value", False, "value mismatch", "41"),
            ),
            evidence=(evidence(root),),
            mutation_state=MutationState.UNKNOWN,
            execution_started=True,
        )
    )
    result = await EnterpriseAcceptanceAdapter((item,), backend, evidence_root=root).run_test(
        item.scenario_id
    )

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None
    assert result.failure.kind is FailureKind.UNKNOWN_STATE
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert result.failure.mutation_state is MutationState.UNKNOWN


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
