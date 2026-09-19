from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent.final_review_runtime import FinalReviewAcceptanceVerifier
from agent.orchestrator import RepairOrchestrator
from agent.retry import RetryController
from agent.state import TaskState
from integrations import local_runtime
from integrations.local_runtime_config import LocalRuntimeConfig
from integrations.model_profiles import ModelProfile
from integrations.runtime_final_review import RuntimeFinalReviewError, attach_runtime_final_review
from tests.executor_test_support import FakeTools, FakeWorkspace
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    MODEL_STAGES,
    ModelControls,
    ModelRequest,
    ModelStage,
    ModelTurnResult,
)
from tools.onec import OneCTools
from tools.workspace import Workspace


class NeverModel:
    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del request, controls
        raise AssertionError("model invocation is not expected during composition")

    async def close(self) -> None:
        pass


class Routed:
    def __init__(self, base: RepairOrchestrator, extension: RepairOrchestrator) -> None:
        self._base = base
        self._extension = extension


def _orchestrator(workspace: FakeWorkspace) -> RepairOrchestrator:
    tools = FakeTools(workspace)
    return RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(NeverModel()),
    )


def _config() -> LocalRuntimeConfig:
    profiles = tuple(
        (
            stage,
            ModelProfile(
                "openai",
                f"{stage.value}-model",
                "STAGE_KEY",
                "max" if stage is ModelStage.FINAL_REVIEW else "high",
            ),
        )
        for stage in MODEL_STAGES
    )
    return LocalRuntimeConfig(
        workspace_root=Path("workspace"),
        task_root=Path("tasks"),
        mcp_root=Path("mcp"),
        skills_root=Path("skills"),
        python_executable=Path("python"),
        onec_executable=None,
        provider="openai",
        model="fallback",
        api_key_env="STAGE_KEY",
        reasoning_effort="high",
        source_origin="test",
        source_revision="revision",
        schema_version=3,
        model_profiles=profiles,
    )


def test_attach_runtime_final_review_wraps_direct_and_routed_verifiers() -> None:
    workspace = FakeWorkspace()
    direct = _orchestrator(workspace)
    attach_runtime_final_review(direct, cast(Workspace, workspace), NeverModel())
    assert isinstance(direct._verifier, FinalReviewAcceptanceVerifier)
    assert direct._executor._before_load_review is not None

    base = _orchestrator(workspace)
    extension = _orchestrator(workspace)
    attach_runtime_final_review(
        Routed(base, extension),
        cast(Workspace, workspace),
        NeverModel(),
    )
    assert isinstance(base._verifier, FinalReviewAcceptanceVerifier)
    assert isinstance(extension._verifier, FinalReviewAcceptanceVerifier)
    assert base._executor._before_load_review is not None
    assert extension._executor._before_load_review is not None


def test_attach_runtime_final_review_rejects_unknown_orchestrator() -> None:
    with pytest.raises(RuntimeFinalReviewError, match="final-review verifier seam"):
        attach_runtime_final_review(object(), cast(Workspace, FakeWorkspace()), NeverModel())


def test_schema_v3_composition_binds_final_review_stage_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STAGE_KEY", "secret")
    workspace = FakeWorkspace()
    orchestrator = _orchestrator(workspace)
    captured: dict[str, object] = {}

    def capture(
        orchestrator_arg: object,
        workspace_arg: Workspace,
        model: object,
        standards_provider: object = None,
        knowledge_telemetry: object = None,
    ) -> None:
        captured["orchestrator"] = orchestrator_arg
        captured["workspace"] = workspace_arg
        captured["stage"] = getattr(model, "stage", None)
        captured["standards_provider"] = standards_provider
        captured["knowledge_telemetry"] = knowledge_telemetry

    monkeypatch.setattr(local_runtime, "attach_runtime_final_review", capture)
    session = SimpleNamespace(
        runner=SimpleNamespace(
            _planner=SimpleNamespace(_model=NeverModel()),
            _authoring=SimpleNamespace(_model=NeverModel()),
            _orchestrator=orchestrator,
        ),
        config=_config(),
        model=NeverModel(),
        models=None,
        workspace=cast(Workspace, workspace),
    )

    local_runtime._attach_runtime_model_profiles(cast(Any, session))

    assert captured["orchestrator"] is orchestrator
    assert captured["workspace"] is workspace
    assert captured["stage"] is ModelStage.FINAL_REVIEW
    assert captured["standards_provider"] is None
    assert captured["knowledge_telemetry"] is None
    assert session.models is not None


def test_final_report_nests_review_semantics_beside_stage_usage() -> None:
    state = TaskState.create(
        task_id="report-final-review",
        goal="report final review telemetry",
        created_at="2026-08-19T10:00:00Z",
    )
    stage = {
        "provider": "openai",
        "model": "review-model",
        "reasoning_effort": "max",
        "turns": 0,
        "input_tokens": None,
        "output_tokens": None,
        "total_tokens": None,
        "cost_usd": None,
        "latency_seconds": 0.0,
    }
    session = SimpleNamespace(
        models=SimpleNamespace(
            report_payload=lambda: {
                "stages": {"final_review": stage},
                "aggregate": {"turns": 0},
            }
        )
    )
    payload: dict[str, object] = {}

    local_runtime._attach_model_profile_report(payload, cast(Any, session), state)

    summary = payload["final_review"]
    assert isinstance(summary, dict)
    assert summary["verdict"] == "not_run"
    stages = payload["model_stages"]
    assert isinstance(stages, dict)
    final_stage = stages["final_review"]
    assert isinstance(final_stage, dict)
    assert final_stage["review"] == summary
    assert final_stage["latency_seconds"] == 0.0
