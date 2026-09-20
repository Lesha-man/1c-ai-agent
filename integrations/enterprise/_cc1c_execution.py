from __future__ import annotations

from tools.onec import MutationState

from ._cc1c_evidence import result_with_evidence
from ._cc1c_process import TreeProcessOutcome
from ._cc1c_protocol import _parse_web_test_output
from ._cc1c_source import Cc1cWebTestSettings
from ._cc1c_terminal import _print_process_diagnostics, process_diagnostics, process_terminal
from ._types import EnterpriseBackendResult, EnterpriseOutcome
from .scenario import AcceptanceMutationMode, AcceptanceScenario

_MAX_RUNTIME_ERROR_CHARS = 512


def normalize_web_execution(
    settings: Cc1cWebTestSettings,
    scenario: AcceptanceScenario,
    started: float,
    execution: TreeProcessOutcome,
) -> EnterpriseBackendResult:
    terminal = _process_failure(started, execution, scenario)
    if terminal is not None:
        return terminal
    protocol_stdout = _complete_protocol_stdout(execution)
    parsed = None if protocol_stdout is None else _parse_web_test_output(protocol_stdout)
    if parsed is None:
        return _protocol_or_browser_failure(settings, scenario, started, execution)
    steps, outer_ok, outer_error = parsed
    if steps and not steps[-1].passed:
        outcome = (
            EnterpriseOutcome.ASSERTION_FAILED
            if outer_error.startswith("ONEC_AI_ASSERTION:")
            else EnterpriseOutcome.APPLICATION_ERROR
        )
        return result_with_evidence(
            settings,
            scenario,
            outcome,
            started,
            _with_outer_error(steps[-1].summary, outer_error),
            steps,
            execution_started=True,
        )
    if not outer_ok or execution.exit_code != 0:
        summary = _with_outer_error(
            "1C web client reported an application/runtime error",
            outer_error,
        )
        return result_with_evidence(
            settings,
            scenario,
            EnterpriseOutcome.APPLICATION_ERROR,
            started,
            summary,
            steps,
            execution_started=True,
            diagnostics=process_diagnostics(execution, summary),
        )
    return result_with_evidence(
        settings,
        scenario,
        EnterpriseOutcome.PASSED,
        started,
        "Enterprise acceptance scenario passed",
        steps,
        execution_started=True,
    )


def _interrupted_mutation_state(
    scenario: AcceptanceScenario,
    execution: TreeProcessOutcome,
) -> MutationState:
    if execution.started and scenario.mutation_mode is AcceptanceMutationMode.MAY_COMMIT:
        return MutationState.UNKNOWN
    return MutationState.NOT_MUTATED


def _with_outer_error(summary: str, outer_error: str) -> str:
    detail = " ".join(outer_error.split())
    if not detail or detail.startswith("ONEC_AI_ASSERTION:"):
        return summary
    if len(detail) > _MAX_RUNTIME_ERROR_CHARS:
        detail = detail[: _MAX_RUNTIME_ERROR_CHARS - 1] + "…"
    return f"{summary}; runtime: {detail}"


def _complete_protocol_stdout(execution: TreeProcessOutcome) -> str | None:
    if execution.stdout_complete_truncated:
        return None
    if execution.stdout_complete is not None:
        return execution.stdout_complete
    return execution.stdout


def _process_failure(
    started: float,
    execution: TreeProcessOutcome,
    scenario: AcceptanceScenario,
) -> EnterpriseBackendResult | None:
    if execution.cancelled:
        return process_terminal(
            EnterpriseOutcome.CANCELLED,
            started,
            "Enterprise web-test cancelled",
            execution,
            execution_started=execution.started,
            mutation_state=_interrupted_mutation_state(scenario, execution),
        )
    if execution.timed_out:
        return process_terminal(
            EnterpriseOutcome.TIMEOUT,
            started,
            "Enterprise web-test timed out",
            execution,
            execution_started=execution.started,
            mutation_state=_interrupted_mutation_state(scenario, execution),
        )
    if not execution.started:
        return process_terminal(
            EnterpriseOutcome.BROWSER_ERROR,
            started,
            "Enterprise web-test process could not start",
            execution,
        )
    return None


def _protocol_or_browser_failure(
    settings: Cc1cWebTestSettings,
    scenario: AcceptanceScenario,
    started: float,
    execution: TreeProcessOutcome,
) -> EnterpriseBackendResult:
    outcome = (
        EnterpriseOutcome.BROWSER_ERROR
        if execution.exit_code not in {0, None} and not execution.stdout.strip()
        else EnterpriseOutcome.PROTOCOL_ERROR
    )
    summary = (
        "Enterprise web client/browser connection failed"
        if outcome is EnterpriseOutcome.BROWSER_ERROR
        else "pinned web-test returned malformed structured output"
    )
    diagnostics = process_diagnostics(execution, summary)
    _print_process_diagnostics(outcome, diagnostics)
    return result_with_evidence(
        settings,
        scenario,
        outcome,
        started,
        summary,
        (),
        execution_started=True,
        diagnostics=diagnostics,
    )
