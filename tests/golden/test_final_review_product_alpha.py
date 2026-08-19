from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from agent._planner_state import apply_plan
from agent.final_review_runtime import final_review_report_payload
from agent.orchestrator import OrchestrationDecision, RepairOrchestrator
from agent.retry import RetryController
from agent.state import TaskState, TaskStatus
from integrations.local_runtime_config import LocalRuntimeConfig
from integrations.model_profiles import ModelProfile
from integrations.runtime_final_review import attach_runtime_final_review
from tests.executor_test_support import (
    NOW,
    PATH,
    UPDATED,
    FakeTools,
    FakeWorkspace,
    _edit,
    _state_and_plan,
)
from tests.golden.instrumentation import SessionTelemetry
from tests.golden.live_runner import _benchmark_task_model_stages
from tests.test_final_review_lifecycle import REPAIRED, RepairModel, SequencedReviewModel
from tools.model import ModelStage
from tools.onec import OneCTools
from tools.workspace import Workspace, WorkspacePath


def _config() -> LocalRuntimeConfig:
    return LocalRuntimeConfig(
        workspace_root=Path("workspace"),
        task_root=Path("tasks"),
        mcp_root=Path("mcp"),
        skills_root=Path("skills"),
        python_executable=Path("python"),
        onec_executable=None,
        provider="openai",
        model="gpt-5.1",
        api_key_env="OPENAI_API_KEY",
        reasoning_effort="high",
        source_origin="golden-test",
        source_revision="revision",
        schema_version=3,
        model_profiles=(
            (
                ModelStage.FINAL_REVIEW,
                ModelProfile("openai", "review-model", "OPENAI_API_KEY", "max"),
            ),
        ),
    )


@pytest.mark.asyncio
async def test_realistic_product_alpha_review_finding_causes_non_noop_repair_and_re_review() -> (
    None
):
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    _, base_plan = _state_and_plan()
    plan = replace(
        base_plan,
        plan_id="golden-final-review-gap",
        task_id="golden-final-review-gap",
        task_goal=(
            "Source-only benchmark change: preserve the calculation behavioral contract while "
            "Designer validity intentionally does not encode the returned-value edge case."
        ),
    )
    state = TaskState.create(
        task_id=plan.task_id,
        goal=plan.task_goal,
        created_at=NOW,
        max_attempts=3,
    ).transition(TaskStatus.PLANNING, updated_at=NOW)
    state = apply_plan(state, plan, now=NOW)

    repair_model = RepairModel()
    review_model = SequencedReviewModel(("findings", "pass"))
    orchestrator = RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(repair_model),
    )
    attach_runtime_final_review(
        orchestrator,
        cast(Workspace, workspace),
        review_model,
    )

    result = await orchestrator.run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.COMPLETED
    assert review_model.calls == 2
    assert repair_model.calls == 1
    assert UPDATED != REPAIRED
    assert workspace.read_bytes(WorkspacePath(PATH.value)).decode() == REPAIRED
    assert len(result.state.attempts) == 2
    assert any(item.source == "agent.final-review.finding" for item in result.state.evidence)

    review = final_review_report_payload(
        result.state,
        stage_usage={
            "turns": 2,
            "latency_seconds": 0.5,
            "input_tokens": 100,
            "output_tokens": 20,
            "total_tokens": 120,
            "cost_usd": 0.01,
        },
    )
    final_payload: dict[str, object] = {
        "model_stages": {
            "final_review": {
                "provider": "openai",
                "model": "review-model",
                "reasoning_effort": "max",
                "turns": 2,
                "review": review,
            }
        }
    }
    stages = _benchmark_task_model_stages(_config(), SessionTelemetry(), final_payload)

    assert stages is not None
    stage = stages["final_review"]
    assert isinstance(stage, dict)
    assert stage["review"] == review
    assert review["verdict"] == "pass"
    assert review["rounds"] == 2
    assert review["re_review_count"] == 1
    assert review["finding_count"] == 1
