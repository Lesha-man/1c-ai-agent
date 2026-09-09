from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, cast

from tools.acceptance import AcceptanceScenario, AcceptanceTools
from tools.forms import managed_form_test_scenario_id
from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityName,
    FailureKind,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceKind,
    ResourceRef,
    TestObservation,
    TestScenarioId,
)
from tools.onec import MutationState as ToolMutationState

from ._executor_validate import validate_plan_identity
from ._planner_types import Plan, VerificationStep
from .form_intent import validate_form_plan
from .planned_acceptance import PlannedEnterpriseVerification
from .state import (
    MAX_EVIDENCE_SUMMARY_CHARS,
    MAX_TOOL_DIAGNOSTIC_CHARS,
    AttemptStatus,
    CriterionResult,
    CriterionVerification,
    EvidenceKind,
    EvidenceRef,
    MutationState,
    TaskState,
    TaskStateError,
    TaskStatus,
    ToolOutcome,
    ToolOutcomeStatus,
    VerificationKind,
)

_MAX_SUMMARY = 1800
_UNKNOWN_ENTERPRISE_SCENARIO = "unknown Enterprise acceptance scenario"
_NON_MUTATING_FAILURES = frozenset(
    {
        FailureKind.INVALID_INPUT,
        FailureKind.CAPABILITY_UNAVAILABLE,
        FailureKind.SOURCE_VALIDATION,
        FailureKind.PLATFORM_STARTUP,
        FailureKind.TOOL_STARTUP,
    }
)


class VerificationOutcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    BLOCKED = "blocked"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class VerificationAssertion:
    """Application-owned deterministic assertion bound to one execution attempt."""

    attempt_id: str
    passed: bool
    summary: str
    evidence_ref: str
    authoritative: bool = True

    def __post_init__(self) -> None:
        if not self.attempt_id.strip():
            raise ValueError("verification assertion attempt_id must not be empty")
        if not self.summary.strip():
            raise ValueError("verification assertion summary must not be empty")
        if not self.evidence_ref.strip():
            raise ValueError("verification assertion evidence_ref must not be empty")
        if self.passed and not self.authoritative:
            raise ValueError("passing verification assertion must be authoritative")


@dataclass(frozen=True, slots=True)
class CriterionVerificationResult:
    criterion_id: str
    criterion_revision: int
    outcome: VerificationOutcome
    evidence_ids: tuple[str, ...]
    diagnostic: str


@dataclass(frozen=True, slots=True)
class VerificationReport:
    state: TaskState
    results: tuple[CriterionVerificationResult, ...]
    completed: bool
    failure_signature: str

    @property
    def all_required_passed(self) -> bool:
        return bool(self.results) and all(
            item.outcome is VerificationOutcome.PASSED for item in self.results
        )


