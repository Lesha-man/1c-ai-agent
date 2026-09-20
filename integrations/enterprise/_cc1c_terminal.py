from __future__ import annotations

from time import perf_counter

from tools.onec import Diagnostic, MutationState

from ._cc1c_process import TreeProcessOutcome
from ._types import EnterpriseBackendResult, EnterpriseOutcome

_DIAGNOSTIC_LOG_OUTCOMES = frozenset(
    {
        EnterpriseOutcome.BROWSER_ERROR,
        EnterpriseOutcome.PROTOCOL_ERROR,
    }
)


def process_diagnostics(
    process: TreeProcessOutcome,
    summary: str,
) -> tuple[Diagnostic, ...]:
    status = Diagnostic.bounded(
        "enterprise.process-status",
        (
            f"started={str(process.started).lower()} "
            f"exit_code={process.exit_code if process.exit_code is not None else 'none'} "
            f"timed_out={str(process.timed_out).lower()} "
            f"cancelled={str(process.cancelled).lower()} "
            f"termination_confirmed={str(process.termination_confirmed).lower()} "
            f"stdout_present={str(bool(process.stdout)).lower()} "
            f"stderr_present={str(bool(process.stderr)).lower()}"
        ),
    )
    parts: list[str] = []
    if process.stdout:
        parts.append(f"stdout:\n{process.stdout}")
    if process.stderr:
        parts.append(f"stderr:\n{process.stderr}")
    if not parts:
        return (status,)
    return (
        status,
        Diagnostic.bounded(
            "enterprise.process-output",
            summary,
            "\n".join(parts),
        ),
    )


def process_terminal(
    outcome: EnterpriseOutcome,
    started: float,
    summary: str,
    process: TreeProcessOutcome,
    *,
    execution_started: bool = False,
    mutation_state: MutationState = MutationState.NOT_MUTATED,
) -> EnterpriseBackendResult:
    if process.started and not process.termination_confirmed:
        summary = f"{summary}; owned process termination could not be confirmed"
    diagnostics = process_diagnostics(process, summary)
    if outcome in _DIAGNOSTIC_LOG_OUTCOMES:
        _print_process_diagnostics(outcome, diagnostics)
    return EnterpriseBackendResult(
        outcome=outcome,
        duration_seconds=max(0.0, perf_counter() - started),
        summary=summary,
        diagnostics=diagnostics,
        mutation_state=mutation_state,
        execution_started=execution_started,
        cleanup_confirmed=process.termination_confirmed,
    )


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
