from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from integrations.enterprise import (
    AcceptanceMutationMode,
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
    EnterpriseAcceptanceAdapter,
)
from integrations.enterprise import _cc1c_execution as execution_module
import integrations.enterprise.cc1c_web as web_module
from integrations.enterprise._cc1c_process import TreeProcessOutcome
from integrations.enterprise._cc1c_source import Cc1cWebTestSettings
from integrations.enterprise._cc1c_terminal import process_terminal
from integrations.enterprise._types import EnterpriseBackendResult, EnterpriseOutcome
from tools.onec import Diagnostic, FailureKind, MutationState, OperationControls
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


def test_protocol_browser_failure_logs_raw_process_output(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fake_result_with_evidence(*args: object, **kwargs: object) -> EnterpriseBackendResult:
        outcome = cast(EnterpriseOutcome, args[2])
        diagnostics = cast(tuple[Diagnostic, ...], kwargs["diagnostics"])
        return EnterpriseBackendResult(
            outcome=outcome,
            duration_seconds=0.0,
            summary=cast(str, args[4]),
            diagnostics=diagnostics,
            execution_started=True,
        )

    monkeypatch.setattr(execution_module, "result_with_evidence", fake_result_with_evidence)
    result = execution_module._protocol_or_browser_failure(
        cast(Cc1cWebTestSettings, object()),
        cast(AcceptanceScenario, object()),
        0.0,
        TreeProcessOutcome(
            started=True,
            exit_code=1,
            stderr="Error: net::ERR_CONNECTION_REFUSED",
        ),
    )

    output = capsys.readouterr().out
    assert result.outcome is EnterpriseOutcome.BROWSER_ERROR
    assert "outcome=browser-error code=enterprise.process-output" in output
    assert "Enterprise process diagnostic raw begin" in output
    assert "Error: net::ERR_CONNECTION_REFUSED" in output
    assert "Enterprise process diagnostic raw end" in output


@pytest.mark.parametrize(("timed_out", "cancelled"), ((True, False), (False, True)))
def test_started_mutating_web_interruption_reports_unknown_state(
    timed_out: bool,
    cancelled: bool,
) -> None:
    scenario = AcceptanceScenario(
        scenario_id=ScenarioId("fixture.mutating-interruption"),
        name="Potentially mutating browser command",
        steps=(AcceptanceStep("run", AcceptanceStepKind.OPEN_COMMAND, "Пересчитать"),),
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )

    result = execution_module._process_failure(
        0.0,
        TreeProcessOutcome(
            started=True,
            exit_code=None,
            timed_out=timed_out,
            cancelled=cancelled,
            termination_confirmed=True,
        ),
        scenario,
    )

    assert result is not None
    assert result.mutation_state is MutationState.UNKNOWN
    assert result.execution_started


def test_unstarted_mutating_web_interruption_remains_known_non_mutating() -> None:
    scenario = AcceptanceScenario(
        scenario_id=ScenarioId("fixture.prestart-interruption"),
        name="Command did not start",
        steps=(AcceptanceStep("run", AcceptanceStepKind.OPEN_COMMAND, "Пересчитать"),),
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )

    result = execution_module._process_failure(
        0.0,
        TreeProcessOutcome(
            started=False,
            exit_code=None,
            timed_out=True,
            termination_confirmed=True,
        ),
        scenario,
    )

    assert result is not None
    assert result.mutation_state is MutationState.NOT_MUTATED
    assert not result.execution_started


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


def test_post_execution_normalization_failure_preserves_mutation_ambiguity() -> None:
    mutating = AcceptanceScenario(
        scenario_id=ScenarioId("fixture.normalization-mutation"),
        name="Create form may mutate before evidence normalization",
        steps=(
            AcceptanceStep(
                "open",
                AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM,
                "Catalog.GoldenItem",
            ),
        ),
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )

    result = web_module._normalization_error_result(
        mutating,
        0.0,
        execution_started=True,
    )

    assert result.outcome is EnterpriseOutcome.PROTOCOL_ERROR
    assert result.execution_started
    assert result.mutation_state is MutationState.UNKNOWN


def test_pre_execution_normalization_failure_remains_known_non_mutating() -> None:
    read_only = AcceptanceScenario(
        scenario_id=ScenarioId("fixture.normalization-prestart"),
        name="Compilation failed before browser execution",
        steps=(AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
    )

    result = web_module._normalization_error_result(
        read_only,
        0.0,
        execution_started=False,
    )

    assert not result.execution_started
    assert result.mutation_state is MutationState.NOT_MUTATED
