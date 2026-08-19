from __future__ import annotations

from pathlib import Path

from integrations.local_runtime_config import LocalRuntimeConfig
from integrations.model_profiles import ModelProfile
from tests.golden.instrumentation import ModelTelemetry, SessionTelemetry
from tests.golden.live_runner import _benchmark_model_config, _benchmark_task_model_stages
from tools.model import ModelStage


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
        source_origin="test",
        source_revision="revision",
        schema_version=3,
        model_profiles=(
            (
                ModelStage.FINAL_REVIEW,
                ModelProfile("openai", "review-model", "OPENAI_API_KEY", "max"),
            ),
        ),
    )


def test_benchmark_model_config_exposes_effective_stage_profiles_without_credentials() -> None:
    payload = _benchmark_model_config(_config())

    stages = payload["stages"]
    assert isinstance(stages, dict)
    assert stages["planning"] == {
        "provider": "openai",
        "model": "gpt-5.1",
        "reasoning_effort": "high",
    }
    assert stages["final_review"] == {
        "provider": "openai",
        "model": "review-model",
        "reasoning_effort": "max",
    }
    assert "api_key_env" not in repr(payload)


def test_task_benchmark_falls_back_to_sanitized_stage_telemetry_when_final_report_failed() -> None:
    telemetry = SessionTelemetry(
        model_stages={
            ModelStage.PLANNING: ModelTelemetry(
                turns=1,
                input_tokens=10,
                output_tokens=4,
                total_tokens=14,
                input_tokens_observed=True,
                output_tokens_observed=True,
                total_tokens_observed=True,
                duration_seconds=0.25,
            )
        }
    )

    stages = _benchmark_task_model_stages(_config(), telemetry, {})

    assert stages is not None
    planning = stages["planning"]
    assert isinstance(planning, dict)
    assert planning["provider"] == "openai"
    assert planning["model"] == "gpt-5.1"
    assert planning["reasoning_effort"] == "high"
    assert planning["turns"] == 1
    assert planning["total_tokens"] == 14
    review = stages["final_review"]
    assert isinstance(review, dict)
    assert review["model"] == "review-model"
    assert review["turns"] == 0


def test_task_benchmark_prefers_normal_runtime_stage_report() -> None:
    model_stages: dict[str, object] = {
        "repair": {
            "provider": "openai",
            "provider_adapter": "openai-responses",
            "model": "repair-model",
            "reasoning_effort": "high",
            "turns": 2,
        }
    }
    reported: dict[str, object] = {"model_stages": model_stages}

    stages = _benchmark_task_model_stages(_config(), SessionTelemetry(), reported)

    assert stages == model_stages
    assert stages is not model_stages
