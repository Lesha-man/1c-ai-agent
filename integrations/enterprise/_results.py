from __future__ import annotations

from tools.onec import (
    CapabilityName,
    Diagnostic,
    EvidenceRef,
    FailureKind,
    MutationState,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceKind,
    ResourceRef,
    Retryability,
    TestObservation,
    TestScenarioId,
)

from ._types import EnterpriseBackendResult
from .scenario import AcceptanceMutationMode, AcceptanceScenario


def scenario_scope(scenario: TestScenarioId) -> OperationScope:
    return OperationScope.partial((ResourceRef(ResourceKind.TEST_SCENARIO, scenario.value),))


def effective_controls(controls: OperationControls, scenario_timeout: float) -> OperationControls:
    timeout = scenario_timeout
    if controls.timeout_seconds is not None:
        timeout = min(timeout, controls.timeout_seconds)
    return OperationControls(
        timeout_seconds=timeout,
        deadline=controls.deadline,
        cancellation=controls.cancellation,
    )


def unknown_if_needed(
    scenario: AcceptanceScenario, result: EnterpriseBackendResult
) -> MutationState:
    if (
        scenario.mutation_mode is AcceptanceMutationMode.MAY_COMMIT
        and result.execution_started
        and result.mutation_state is not MutationState.NOT_MUTATED
    ):
        return MutationState.UNKNOWN
    return result.mutation_state


def failure(
    scope: OperationScope,
    kind: FailureKind,
    retryability: Retryability,
    mutation_state: MutationState,
    message: str,
    *,
    duration: float = 0.0,
    value: TestObservation | None = None,
    evidence: tuple[EvidenceRef, ...] = (),
    diagnostics: tuple[Diagnostic, ...] = (),
) -> OperationResult[TestObservation]:
    return OperationResult(
        operation=CapabilityName.RUN_TEST,
        status=OperationStatus.FAILED,
        duration_seconds=duration,
        scope=scope,
        value=value,
        evidence=evidence,
        diagnostics=diagnostics,
        failure=OperationFailure(
            kind=kind,
            message=message,
            retryability=retryability,
            mutation_state=mutation_state,
        ),
    )


def cancelled(
    scope: OperationScope,
    duration: float,
    message: str,
    *,
    value: TestObservation | None = None,
    evidence: tuple[EvidenceRef, ...] = (),
    diagnostics: tuple[Diagnostic, ...] = (),
) -> OperationResult[TestObservation]:
    return OperationResult(
        operation=CapabilityName.RUN_TEST,
        status=OperationStatus.CANCELLED,
        duration_seconds=duration,
        scope=scope,
        value=value,
        evidence=evidence,
        diagnostics=diagnostics,
        failure=OperationFailure(
            kind=FailureKind.CANCELLED,
            message=message,
            retryability=Retryability.NEVER,
            mutation_state=MutationState.NOT_MUTATED,
        ),
    )


def unknown(
    scope: OperationScope,
    duration: float,
    message: str,
    *,
    value: TestObservation | None = None,
    evidence: tuple[EvidenceRef, ...] = (),
    diagnostics: tuple[Diagnostic, ...] = (),
) -> OperationResult[TestObservation]:
    return OperationResult(
        operation=CapabilityName.RUN_TEST,
        status=OperationStatus.UNKNOWN,
        duration_seconds=duration,
        scope=scope,
        value=value,
        evidence=evidence,
        diagnostics=diagnostics,
        failure=OperationFailure(
            kind=FailureKind.UNKNOWN_STATE,
            message=message,
            retryability=Retryability.AFTER_RECONCILIATION,
            mutation_state=MutationState.UNKNOWN,
        ),
    )
