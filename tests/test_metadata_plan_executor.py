from __future__ import annotations

from dataclasses import replace
from typing import cast

import pytest

from agent._planner_state import apply_plan
from agent.metadata_plan_executor import MetadataPlanExecutor
from agent.planner import MetadataPlanRequest, Plan
from agent.retry import has_unresolved_unknown_mutation
from agent.state import EvidenceKind, EvidenceRef, MutationResolution, TaskState, TaskStatus
from agent.state import MutationState as StateMutationState
from tests.executor_test_support import NOW
from tests.test_metadata_executor import (
    FakeMetadataTools,
    FakePlatformTools,
    MetadataWorkspace,
    _request,
    _state_and_plan,
)
from tools.metadata import (
    AddAttributeRequest,
    MetadataAttributeDefinition,
    MetadataAttributeType,
    MetadataOperationName,
    MetadataTools,
)
from tools.onec import (
    CapabilityName,
    FailureKind,
    OneCTools,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
)
from tools.onec import MutationState as ToolMutationState
from tools.workspace import Workspace


def _bound_state_and_plan() -> tuple[TaskState, Plan]:
    _, base = _state_and_plan()
    plan = replace(
        base,
        metadata_requests=(MetadataPlanRequest(MetadataOperationName.ADD_ATTRIBUTE, _request()),),
    )
    state = TaskState.create(
        task_id=plan.task_id,
        goal=plan.task_goal,
        created_at=NOW,
    ).transition(TaskStatus.PLANNING, updated_at=NOW)
    return apply_plan(state, plan, now=NOW), plan


def _executor(
    metadata: FakeMetadataTools,
    platform: FakePlatformTools,
    workspace: MetadataWorkspace,
) -> MetadataPlanExecutor:
    return MetadataPlanExecutor(
        cast(MetadataTools, metadata),
        cast(OneCTools, platform),
        cast(Workspace, workspace),
    )


def _unknown_load(scope: OperationScope) -> OperationResult[None]:
    return OperationResult(
        CapabilityName.LOAD_CHANGES,
        OperationStatus.UNKNOWN,
        0.01,
        scope,
        failure=OperationFailure(
            FailureKind.UNKNOWN_STATE,
            "injected lost load response after dispatch",
            Retryability.AFTER_RECONCILIATION,
            ToolMutationState.UNKNOWN,
        ),
    )


class _FreshFixtureReconciler:
    def __init__(self) -> None:
        self.calls = 0

    async def reconcile(self, state: TaskState, plan: Plan, *, now: str) -> TaskState:
        self.calls += 1
        assert state.status is TaskStatus.BLOCKED
        assert has_unresolved_unknown_mutation(state)
        assert state.plan_revisions[-1].plan_id == plan.plan_id
        attempt = state.attempts[-1]
        unknown = next(
            outcome
            for outcome in attempt.tool_outcomes
            if outcome.mutation_state is StateMutationState.UNKNOWN
        )
        evidence = EvidenceRef(
            evidence_id=f"metadata-fixture-recreated:{attempt.attempt_id}",
            kind=EvidenceKind.IMPLEMENTATION,
            source="test.metadata-fresh-fixture-reconciler",
            recorded_at=now,
            summary=(
                "abandoned the ambiguous disposable environment and recreated a fresh fixture "
                "before retry"
            ),
            artifact_ref="fixture:fresh-recreated",
            attempt_id=attempt.attempt_id,
            operation_id=unknown.operation_id,
        )
        reconciled = state.add_evidence(evidence, updated_at=now)
        reconciled = reconciled.add_mutation_resolution(
            MutationResolution(
                resolution_id=f"metadata-resolution:{attempt.attempt_id}",
                attempt_id=attempt.attempt_id,
                operation_id=unknown.operation_id,
                resolved_state=StateMutationState.KNOWN_FAILED,
                recorded_at=now,
                evidence_ids=(evidence.evidence_id,),
            ),
            updated_at=now,
        )
        return reconciled.transition(TaskStatus.EXECUTING, updated_at=now)


