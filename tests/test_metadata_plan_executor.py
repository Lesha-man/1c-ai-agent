from __future__ import annotations

from dataclasses import replace
from typing import cast

import pytest

from agent._planner_state import apply_plan
from agent.metadata_plan_executor import MetadataPlanExecutor
from agent.planner import MetadataPlanRequest, Plan
from agent.state import TaskState, TaskStatus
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
from tools.onec import OneCTools
from tools.workspace import Workspace


def _bound_state_and_plan() -> tuple[TaskState, Plan]:
    _, base = _state_and_plan()
    plan = replace(
        base,
        metadata_requests=(
            MetadataPlanRequest(MetadataOperationName.ADD_ATTRIBUTE, _request()),
        ),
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
