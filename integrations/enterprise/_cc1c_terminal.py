from __future__ import annotations

from tools.onec import Diagnostic, OperationControls

from ._cc1c_process import TreeProcessOutcome
from ._types import EnterpriseBackendResult, EnterpriseOutcome

_DIAGNOSTIC_LOG_OUTCOMES = frozenset(
    {
        EnterpriseOutcome.BROWSER_ERROR,
        EnterpriseOutcome.PROTOCOL_ERROR,
    }
)


def process_terminal(
    *,
    outcome: EnterpriseOutcome,
    summary: str,
    execution: TreeProcessOutcome,
    controls: OperationControls,
    cleanup_confirmed: bool,
) -> EnterpriseBackendResult:
    if outcome not in {
        EnterpriseOutcome.TIMEOUT,
        EnterpriseOutcome.CANCELLED,
        EnterpriseOutcome.BROWSER_ERROR,
        EnterpriseOutcome.PROTOCOL_ERROR,
    }:
        raise ValueError("unsupported process terminal outcome")
    steps = ("scenario submitted",) if execution.started else ()
    diagnostics = process_diagnostics(execution)
    if outcome in _DIAGNOSTIC_LOG_OUTCOMES:
        _print_process_diagnostics(outcome, diagnostics)
    return EnterpriseBackendResult(
        outcome,
        0.0,
        summary,
        steps=steps,
        mutation_state=controls.mutation_state,
        execution_started=execution.started,
        cleanup_confirmed=cleanup_confirmed,
        diagnostics=diagnostics,
    )


def process_diagnostics(
    execution: TreeProcessOutcome,
) -> tuple[Diagnostic, ...]:
    status = (
        f"started={str(execution.started).lower()}; "
        f"exit_code={execution.exit_code}; "
        f"timed_out={str(execution.timed_out).lower()}; "
        f"cancelled={str(execution.cancelled).lower()}; "
        f"termination_confirmed={str(execution.termination_confirmed).lower()}; "
        f"stdout_present={str(bool(execution.stdout)).lower()}; "
        f"stderr_present={str(bool(execution.stderr)).lower()}"
    )
    output = f"stdout:\n{execution.stdout}\n\nstderr:\n{execution.stderr}".strip()
    diagnostics = [Diagnostic.bounded("enterprise.process-status", status)]
    if execution.stdout or execution.stderr:
        diagnostics.append(Diagnostic.bounded("enterprise.process-output", output))
    return tuple(diagnostics)


def _print_process_diagnostics(
    outcome: EnterpriseOutcome,
    diagnostics: tuple[Diagnostic, ...],
) -> None:
    for diagnostic in diagnostics:
        print(
            "Enterprise process diagnostic: "
            f"outcome={outcome.value} code={diagnostic.code} "
            f"truncated={str(diagnostic.truncated).lower()}",
            flush=True,
        )
        if diagnostic.raw_excerpt:
            print(
                "Enterprise process diagnostic raw begin: "
                f"code={diagnostic.code}\n"
                f"{diagnostic.raw_excerpt}\n"
                "Enterprise process diagnostic raw end: "
                f"code={diagnostic.code}",
                flush=True,
            )


__all__ = ["process_diagnostics", "process_terminal"]