@pytest.mark.asyncio
async def test_metadata_plan_executor_uses_only_digest_bound_request() -> None:
    workspace = MetadataWorkspace()
    metadata = FakeMetadataTools(workspace)
    platform = FakePlatformTools(workspace)
    state, plan = _bound_state_and_plan()

    result = await _executor(metadata, platform, workspace).execute(
        state,
        plan,
        attempt_id="metadata-plan-attempt-1",
        now=NOW,
    )

    assert result.decision.value == "succeeded"
    assert metadata.calls == 1
    assert platform.calls == [
        "dump_objects",
        "load_changes",
        "check_configuration",
        "update_database",
    ]


@pytest.mark.asyncio
async def test_metadata_plan_executor_blocks_missing_bound_request_before_mutation() -> None:
    workspace = MetadataWorkspace()
    metadata = FakeMetadataTools(workspace)
    platform = FakePlatformTools(workspace)
    state, plan = _state_and_plan()

    result = await _executor(metadata, platform, workspace).execute(
        state,
        plan,
        attempt_id="metadata-plan-attempt-missing",
        now=NOW,
    )

    assert result.decision.value == "blocked"
    assert result.state.status is TaskStatus.BLOCKED
    assert "exactly one digest-bound metadata request" in result.reason
    assert metadata.calls == 0
    assert platform.calls == []


@pytest.mark.asyncio
async def test_metadata_plan_executor_rejects_post_plan_intent_tampering() -> None:
    workspace = MetadataWorkspace()
    metadata = FakeMetadataTools(workspace)
    platform = FakePlatformTools(workspace)
    state, plan = _bound_state_and_plan()
    tampered = replace(
        plan,
        metadata_requests=(
            MetadataPlanRequest(
                MetadataOperationName.ADD_ATTRIBUTE,
                AddAttributeRequest(
                    _request().target,
                    MetadataAttributeDefinition(
                        "DifferentField",
                        MetadataAttributeType.string(50),
                    ),
                ),
            ),
        ),
    )

    result = await _executor(metadata, platform, workspace).execute(
        state,
        tampered,
        attempt_id="metadata-plan-attempt-tampered",
        now=NOW,
    )

    assert result.decision.value == "blocked"
    assert result.state.status is TaskStatus.BLOCKED
    assert "digest" in result.reason
    assert metadata.calls == 0
    assert platform.calls == []


@pytest.mark.asyncio
async def test_unknown_metadata_load_is_retried_only_after_fresh_fixture_reconciliation() -> None:
    abandoned_workspace = MetadataWorkspace()
    abandoned_metadata = FakeMetadataTools(abandoned_workspace)
    abandoned_platform = FakePlatformTools(abandoned_workspace)
    state, plan = _bound_state_and_plan()
    scope = OperationScope.partial((ResourceRef.from_target(_request().target),))
    abandoned_platform.load_result = _unknown_load(scope)

    first = await _executor(
        abandoned_metadata,
        abandoned_platform,
        abandoned_workspace,
    ).execute(
        state,
        plan,
        attempt_id="metadata-plan-attempt-unknown",
        now=NOW,
    )

    assert first.decision.value == "unknown"
    assert first.state.status is TaskStatus.BLOCKED
    assert has_unresolved_unknown_mutation(first.state)
    assert abandoned_metadata.calls == 1
    assert abandoned_platform.calls == ["dump_objects", "load_changes"]

    reconciler = _FreshFixtureReconciler()
    reconciled = await reconciler.reconcile(first.state, plan, now=NOW)
    assert reconciler.calls == 1
    assert not has_unresolved_unknown_mutation(reconciled)
    assert reconciled.status is TaskStatus.EXECUTING

    fresh_workspace = MetadataWorkspace()
    fresh_metadata = FakeMetadataTools(fresh_workspace)
    fresh_platform = FakePlatformTools(fresh_workspace)
    second = await _executor(fresh_metadata, fresh_platform, fresh_workspace).execute(
        reconciled,
        plan,
        attempt_id="metadata-plan-attempt-fresh-retry",
        now=NOW,
    )

    assert fresh_workspace is not abandoned_workspace
    assert fresh_platform is not abandoned_platform
    assert second.decision.value == "succeeded"
    assert tuple(attempt.status.value for attempt in second.state.attempts) == (
        "unknown",
        "succeeded",
    )
    assert fresh_metadata.calls == 1
    assert fresh_platform.calls == [
        "dump_objects",
        "load_changes",
        "check_configuration",
        "update_database",
    ]
    assert not has_unresolved_unknown_mutation(second.state)
