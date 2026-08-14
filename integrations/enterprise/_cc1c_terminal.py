from __future__ import annotations

from time import perf_counter

from tools.onec import Diagnostic, MutationState

from ._cc1c_process import TreeProcessOutcome
from ._types import EnterpriseBackendResult, EnterpriseOutcome


def process_diagnostics(
    process: TreeProcessOutcome,
    summary: str,
) -> tuple[Diagnostic, ...]:
    parts: list[str] = []
    if process.stdout:
        parts.append(f"stdout:\n{process.stdout}")
    if process.stderr:
        parts.append(f"stderr:\n{process.stderr}")
    if not parts:
        return ()
    return (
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
) -> EnterpriseBackendResult:
    if process.started and not process.termination_confirmed:
        summary = f"{summary}; owned process termination could not be confirmed"
    return EnterpriseBackendResult(
        outcome=outcome,
        duration_seconds=max(0.0, perf_counter() - started),
        summary=summary,
        diagnostics=process_diagnostics(process, summary),
        mutation_state=MutationState.NOT_MUTATED,
        execution_started=execution_started,
        cleanup_confirmed=process.termination_confirmed,
    )
