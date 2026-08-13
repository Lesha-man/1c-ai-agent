from __future__ import annotations

from typing import Any

from tools.onec import FailureKind, OperationResult, OperationStatus, Retryability

from .model import DiscoveryBudget, DiscoveryFailure


def record_operation_failure(
    failures: list[DiscoveryFailure],
    truncation: set[str],
    budget: DiscoveryBudget,
    subject: str,
    result: OperationResult[Any],
) -> tuple[DiscoveryFailure | None, bool]:
    failure = result.failure
    item = DiscoveryFailure.bounded(
        result.operation,
        subject,
        result.status,
        failure.kind if failure is not None else FailureKind.INTERNAL,
        failure.retryability if failure is not None else Retryability.UNKNOWN,
        failure.message if failure is not None else "missing structured failure evidence",
    )
    recorded: DiscoveryFailure | None = None
    if len(failures) < budget.max_failures:
        failures.append(item)
        recorded = item
    else:
        truncation.add("failure-budget")
    cancelled = (
        result.status is OperationStatus.CANCELLED
        or item.kind is FailureKind.CANCELLED
    )
    return recorded, cancelled


def failure_question(operation: str, subject: str, item: DiscoveryFailure | None) -> str:
    if item is None:
        return f"{operation} failed for {subject}: failure budget exhausted"
    return f"{operation} {item.status.value} for {subject}: {item.kind.value}: {item.message}"