class AcceptanceVerifier:
    """Canonical acceptance verifier over repository-owned semantic capabilities."""

    def __init__(self, tools: OneCTools) -> None:
        self._tools = tools

    async def verify(
        self,
        state: TaskState,
        plan: Plan,
        *,
        now: str,
        assertions: Mapping[str, VerificationAssertion] | None = None,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> VerificationReport:
        if state.status is not TaskStatus.VERIFYING:
            raise TaskStateError("acceptance verification requires verifying TaskState")
        validate_plan_identity(state, plan)
        if not state.attempts:
            raise TaskStateError("acceptance verification requires an attempt")
        assertions = assertions or {}
        form_intent = validate_form_plan(plan)
        enterprise_scenario = (
            None if form_intent is None else managed_form_test_scenario_id(form_intent.request)
        )

        by_criterion: dict[str, list[VerificationStep]] = {}
        for step in plan.verification_steps:
            for criterion_id in step.criterion_ids:
                by_criterion.setdefault(criterion_id, []).append(step)

        working = state
        results: list[CriterionVerificationResult] = []
        step_cache: dict[str, CriterionVerificationResult] = {}
        for criterion in tuple(working.acceptance_criteria):
            if not criterion.required:
                continue
            steps = tuple(by_criterion.get(criterion.criterion_id, ()))
            if not steps:
                missing, working = self._record_acceptance(
                    working,
                    verification_id=f"missing-{criterion.criterion_id}",
                    verification_kind=criterion.verification_kind,
                    criterion_id=criterion.criterion_id,
                    criterion_revision=criterion.revision,
                    now=now,
                    outcome=VerificationOutcome.UNSUPPORTED,
                    diagnostic="required criterion has no matching verification step",
                    authoritative=False,
                    artifact_ref=None,
                )
                combined = missing
            else:
                step_results: list[CriterionVerificationResult] = []
                for step in steps:
                    cached = step_cache.get(step.verification_id)
                    if cached is None:
                        step_result, working = await self._verify_step(
                            working,
                            step,
                            criterion_id=criterion.criterion_id,
                            criterion_revision=criterion.revision,
                            now=now,
                            assertion=assertions.get(step.verification_id),
                            enterprise_scenario=enterprise_scenario,
                            controls=controls,
                        )
                        step_cache[step.verification_id] = step_result
                    else:
                        cached_evidence = next(
                            (
                                item
                                for item in working.evidence
                                if item.evidence_id in cached.evidence_ids
                            ),
                            None,
                        )
                        step_result, working = self._record_acceptance(
                            working,
                            verification_id=step.verification_id,
                            verification_kind=step.kind,
                            criterion_id=criterion.criterion_id,
                            criterion_revision=criterion.revision,
                            now=now,
                            outcome=cached.outcome,
                            diagnostic=cached.diagnostic,
                            authoritative=(
                                cached_evidence.authoritative
                                if cached_evidence is not None
                                else False
                            ),
                            artifact_ref=(
                                cached_evidence.artifact_ref
                                if cached_evidence is not None
                                else None
                            ),
                            observation_summary=(
                                cached_evidence.observation_summary
                                if cached_evidence is not None
                                else None
                            ),
                        )
                    step_results.append(step_result)
                combined = _combine(
                    criterion.criterion_id,
                    criterion.revision,
                    step_results,
                )
            working = _set_criterion(working, combined, now=now)
            results.append(combined)

        signature = failure_signature(tuple(results))
        working = _finalize_attempt_verification(
            working,
            tuple(results),
            signature=signature,
            now=now,
        )
        completed = False
        if results and all(item.outcome is VerificationOutcome.PASSED for item in results):
            try:
                working = working.transition(TaskStatus.COMPLETED, updated_at=now)
                completed = True
            except TaskStateError:
                completed = False
        return VerificationReport(working, tuple(results), completed, signature)

    async def _verify_step(
        self,
        state: TaskState,
        step: VerificationStep,
        *,
        criterion_id: str,
        criterion_revision: int,
        now: str,
        assertion: VerificationAssertion | None,
        enterprise_scenario: TestScenarioId | None,
        controls: OperationControls,
    ) -> tuple[CriterionVerificationResult, TaskState]:
        if step.kind in {VerificationKind.SOURCE, VerificationKind.STATIC}:
            current_attempt = state.attempts[-1].attempt_id
            if assertion is None:
                diagnostic = (
                    "source/static criterion has no deterministic application-owned assertion"
                )
            elif assertion.attempt_id != current_attempt:
                diagnostic = "source/static assertion belongs to a different attempt"
            else:
                outcome = (
                    VerificationOutcome.PASSED if assertion.passed else VerificationOutcome.FAILED
                )
                return self._record_acceptance(
                    state,
                    verification_id=step.verification_id,
                    verification_kind=step.kind,
                    criterion_id=criterion_id,
                    criterion_revision=criterion_revision,
                    now=now,
                    outcome=outcome,
                    diagnostic=assertion.summary,
                    authoritative=assertion.authoritative and assertion.passed,
                    artifact_ref=assertion.evidence_ref,
                )
            return self._record_acceptance(
                state,
                verification_id=step.verification_id,
                verification_kind=step.kind,
                criterion_id=criterion_id,
                criterion_revision=criterion_revision,
                now=now,
                outcome=VerificationOutcome.UNKNOWN,
                diagnostic=diagnostic,
                authoritative=False,
                artifact_ref=None,
            )

        if step.kind is VerificationKind.DATABASE:
            return self._verify_database(
                state,
                step,
                criterion_id=criterion_id,
                criterion_revision=criterion_revision,
                now=now,
            )

        if step.kind is VerificationKind.DESIGNER:
            if step.capability is not CapabilityName.CHECK_CONFIGURATION:
                return self._unsupported(state, step, criterion_id, criterion_revision, now)
            if not _capability_available(self._tools, CapabilityName.CHECK_CONFIGURATION):
                return self._unsupported(state, step, criterion_id, criterion_revision, now)
            designer_result = await self._tools.check_configuration(controls)
            return self._from_operation(
                state,
                step,
                criterion_id,
                criterion_revision,
                now,
                designer_result,
                expected=CapabilityName.CHECK_CONFIGURATION,
                expected_scope=OperationScope.full(),
            )

        if step.kind is VerificationKind.ENTERPRISE:
            if step.capability is not CapabilityName.RUN_TEST:
                return self._unsupported(state, step, criterion_id, criterion_revision, now)
            if not _capability_available(self._tools, CapabilityName.RUN_TEST):
                return self._unsupported(state, step, criterion_id, criterion_revision, now)
            planned = step.acceptance if isinstance(step, PlannedEnterpriseVerification) else None
            if planned is not None:
                if not isinstance(self._tools, AcceptanceTools):
                    return self._unsupported(state, step, criterion_id, criterion_revision, now)
                scenario = planned.scenario_id
                test_result = await cast(AcceptanceTools, self._tools).run_acceptance(
                    planned,
                    controls,
                )
            else:
                scenario = enterprise_scenario or TestScenarioId(step.verification_id)
                test_result = await self._tools.run_test(scenario, controls)
            expected_scope = OperationScope.partial(
                (ResourceRef(ResourceKind.TEST_SCENARIO, scenario.value),)
            )
            return self._from_operation(
                state,
                step,
                criterion_id,
                criterion_revision,
                now,
                test_result,
                expected=CapabilityName.RUN_TEST,
                expected_scope=expected_scope,
                expected_scenario=scenario,
                expected_acceptance=planned,
            )

        return self._unsupported(state, step, criterion_id, criterion_revision, now)

    def _verify_database(
        self,
        state: TaskState,
        step: VerificationStep,
        *,
        criterion_id: str,
        criterion_revision: int,
        now: str,
    ) -> tuple[CriterionVerificationResult, TaskState]:
        attempt = state.attempts[-1]
        outcomes = tuple(
            item
            for item in attempt.tool_outcomes
            if item.capability is CapabilityName.UPDATE_DATABASE
        )
        if not outcomes:
            return self._record_acceptance(
                state,
                verification_id=step.verification_id,
                verification_kind=step.kind,
                criterion_id=criterion_id,
                criterion_revision=criterion_revision,
                now=now,
                outcome=VerificationOutcome.BLOCKED,
                diagnostic=(
                    "database criterion lacks update_database evidence for the current attempt"
                ),
                authoritative=False,
                artifact_ref=None,
            )
        tool_outcome = outcomes[-1]
        mapped = {
            ToolOutcomeStatus.SUCCEEDED: VerificationOutcome.PASSED,
            ToolOutcomeStatus.FAILED: VerificationOutcome.FAILED,
            ToolOutcomeStatus.UNAVAILABLE: VerificationOutcome.UNSUPPORTED,
            ToolOutcomeStatus.CANCELLED: VerificationOutcome.CANCELLED,
            ToolOutcomeStatus.UNKNOWN: VerificationOutcome.UNKNOWN,
        }[tool_outcome.status]
        diagnostic = tool_outcome.diagnostic or f"update_database {tool_outcome.status.value}"
        artifact_ref = tool_outcome.evidence_ids[-1] if tool_outcome.evidence_ids else None
        return self._record_acceptance(
            state,
            verification_id=step.verification_id,
            verification_kind=step.kind,
            criterion_id=criterion_id,
            criterion_revision=criterion_revision,
            now=now,
            outcome=mapped,
            diagnostic=diagnostic,
            authoritative=mapped is VerificationOutcome.PASSED,
            artifact_ref=artifact_ref,
        )

    def _from_operation(
        self,
        state: TaskState,
        step: VerificationStep,
        criterion_id: str,
        criterion_revision: int,
        now: str,
        result: OperationResult[Any],
        *,
        expected: CapabilityName,
        expected_scope: OperationScope | None = None,
        expected_scenario: TestScenarioId | None = None,
        expected_acceptance: AcceptanceScenario | None = None,
    ) -> tuple[CriterionVerificationResult, TaskState]:
        if expected_scenario is not None:
            observation = result.value
            mismatch: str | None = None
            if result.status is OperationStatus.SUCCEEDED:
                mismatch = _test_observation_mismatch(
                    observation,
                    expected_scenario,
                    expected_acceptance,
                )
            elif isinstance(observation, TestObservation):
                mismatch = _partial_test_observation_mismatch(
                    observation,
                    expected_scenario,
                    expected_acceptance,
                )
            if mismatch is not None:
                return self._record_acceptance(
                    state,
                    verification_id=step.verification_id,
                    verification_kind=step.kind,
                    criterion_id=criterion_id,
                    criterion_revision=criterion_revision,
                    now=now,
                    outcome=VerificationOutcome.BLOCKED,
                    diagnostic=mismatch,
                    authoritative=False,
                    artifact_ref=None,
                )
        state = _record_verification_operation(
            state,
            verification_id=step.verification_id,
            result=result,
            now=now,
        )
        if result.operation is not expected:
            return self._record_acceptance(
                state,
                verification_id=step.verification_id,
                verification_kind=step.kind,
                criterion_id=criterion_id,
                criterion_revision=criterion_revision,
                now=now,
                outcome=VerificationOutcome.BLOCKED,
                diagnostic=(
                    f"semantic tool returned {result.operation.value} for expected {expected.value}"
                ),
                authoritative=False,
                artifact_ref=None,
            )
        if expected_scope is not None and result.scope != expected_scope:
            return self._record_acceptance(
                state,
                verification_id=step.verification_id,
                verification_kind=step.kind,
                criterion_id=criterion_id,
                criterion_revision=criterion_revision,
                now=now,
                outcome=VerificationOutcome.BLOCKED,
                diagnostic="semantic tool returned a scope different from the requested scope",
                authoritative=False,
                artifact_ref=None,
            )
        if expected is CapabilityName.RUN_TEST and _is_unknown_enterprise_scenario(result):
            return self._record_acceptance(
                state,
                verification_id=step.verification_id,
                verification_kind=step.kind,
                criterion_id=criterion_id,
                criterion_revision=criterion_revision,
                now=now,
                outcome=VerificationOutcome.UNSUPPORTED,
                diagnostic=_UNKNOWN_ENTERPRISE_SCENARIO,
                authoritative=False,
                artifact_ref=None,
            )
        mapped = {
            OperationStatus.SUCCEEDED: VerificationOutcome.PASSED,
            OperationStatus.FAILED: VerificationOutcome.FAILED,
            OperationStatus.UNAVAILABLE: VerificationOutcome.UNSUPPORTED,
            OperationStatus.CANCELLED: VerificationOutcome.CANCELLED,
            OperationStatus.UNKNOWN: VerificationOutcome.UNKNOWN,
        }[result.status]
        diagnostics = [item.message for item in result.diagnostics]
        if result.failure is not None:
            diagnostics.insert(0, result.failure.message)
        if isinstance(result.value, TestObservation):
            if result.value.summary and result.value.summary not in diagnostics:
                diagnostics.append(result.value.summary)
            diagnostics.extend(_test_step_diagnostics(result.value))
        if not diagnostics:
            diagnostics.append(f"{result.operation.value} {result.status.value}")
        artifact_ref = result.evidence[-1].location if result.evidence else None
        observation_summary = (
            _structured_observation_summary(result) if expected_acceptance is not None else None
        )
        return self._record_acceptance(
            state,
            verification_id=step.verification_id,
            verification_kind=step.kind,
            criterion_id=criterion_id,
            criterion_revision=criterion_revision,
            now=now,
            outcome=mapped,
            diagnostic=" | ".join(diagnostics),
            authoritative=mapped is VerificationOutcome.PASSED,
            artifact_ref=artifact_ref,
            observation_summary=observation_summary,
        )

    def _unsupported(
        self,
        state: TaskState,
        step: VerificationStep,
        criterion_id: str,
        criterion_revision: int,
        now: str,
    ) -> tuple[CriterionVerificationResult, TaskState]:
        return self._record_acceptance(
            state,
            verification_id=step.verification_id,
            verification_kind=step.kind,
            criterion_id=criterion_id,
            criterion_revision=criterion_revision,
            now=now,
            outcome=VerificationOutcome.UNSUPPORTED,
            diagnostic=(
                f"verification {step.verification_id} requires unavailable/unsupported capability"
            ),
            authoritative=False,
            artifact_ref=None,
        )

    def _record_acceptance(
        self,
        state: TaskState,
        *,
        verification_id: str,
        verification_kind: VerificationKind,
        criterion_id: str,
        criterion_revision: int,
        now: str,
        outcome: VerificationOutcome,
        diagnostic: str,
        authoritative: bool,
        artifact_ref: str | None,
        observation_summary: str | None = None,
    ) -> tuple[CriterionVerificationResult, TaskState]:
        round_index = _verification_round(state, verification_id)
        seed = (
            f"{state.attempts[-1].attempt_id}:{verification_id}:{round_index}:"
            f"{criterion_id}:{outcome.value}"
        )
        evidence_id = "acceptance:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]
        evidence = EvidenceRef(
            evidence_id=evidence_id,
            kind=EvidenceKind.ACCEPTANCE,
            source=f"agent.verifier.{verification_kind.value}",
            recorded_at=now,
            summary=diagnostic[:_MAX_SUMMARY],
            artifact_ref=artifact_ref,
            criterion_id=criterion_id,
            criterion_revision=criterion_revision,
            verification_kind=verification_kind,
            authoritative=authoritative,
            observation_summary=(
                None if observation_summary is None else observation_summary[:_MAX_SUMMARY]
            ),
        )
        if not any(item.evidence_id == evidence_id for item in state.evidence):
            state = state.add_evidence(evidence, updated_at=now)
        return (
            CriterionVerificationResult(
                criterion_id,
                criterion_revision,
                outcome,
                (evidence_id,),
                diagnostic[:_MAX_SUMMARY],
            ),
            state,
        )


def _test_observation_mismatch(
    value: object,
    expected_scenario: TestScenarioId,
    expected_acceptance: AcceptanceScenario | None,
) -> str | None:
    if (
        not isinstance(value, TestObservation)
        or value.scenario != expected_scenario
        or not value.passed
    ):
        return (
            "Enterprise verification returned a successful observation for "
            "a different scenario or without a passing result"
        )
    if expected_acceptance is None:
        return None
    expected_ids = tuple(step.step_id for step in expected_acceptance.steps)
    actual_ids = tuple(step.step_id for step in value.steps)
    if actual_ids != expected_ids:
        return "Enterprise verification observations do not match the planned acceptance steps"
    if not value.steps or not all(step.passed for step in value.steps):
        return "Enterprise verification reported success without all planned assertions passing"
    return None


def _partial_test_observation_mismatch(
    value: TestObservation,
    expected_scenario: TestScenarioId,
    expected_acceptance: AcceptanceScenario | None,
) -> str | None:
    if value.scenario != expected_scenario or value.passed:
        return (
            "Enterprise verification returned partial observations for "
            "a different scenario or with a passing result"
        )
    if expected_acceptance is None:
        return None
    expected_ids = tuple(step.step_id for step in expected_acceptance.steps)
    actual_ids = tuple(step.step_id for step in value.steps)
    if actual_ids != expected_ids[: len(actual_ids)]:
        return (
            "Enterprise verification partial observations are not an ordered prefix "
            "of the planned acceptance steps"
        )
    return None


def _test_step_diagnostics(observation: TestObservation) -> list[str]:
    rendered: list[str] = []
    for step in observation.steps:
        observed = "" if step.observed_value is None else f" observed={step.observed_value!r}"
        rendered.append(
            f"assertion[{step.step_id}] passed={step.passed} summary={step.summary!r}{observed}"
        )
    return rendered


def _structured_observation_summary(result: OperationResult[Any]) -> str | None:
    if isinstance(result.value, TestObservation) and result.value.steps:
        return " | ".join(_test_step_diagnostics(result.value))[:_MAX_SUMMARY]
    failed = next(
        (
            item.message
            for item in reversed(result.diagnostics)
            if item.code == "enterprise.failed-step"
        ),
        None,
    )
    if failed is None:
        return None
    return f"failed assertion: {failed}"[:_MAX_SUMMARY]


def _capability_available(tools: OneCTools, name: CapabilityName) -> bool:
    item = tools.capabilities().get(name)
    return item is not None and item.available


def _is_unknown_enterprise_scenario(result: OperationResult[Any]) -> bool:
    failure = result.failure
    return (
        result.operation is CapabilityName.RUN_TEST
        and result.status is OperationStatus.FAILED
        and failure is not None
        and failure.kind is FailureKind.INVALID_INPUT
        and failure.mutation_state is ToolMutationState.NOT_MUTATED
        and failure.message == _UNKNOWN_ENTERPRISE_SCENARIO
    )


def _record_verification_operation(
    state: TaskState,
    *,
    verification_id: str,
    result: OperationResult[Any],
    now: str,
) -> TaskState:
    attempt = state.attempts[-1]
    round_index = _verification_round(state, verification_id)
    operation_id = (
        f"{attempt.attempt_id}:verify:{verification_id}:{round_index}:{result.operation.value}"
    )
    evidence_ids: list[str] = []
    for index, item in enumerate(result.evidence, start=1):
        evidence_id = f"{operation_id}:native:{index}:{item.evidence_id}"
        state = state.add_evidence(
            EvidenceRef(
                evidence_id=evidence_id,
                kind=EvidenceKind.IMPLEMENTATION,
                source=f"OneCTools.{result.operation.value}",
                recorded_at=now,
                summary=f"{item.kind.value} evidence from verification operation",
                artifact_ref=item.location,
                attempt_id=attempt.attempt_id,
                operation_id=operation_id,
            ),
            updated_at=now,
        )
        evidence_ids.append(evidence_id)

    diagnostic = _operation_diagnostic(result)
    if diagnostic is not None and len(diagnostic) > MAX_TOOL_DIAGNOSTIC_CHARS:
        digest = hashlib.sha256(diagnostic.encode("utf-8")).hexdigest()
        chunk_size = max(256, MAX_EVIDENCE_SUMMARY_CHARS - 160)
        chunks = tuple(
            diagnostic[index : index + chunk_size]
            for index in range(0, len(diagnostic), chunk_size)
        )
        for index, chunk in enumerate(chunks, start=1):
            evidence_id = f"{operation_id}:diagnostic:{index}:{digest[:12]}"
            state = state.add_evidence(
                EvidenceRef(
                    evidence_id=evidence_id,
                    kind=EvidenceKind.IMPLEMENTATION,
                    source=f"OneCTools.{result.operation.value}.diagnostic-chunk",
                    recorded_at=now,
                    summary=(f"diagnostic chunk {index}/{len(chunks)} sha256={digest}: {chunk}")[
                        :MAX_EVIDENCE_SUMMARY_CHARS
                    ],
                    attempt_id=attempt.attempt_id,
                    operation_id=operation_id,
                ),
                updated_at=now,
            )
            evidence_ids.append(evidence_id)
    status = {
        OperationStatus.SUCCEEDED: ToolOutcomeStatus.SUCCEEDED,
        OperationStatus.FAILED: ToolOutcomeStatus.FAILED,
        OperationStatus.UNAVAILABLE: ToolOutcomeStatus.UNAVAILABLE,
        OperationStatus.CANCELLED: ToolOutcomeStatus.CANCELLED,
        OperationStatus.UNKNOWN: ToolOutcomeStatus.UNKNOWN,
    }[result.status]
    outcome = ToolOutcome.bounded(
        operation_id=operation_id,
        capability=result.operation,
        status=status,
        mutation_state=_mutation_state(result),
        recorded_at=now,
        evidence_ids=tuple(evidence_ids),
        failure_kind=None if result.failure is None else result.failure.kind,
        retryability=None if result.failure is None else result.failure.retryability,
        diagnostic=diagnostic,
    )
    latest = state.attempts[-1]
    extended = replace(
        latest,
        finished_at=now,
        tool_outcomes=(*latest.tool_outcomes, outcome),
    )
    return replace(
        state,
        attempts=(*state.attempts[:-1], extended),
        updated_at=now,
    )


def _finalize_attempt_verification(
    state: TaskState,
    results: tuple[CriterionVerificationResult, ...],
    *,
    signature: str,
    now: str,
) -> TaskState:
    latest = state.attempts[-1]
    by_key = {
        (item.criterion_id, item.criterion_revision): item for item in latest.verification_results
    }
    for result in results:
        key = (result.criterion_id, result.criterion_revision)
        by_key.pop(key, None)
        concrete = _criterion_result(result.outcome)
        if concrete is not None:
            by_key[key] = CriterionVerification(
                result.criterion_id,
                result.criterion_revision,
                concrete,
                result.evidence_ids,
            )
    status = _attempt_status(results)
    diagnosis = latest.failure_diagnosis
    if status is not AttemptStatus.SUCCEEDED:
        details = "; ".join(
            f"{item.criterion_id}={item.outcome.value}:{item.diagnostic[:400]}"
            for item in results
            if item.outcome is not VerificationOutcome.PASSED
        )
        current = f"failure_signature={signature}; {details}"[:4096]
        if diagnosis and current not in diagnosis:
            diagnosis = f"{diagnosis} | verification-rerun: {current}"[:4096]
        else:
            diagnosis = current
    finalized = replace(
        latest,
        finished_at=now,
        status=status,
        verification_results=tuple(by_key.values()),
        failure_diagnosis=diagnosis,
    )
    return replace(
        state,
        attempts=(*state.attempts[:-1], finalized),
        updated_at=now,
    )


def execution_failure_report(
    state: TaskState,
    plan: Plan,
    *,
    reason: str,
    now: str,
) -> VerificationReport:
    """Build retry diagnostics for a failed implementation without acceptance execution."""
    if state.status is not TaskStatus.VERIFYING:
        raise TaskStateError("execution failure report requires verifying TaskState")
    validate_plan_identity(state, plan)
    if not state.attempts:
        raise TaskStateError("execution failure report requires an attempt")
    diagnostic = f"implementation attempt failed before acceptance verification: {reason}"[
        :_MAX_SUMMARY
    ]
    results = tuple(
        CriterionVerificationResult(
            criterion.criterion_id,
            criterion.revision,
            VerificationOutcome.FAILED,
            (),
            diagnostic,
        )
        for criterion in state.acceptance_criteria
        if criterion.required
    )
    signature = failure_signature(results)
    latest = state.attempts[-1]
    marker = f"failure_signature={signature}"
    diagnosis = latest.failure_diagnosis or diagnostic
    if marker not in diagnosis:
        diagnosis = f"{diagnosis} | {marker}"[:4096]
    updated = replace(
        state,
        attempts=(
            *state.attempts[:-1],
            replace(latest, failure_diagnosis=diagnosis, finished_at=now),
        ),
        updated_at=now,
    )
    return VerificationReport(updated, results, False, signature)


def _set_criterion(
    state: TaskState,
    result: CriterionVerificationResult,
    *,
    now: str,
) -> TaskState:
    concrete = _criterion_result(result.outcome)
    if concrete is None:
        return state.set_criterion_result(
            result.criterion_id,
            CriterionResult.UNKNOWN,
            evidence_ids=(),
            updated_at=now,
        )
    return state.set_criterion_result(
        result.criterion_id,
        concrete,
        evidence_ids=result.evidence_ids,
        updated_at=now,
    )


def _criterion_result(outcome: VerificationOutcome) -> CriterionResult | None:
    return {
        VerificationOutcome.PASSED: CriterionResult.PASSED,
        VerificationOutcome.FAILED: CriterionResult.FAILED,
        VerificationOutcome.BLOCKED: CriterionResult.BLOCKED,
        VerificationOutcome.UNSUPPORTED: CriterionResult.UNSUPPORTED,
        VerificationOutcome.UNKNOWN: None,
        VerificationOutcome.CANCELLED: None,
    }[outcome]


def _attempt_status(results: tuple[CriterionVerificationResult, ...]) -> AttemptStatus:
    outcomes = {item.outcome for item in results}
    if not outcomes or VerificationOutcome.UNKNOWN in outcomes:
        return AttemptStatus.UNKNOWN
    if VerificationOutcome.CANCELLED in outcomes:
        return AttemptStatus.CANCELLED
    if VerificationOutcome.BLOCKED in outcomes or VerificationOutcome.UNSUPPORTED in outcomes:
        return AttemptStatus.BLOCKED
    if VerificationOutcome.FAILED in outcomes:
        return AttemptStatus.FAILED
    return AttemptStatus.SUCCEEDED


def _verification_round(state: TaskState, verification_id: str) -> int:
    marker = f":verify:{verification_id}:"
    return 1 + sum(marker in outcome.operation_id for outcome in state.attempts[-1].tool_outcomes)


def _combine(
    criterion_id: str,
    revision: int,
    items: list[CriterionVerificationResult],
) -> CriterionVerificationResult:
    priority = (
        VerificationOutcome.CANCELLED,
        VerificationOutcome.UNKNOWN,
        VerificationOutcome.UNSUPPORTED,
        VerificationOutcome.BLOCKED,
        VerificationOutcome.FAILED,
        VerificationOutcome.PASSED,
    )
    selected = next(outcome for outcome in priority if any(i.outcome is outcome for i in items))
    evidence = tuple(dict.fromkeys(eid for item in items for eid in item.evidence_ids))
    diagnostic = " || ".join(item.diagnostic for item in items)
    return CriterionVerificationResult(
        criterion_id,
        revision,
        selected,
        evidence,
        diagnostic[:_MAX_SUMMARY],
    )


def failure_signature(results: tuple[CriterionVerificationResult, ...]) -> str:
    material = "|".join(
        f"{item.criterion_id}:{item.outcome.value}:{_normalize_diagnostic(item.diagnostic)}"
        for item in sorted(results, key=lambda value: value.criterion_id)
        if item.outcome is not VerificationOutcome.PASSED
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _normalize_diagnostic(value: str) -> str:
    normalized = value.casefold().replace("\\", "/")
    normalized = re.sub(
        r"(?:\b[a-z]:)?/(?:[^\s:()\[\]]+/)*[^\s:()\[\]]+",
        "<path>",
        normalized,
    )
    normalized = re.sub(r"\b[0-9a-f]{12,}\b", "<hex>", normalized)
    normalized = re.sub(
        r"\b\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:z|[+-]\d{2}:?\d{2})?\b",
        "<timestamp>",
        normalized,
    )
    return " ".join(normalized.split())[:1200]


def _operation_diagnostic(result: OperationResult[Any]) -> str | None:
    parts: list[str] = []
    if result.failure is not None:
        parts.append(result.failure.message)
    parts.extend(
        f"{item.code}: {item.message}" + (f" | raw: {item.raw_excerpt}" if item.raw_excerpt else "")
        for item in result.diagnostics
    )
    if not parts:
        return None
    return " | ".join(parts)


def _mutation_state(result: OperationResult[Any]) -> MutationState:
    if result.operation in {
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
        CapabilityName.CHECK_CONFIGURATION,
    }:
        return MutationState.NOT_APPLICABLE
    if result.succeeded:
        return MutationState.KNOWN_SUCCEEDED
    if result.failure is None:
        return MutationState.UNKNOWN
    if result.failure.kind in _NON_MUTATING_FAILURES:
        return MutationState.NOT_RUN
    if result.failure.mutation_state is ToolMutationState.UNKNOWN:
        return MutationState.UNKNOWN
    if result.failure.mutation_state is ToolMutationState.MUTATED:
        return MutationState.KNOWN_SUCCEEDED
    return MutationState.KNOWN_FAILED


__all__ = [
    "AcceptanceVerifier",
    "CriterionVerificationResult",
    "VerificationAssertion",
    "VerificationOutcome",
    "VerificationReport",
    "execution_failure_report",
    "failure_signature",
]
