from __future__ import annotations

from typing import cast

import pytest

from tests.task_state_helpers import (
    T0,
    T1,
    T2,
    T3,
    T4,
    AttemptStatus,
    CapabilityName,
    CriterionResult,
    FailureKind,
    MutationResolution,
    MutationState,
    Retryability,
    TaskStateError,
    TaskStatus,
    ToolOutcome,
    ToolOutcomeStatus,
    VerificationKind,
    _acceptance_evidence,
    _executing_state,
    _implementation_evidence,
    _planned_state,
    _unknown_mutation,
)


def test_tool_outcome_timestamp_must_fall_within_its_attempt() -> None:
    state = _executing_state().start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)
    outcome = ToolOutcome(
        operation_id="write-1",
        capability=CapabilityName.WRITE_TEXT,
        status=ToolOutcomeStatus.SUCCEEDED,
        mutation_state=MutationState.KNOWN_SUCCEEDED,
        recorded_at=T0,
    )

    with pytest.raises(TaskStateError, match="timestamp must fall within its attempt"):
        state.finish_attempt(
            attempt_id="a1",
            finished_at=T2,
            status=AttemptStatus.SUCCEEDED,
            tool_outcomes=(outcome,),
        )


def test_attempt_history_must_be_chronological_and_non_overlapping() -> None:
    state = _executing_state().start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)
    state = state.finish_attempt(
        attempt_id="a1",
        finished_at=T3,
        status=AttemptStatus.SUCCEEDED,
    )
    state = state.transition(TaskStatus.VERIFYING, updated_at=T3)
    state = state.transition(TaskStatus.RETRYING, updated_at=T3)
    state = state.transition(TaskStatus.EXECUTING, updated_at=T3)

    with pytest.raises(TaskStateError, match="chronologically ordered and non-overlapping"):
        state.start_attempt(attempt_id="a2", plan_revision=1, started_at=T2)


def test_mutation_reconciliation_evidence_must_bind_to_exact_operation() -> None:
    state = _executing_state().start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)
    operation_evidence = _implementation_evidence("unknown-op", recorded_at=T1)
    state = state.add_evidence(operation_evidence, updated_at=T1)
    state = state.finish_attempt(
        attempt_id="a1",
        finished_at=T2,
        status=AttemptStatus.UNKNOWN,
        tool_outcomes=(
            _unknown_mutation(
                "load-1",
                recorded_at=T2,
                evidence_id=operation_evidence.evidence_id,
            ),
        ),
    )
    unrelated = _implementation_evidence("unrelated", recorded_at=T3)
    state = state.add_evidence(unrelated, updated_at=T3)

    with pytest.raises(TaskStateError, match="bound to its attempt/operation"):
        state.add_mutation_resolution(
            MutationResolution(
                resolution_id="resolve-1",
                attempt_id="a1",
                operation_id="load-1",
                resolved_state=MutationState.KNOWN_SUCCEEDED,
                recorded_at=T3,
                evidence_ids=(unrelated.evidence_id,),
            ),
            updated_at=T3,
        )


def test_non_pass_criterion_result_requires_matching_acceptance_provenance() -> None:
    state = _planned_state()
    wrong = _acceptance_evidence("wrong", criterion_id="criterion-2", recorded_at=T3)
    state = state.add_evidence(wrong, updated_at=T3)

    with pytest.raises(TaskStateError, match="matching acceptance evidence"):
        state.set_criterion_result(
            "criterion-1",
            CriterionResult.FAILED,
            evidence_ids=(wrong.evidence_id,),
            updated_at=T3,
        )


def test_acceptance_evidence_must_match_required_verification_kind() -> None:
    state = _planned_state()
    source_only = _acceptance_evidence(
        "source-only",
        verification_kind=VerificationKind.SOURCE,
        recorded_at=T3,
    )
    state = state.add_evidence(source_only, updated_at=T3)

    with pytest.raises(TaskStateError, match="verification-kind matching acceptance evidence"):
        state.set_criterion_result(
            "criterion-1",
            CriterionResult.PASSED,
            evidence_ids=(source_only.evidence_id,),
            updated_at=T3,
        )


def test_unsuccessful_attempt_requires_diagnostic_or_evidence() -> None:
    state = _executing_state().start_attempt(attempt_id="a1", plan_revision=1, started_at=T1)

    with pytest.raises(TaskStateError, match="unsuccessful attempt requires"):
        state.finish_attempt(
            attempt_id="a1",
            finished_at=T2,
            status=AttemptStatus.FAILED,
        )


def test_tool_capability_must_use_repository_semantic_enum() -> None:
    with pytest.raises(TaskStateError, match="repository-owned CapabilityName"):
        ToolOutcome(
            operation_id="native-provider-command",
            capability=cast(CapabilityName, "provider.mcp.call"),
            status=ToolOutcomeStatus.SUCCEEDED,
            mutation_state=MutationState.NOT_APPLICABLE,
            recorded_at=T2,
        )


def test_tools_failure_retry_and_domain_invariants_are_preserved() -> None:
    with pytest.raises(TaskStateError, match="invalid_input failure must use Retryability.NEVER"):
        ToolOutcome(
            operation_id="invalid-input",
            capability=CapabilityName.WRITE_TEXT,
            status=ToolOutcomeStatus.FAILED,
            mutation_state=MutationState.NOT_RUN,
            recorded_at=T2,
            failure_kind=FailureKind.INVALID_INPUT,
            retryability=Retryability.SAFE,
            diagnostic="invalid input",
        )

    with pytest.raises(TaskStateError, match="load failure kind requires load_changes capability"):
        ToolOutcome(
            operation_id="wrong-domain",
            capability=CapabilityName.WRITE_TEXT,
            status=ToolOutcomeStatus.FAILED,
            mutation_state=MutationState.KNOWN_FAILED,
            recorded_at=T2,
            failure_kind=FailureKind.LOAD,
            retryability=Retryability.UNKNOWN,
            diagnostic="load failed",
        )


@pytest.mark.parametrize(
    ("status", "failure_kind"),
    [
        (ToolOutcomeStatus.FAILED, FailureKind.INVALID_INPUT),
        (ToolOutcomeStatus.FAILED, FailureKind.PLATFORM_STARTUP),
        (ToolOutcomeStatus.UNAVAILABLE, FailureKind.CAPABILITY_UNAVAILABLE),
    ],
)
def test_non_mutating_failure_classes_cannot_claim_mutation(
    status: ToolOutcomeStatus,
    failure_kind: FailureKind,
) -> None:
    with pytest.raises(TaskStateError, match="failure must be non-mutating"):
        ToolOutcome(
            operation_id="non-mutating-failure",
            capability=CapabilityName.WRITE_TEXT,
            status=status,
            mutation_state=MutationState.KNOWN_FAILED,
            recorded_at=T2,
            failure_kind=failure_kind,
            retryability=Retryability.NEVER,
            diagnostic="failed before a safe mutation could begin",
        )


def test_success_status_cannot_hide_unknown_mutation_state() -> None:
    with pytest.raises(
        TaskStateError, match="unknown mutation state requires unknown tool outcome"
    ):
        ToolOutcome(
            operation_id="ambiguous-success",
            capability=CapabilityName.WRITE_TEXT,
            status=ToolOutcomeStatus.SUCCEEDED,
            mutation_state=MutationState.UNKNOWN,
            recorded_at=T4,
        )
