from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from agent.runtime import (
    DiscoveryPort,
    InitialAuthoringPort,
    OrchestrationPort,
    PlannerPort,
    TaskRunner,
)
from agent.runtime_store import RuntimeManifest, TaskRunStore, state_sha256
from agent.state import TaskState
from integrations.local_runtime_config import LocalRuntimeConfig
from integrations.model_profiles import ModelProfile
from tests.executor_test_support import NOW, FakeWorkspace
from tools.model import ModelStage
from tools.workspace import Workspace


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
        source_origin="fixture",
        source_revision="revision-1",
        schema_version=3,
        model_profiles=(
            (
                ModelStage.FINAL_REVIEW,
                ModelProfile("openai", "review-model-v1", "OPENAI_API_KEY", "max"),
            ),
        ),
    )


@pytest.mark.asyncio
async def test_final_review_only_profile_change_blocks_runtime_resume(tmp_path: Path) -> None:
    workspace = FakeWorkspace()
    original = _config()
    changed = replace(
        original,
        model_profiles=(
            (
                ModelStage.FINAL_REVIEW,
                ModelProfile("openai", "review-model-v2", "OPENAI_API_KEY", "max"),
            ),
        ),
    )
    original_profiles = original.effective_model_profiles()
    changed_profiles = changed.effective_model_profiles()
    for stage in (ModelStage.PLANNING, ModelStage.AUTHORING, ModelStage.REPAIR):
        assert original_profiles[stage] == changed_profiles[stage]
    assert original_profiles[ModelStage.FINAL_REVIEW] != changed_profiles[ModelStage.FINAL_REVIEW]
    assert (
        original.runtime_identity.config_fingerprint != changed.runtime_identity.config_fingerprint
    )

    state = TaskState.create(
        task_id="model-profile-resume",
        goal="prove stage-profile resume identity",
        created_at=NOW,
    )
    baseline = workspace.create_task_baseline()
    store = TaskRunStore(tmp_path / state.task_id)
    identity = original.runtime_identity
    store.initialize(
        state,
        RuntimeManifest(
            task_id=state.task_id,
            workspace_id=workspace.workspace_id,
            workspace_root=str(workspace.root.resolve(strict=False)),
            config_fingerprint=identity.config_fingerprint,
            source_origin=identity.source_origin,
            source_revision=identity.source_revision,
            baseline=baseline,
            checkpoint=baseline,
            checkpoint_state_sha256=state_sha256(state),
            created_at=state.created_at,
            updated_at=state.updated_at,
        ),
    )
    runner = TaskRunner(
        cast(DiscoveryPort, object()),
        cast(PlannerPort, object()),
        cast(InitialAuthoringPort, object()),
        cast(OrchestrationPort, object()),
        cast(Workspace, workspace),
        changed.runtime_identity,
    )

    result = await runner.preflight_resume(store)

    assert result is not None
    assert result.runtime_blocked
    assert "identity" in result.reason
