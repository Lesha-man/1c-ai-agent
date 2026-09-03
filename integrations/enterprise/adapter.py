from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from time import perf_counter
from typing import cast

from tools.onec import (
    DEFAULT_CONTROLS,
    MAX_DIAGNOSTICS,
    CapabilityName,
    Diagnostic,
    FailureKind,
    MutationState,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    Retryability,
    TestObservation,
    TestScenarioId,
)

from ._results import (
    cancelled,
    effective_controls,
    failure,
    scenario_scope,
    unknown,
    unknown_if_needed,
)
from ._surface import EnterpriseSurface
from ._types import EnterpriseBackend, EnterpriseBackendResult, EnterpriseOutcome
from ._validation import validate_backend_result, validate_evidence
from .form_scenarios import resolve_managed_form_scenario
from .scenario import AcceptanceScenario, scenario_registry

ScenarioResolver = Callable[[TestScenarioId], AcceptanceScenario | None]


class EnterpriseAcceptanceAdapter(EnterpriseSurface):
    """Expose versioned Enterprise acceptance scenarios through OneCTools.run_test."""

    def __init__(
        self,
        scenarios: tuple[AcceptanceScenario, ...],
        backend: EnterpriseBackend,
        *,
        evidence_root: Path,
        scenario_resolver: ScenarioResolver | None = None,
    ) -> None:
        self._scenarios = scenario_registry(scenarios)
        self._scenario_resolver = scenario_resolver or resolve_managed_form_scenario
        self._backend = backend
        self._evidence_root = Path(os.path.abspath(evidence_root))
        self._closed = False

    async def prepare_runtime(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> EnterpriseBackendResult | None:
        """Prepare optional run-owned Enterprise dependencies outside scenario timing."""

        if not isinstance(controls, OperationControls):
            raise TypeError("Enterprise runtime preparation controls must be OperationControls")
        if self._closed:
            return EnterpriseBackendResult(
                EnterpriseOutcome.UNAVAILABLE,
                0.0,
                "Enterprise acceptance adapter is closed",
            )
        unavailable = self._backend.availability_reason()
        if unavailable is not None:
            return EnterpriseBackendResult(EnterpriseOutcome.UNAVAILABLE, 0.0, unavailable)
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return EnterpriseBackendResult(
                EnterpriseOutcome.CANCELLED,
                0.0,
                "Enterprise runtime preparation cancelled before execution",
            )
        prepare = getattr(self._backend, "prepare_runtime", None)
        if not callable(prepare):
            return None
        result = await prepare(controls)
        if result is not None and not isinstance(result, EnterpriseBackendResult):
            raise TypeError("Enterprise runtime preparation returned an invalid result")
        return result

    async def run_test(
        self,
        scenario: TestScenarioId,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TestObservation]:
        if not isinstance(scenario, TestScenarioId):
            raise TypeError("run_test scenario must be TestScenarioId")
        if not isinstance(controls, OperationControls):
            raise TypeError("run_test controls must be OperationControls")
        scope = scenario_scope(scenario)
        selected = self._scenarios.get(scenario.value)
        if selected is None:
            selected = self._scenario_resolver(scenario)
        if selected is None or selected.scenario_id != scenario:
            return failure(
                scope,
                FailureKind.INVALID_INPUT,
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
                "unknown Enterprise acceptance scenario",
            )
        if self._closed:
            return cast(
                OperationResult[TestObservation],
                self._unavailable(
                    CapabilityName.RUN_TEST, scope=scope, message="adapter is closed"
                ),
            )
        unavailable = self._backend.availability_reason()
        if unavailable is not None:
            return cast(
                OperationResult[TestObservation],
                self._unavailable(CapabilityName.RUN_TEST, scope=scope, message=unavailable),
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return cancelled(scope, 0.0, "Enterprise acceptance cancelled before execution")

        started = perf_counter()
        preparation = await self.prepare_runtime(controls)
        preparation_seconds = max(0.0, perf_counter() - started)
        if preparation is not None:
            result = preparation
        else:
            remaining_controls = _remaining_controls(controls, preparation_seconds)
            if remaining_controls is None:
                result = EnterpriseBackendResult(
                    EnterpriseOutcome.TIMEOUT,
                    preparation_seconds,
                    "Enterprise runtime preparation exhausted the operation time bound",
                )
            else:
                scenario_result = await self._backend.run(
                    selected,
                    effective_controls(remaining_controls, selected.timeout_seconds),
                )
                result = replace(
                    scenario_result,
                    duration_seconds=preparation_seconds + scenario_result.duration_seconds,
                )
        invalid = validate_backend_result(selected, result)
        if invalid is not None:
            return self._invalid_backend_result(selected, result, scope, invalid)
        try:
            evidence = tuple(
                validate_evidence(self._evidence_root, item) for item in result.evidence
            )
        except (OSError, ValueError):
            return self._invalid_backend_result(
                selected,
                result,
                scope,
                "Enterprise evidence validation failed",
            )

        reserved = 2 if not result.cleanup_confirmed else 1
        diagnostics_items = [
            Diagnostic.bounded(f"enterprise.{result.outcome.value}", result.summary),
            *result.diagnostics[: max(0, MAX_DIAGNOSTICS - reserved)],
        ]
        if not result.cleanup_confirmed:
            diagnostics_items.append(
                Diagnostic.bounded(
                    "enterprise.cleanup-unconfirmed",
                    "Enterprise resource cleanup could not be fully confirmed",
                )
            )
        diagnostics = tuple(diagnostics_items)
        if result.outcome is EnterpriseOutcome.PASSED:
            if not result.cleanup_confirmed:
                state = unknown_if_needed(selected, result)
                if state is MutationState.UNKNOWN:
                    return unknown(
                        scope,
                        result.duration_seconds,
                        "Enterprise acceptance passed but resource cleanup is unconfirmed",
                        evidence=evidence,
                        diagnostics=diagnostics,
                    )
                return failure(
                    scope,
                    FailureKind.INTERNAL,
                    Retryability.NEVER,
                    state,
                    "Enterprise acceptance passed but resource cleanup is unconfirmed",
                    duration=result.duration_seconds,
                    evidence=evidence,
                    diagnostics=diagnostics,
                )
            return OperationResult(
                operation=CapabilityName.RUN_TEST,
                status=OperationStatus.SUCCEEDED,
                duration_seconds=result.duration_seconds,
                scope=scope,
                value=TestObservation(scenario=scenario, passed=True, summary=result.summary),
                evidence=evidence,
                diagnostics=diagnostics,
            )
        state = unknown_if_needed(selected, result)
        if state is MutationState.UNKNOWN:
            return unknown(
                scope,
                result.duration_seconds,
                result.summary,
                evidence=evidence,
                diagnostics=diagnostics,
            )
        if result.outcome is EnterpriseOutcome.CANCELLED:
            return cancelled(
                scope,
                result.duration_seconds,
                result.summary,
                evidence=evidence,
                diagnostics=diagnostics,
            )
        if result.outcome is EnterpriseOutcome.UNAVAILABLE:
            return cast(
                OperationResult[TestObservation],
                self._unavailable(
                    CapabilityName.RUN_TEST,
                    scope=scope,
                    message=result.summary,
                    duration=result.duration_seconds,
                ),
            )
        retryability = Retryability.SAFE if result.cleanup_confirmed else Retryability.NEVER
        if result.outcome is EnterpriseOutcome.TIMEOUT:
            return failure(
                scope,
                FailureKind.TIMEOUT,
                retryability,
                state,
                result.summary,
                duration=result.duration_seconds,
                evidence=evidence,
                diagnostics=diagnostics,
            )
        if result.outcome in {EnterpriseOutcome.BROWSER_ERROR, EnterpriseOutcome.PUBLICATION_ERROR}:
            return failure(
                scope,
                FailureKind.TOOL_STARTUP,
                retryability,
                state,
                result.summary,
                duration=result.duration_seconds,
                evidence=evidence,
                diagnostics=diagnostics,
            )
        kind = (
            FailureKind.ACCEPTANCE_TEST
            if result.outcome
            in {EnterpriseOutcome.ASSERTION_FAILED, EnterpriseOutcome.APPLICATION_ERROR}
            else FailureKind.INTERNAL
        )
        return failure(
            scope,
            kind,
            Retryability.NEVER,
            state,
            result.summary,
            duration=result.duration_seconds,
            evidence=evidence,
            diagnostics=diagnostics,
        )

    async def close(self) -> None:
        if self._closed:
            return
        await self._backend.close()
        self._closed = True

    def _invalid_backend_result(
        self,
        scenario: AcceptanceScenario,
        result: EnterpriseBackendResult,
        scope: OperationScope,
        message: str,
    ) -> OperationResult[TestObservation]:
        diagnostics = result.diagnostics[:MAX_DIAGNOSTICS]
        state = unknown_if_needed(scenario, result)
        if state is MutationState.UNKNOWN:
            return unknown(
                scope,
                result.duration_seconds,
                message,
                diagnostics=diagnostics,
            )
        return failure(
            scope,
            FailureKind.INTERNAL,
            Retryability.NEVER,
            state,
            message,
            duration=result.duration_seconds,
            diagnostics=diagnostics,
        )


def _remaining_controls(
    controls: OperationControls,
    elapsed_seconds: float,
) -> OperationControls | None:
    if controls.timeout_seconds is None:
        return controls
    remaining = controls.timeout_seconds - max(0.0, elapsed_seconds)
    if remaining <= 0:
        return None
    return OperationControls(
        timeout_seconds=remaining,
        deadline=controls.deadline,
        cancellation=controls.cancellation,
    )
