from __future__ import annotations

from pathlib import Path

import pytest

from integrations.local_runtime import _model_composition_config, _validate_stage_credentials
from integrations.local_runtime_config import LocalRuntimeConfig, LocalRuntimeConfigError
from integrations.model_profiles import ModelProfile
from tools.model import MODEL_STAGES, ModelStage


def _explicit_config() -> LocalRuntimeConfig:
    profiles = tuple(
        (
            stage,
            ModelProfile(
                "openai",
                f"{stage.value}-model",
                "STAGE_OPENAI_KEY",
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
        provider="deepseek",
        model="unused-fallback-model",
        api_key_env="UNUSED_FALLBACK_KEY",
        reasoning_effort="high",
        source_origin="test",
        source_revision="revision",
        schema_version=3,
        model_profiles=profiles,
    )


def test_v3_composition_uses_effective_planning_profile_without_changing_identity() -> None:
    config = _explicit_config()

    composed = _model_composition_config(config)

    planning = config.effective_model_profiles()[ModelStage.PLANNING]
    assert composed.provider == planning.provider
    assert composed.model == planning.model
    assert composed.api_key_env == planning.api_key_env
    assert composed.reasoning_effort == planning.reasoning_effort
    assert composed.effective_model_profiles() == config.effective_model_profiles()
    assert composed.runtime_identity == config.runtime_identity


def test_v3_credential_preflight_ignores_unused_fallback_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _explicit_config()
    monkeypatch.delenv("UNUSED_FALLBACK_KEY", raising=False)
    monkeypatch.setenv("STAGE_OPENAI_KEY", "secret")

    _validate_stage_credentials(config)


def test_v3_global_model_override_fails_closed_when_stage_profiles_are_explicit() -> None:
    config = _explicit_config()

    with pytest.raises(LocalRuntimeConfigError, match="model_profiles"):
        config.with_overrides(model="global-override")
