from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from integrations.local_runtime import (
    _authoring_model_owner,
    _close_profiled_session,
    _stage_model_provenance,
)
from integrations.local_runtime_config import (
    LocalRuntimeConfig,
    LocalRuntimeConfigError,
    load_local_runtime_config,
)
from integrations.model_profiles import ModelProfile, create_runtime_model_pool
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    MODEL_STAGES,
    ModelControls,
    ModelFailureKind,
    ModelRequest,
    ModelStage,
    ModelTurnResult,
)


def _config(tmp_path: Path, *, schema_version: int = 2) -> LocalRuntimeConfig:
    workspace = tmp_path / "workspace"
    tasks = tmp_path / "tasks"
    mcp = tmp_path / "mcp"
    skills = tmp_path / "skills"
    for path in (workspace, tasks, mcp, skills):
        path.mkdir(exist_ok=True)
    return LocalRuntimeConfig(
        workspace_root=workspace,
        task_root=tasks,
        mcp_root=mcp,
        skills_root=skills,
        python_executable=Path(__import__("sys").executable),
        onec_executable=None,
        provider="openai",
        model="gpt-5.1",
        api_key_env="OPENAI_API_KEY",
        reasoning_effort="high",
        source_origin="test",
        source_revision="r1",
        schema_version=schema_version,
    )


def _write_config(tmp_path: Path, payload: dict[str, object]) -> Path:
    path = tmp_path / "runtime.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_legacy_global_profile_expands_to_every_stage_without_identity_drift(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path, schema_version=2)

    profiles = config.effective_model_profiles()

    assert tuple(profiles) == MODEL_STAGES
    assert len(set(profiles.values())) == 1
    assert profiles[ModelStage.PLANNING].reasoning_effort == "high"
    assert "model_profiles" not in config.identity_payload()


def test_schema_three_parser_selects_all_explicit_stage_profiles(tmp_path: Path) -> None:
    config = _config(tmp_path, schema_version=3)
    payload = config.identity_payload()
    payload["model_profiles"] = {
        "planning": {"model": "plan-model", "reasoning_effort": "high"},
        "authoring": {"model": "author-model", "reasoning_effort": "medium"},
        "repair": {"model": "repair-model", "reasoning_effort": "xhigh"},
        "final_review": {"model": "review-model", "reasoning_effort": "max"},
    }

    loaded = load_local_runtime_config(_write_config(tmp_path, payload))
    profiles = loaded.effective_model_profiles()

    assert profiles[ModelStage.PLANNING].model == "plan-model"
    assert profiles[ModelStage.AUTHORING].reasoning_effort == "medium"
    assert profiles[ModelStage.REPAIR].reasoning_effort == "xhigh"
    assert profiles[ModelStage.FINAL_REVIEW].model == "review-model"
    assert profiles[ModelStage.FINAL_REVIEW].reasoning_effort == "max"


def test_schema_three_supports_explicit_alternative_provider_profile(tmp_path: Path) -> None:
    config = _config(tmp_path, schema_version=3)
    payload = config.identity_payload()
    payload["model_profiles"] = {
        "repair": {
            "provider": "deepseek",
            "model": "deepseek-chat",
            "api_key_env": "DEEPSEEK_API_KEY",
            "reasoning_effort": "high",
        }
    }

    loaded = load_local_runtime_config(_write_config(tmp_path, payload))
    repair = loaded.effective_model_profiles()[ModelStage.REPAIR]

    assert repair.provider == "deepseek"
    assert repair.model == "deepseek-chat"
    assert repair.api_key_env == "DEEPSEEK_API_KEY"


def test_unknown_stage_unknown_field_and_nested_secret_fail_closed(tmp_path: Path) -> None:
    config = _config(tmp_path, schema_version=3)
    base = config.identity_payload()

    unknown_stage = dict(base)
    unknown_stage["model_profiles"] = {"reviewer": {"reasoning_effort": "high"}}
    with pytest.raises(LocalRuntimeConfigError, match="unknown model profile stage"):
        load_local_runtime_config(_write_config(tmp_path, unknown_stage))

    unknown_field = dict(base)
    unknown_field["model_profiles"] = {"planning": {"temperature": 0}}
    with pytest.raises(LocalRuntimeConfigError, match="unknown model profile fields"):
        load_local_runtime_config(_write_config(tmp_path, unknown_field))

    nested_secret = dict(base)
    nested_secret["model_profiles"] = {"planning": {"api_key": "secret"}}
    with pytest.raises(LocalRuntimeConfigError, match="environment variable"):
        load_local_runtime_config(_write_config(tmp_path, nested_secret))


def test_schema_two_rejects_model_profiles_instead_of_silently_ignoring_them(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path, schema_version=2)
    payload = config.identity_payload()
    payload["model_profiles"] = {"planning": {"reasoning_effort": "high"}}

    with pytest.raises(LocalRuntimeConfigError, match="schema version 3"):
        load_local_runtime_config(_write_config(tmp_path, payload))


def test_schema_three_final_review_change_changes_runtime_fingerprint(tmp_path: Path) -> None:
    config = _config(tmp_path, schema_version=3)
    stronger = ModelProfile("openai", "gpt-5.1", "OPENAI_API_KEY", "max")
    changed = replace(config, model_profiles=((ModelStage.FINAL_REVIEW, stronger),))

    assert config.runtime_identity.config_fingerprint != changed.runtime_identity.config_fingerprint
    assert changed.effective_model_profiles()[ModelStage.REPAIR].reasoning_effort == "high"
    assert changed.effective_model_profiles()[ModelStage.FINAL_REVIEW].reasoning_effort == "max"


def test_schema_three_fingerprint_uses_effective_profiles_not_unused_fallback(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path, schema_version=3)
    explicit_profiles = tuple(
        (
            stage,
            ModelProfile(
                "openai",
                f"{stage.value}-model",
                "OPENAI_API_KEY",
                "max" if stage is ModelStage.FINAL_REVIEW else "high",
            ),
        )
        for stage in MODEL_STAGES
    )
    explicit = replace(config, model_profiles=explicit_profiles)
    changed_fallback = replace(
        explicit,
        provider="deepseek",
        model="deepseek-v4-pro",
        api_key_env="DEEPSEEK_API_KEY",
        reasoning_effort="high",
    )

    assert explicit.effective_model_profiles() == changed_fallback.effective_model_profiles()
    assert (
        explicit.runtime_identity.config_fingerprint
        == changed_fallback.runtime_identity.config_fingerprint
    )


def test_unsupported_reasoning_fails_before_runtime_dispatch() -> None:
    with pytest.raises(ValueError, match="reasoning_effort"):
        ModelProfile("openai", "gpt-5.1", "OPENAI_API_KEY", "impossible")


@dataclass(frozen=True)
class _FixtureProvenance:
    provider: str
    model: str
    sdk_version: str


@dataclass
class _FakeRuntimeModel:
    name: str
    close_calls: int = 0
    fail_close: bool = False

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del request, controls
        return ModelTurnResult.failed(
            kind=ModelFailureKind.CONFIGURATION,
            message="fixture",
            duration_seconds=0.0,
        )

    def provenance(self) -> _FixtureProvenance:
        return _FixtureProvenance("fixture-adapter", self.name, "test-sdk")

    async def close(self) -> None:
        self.close_calls += 1
        if self.fail_close:
            raise RuntimeError(f"close failed for {self.name}")


class _BlockingCloseModel(_FakeRuntimeModel):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def close(self) -> None:
        self.close_calls += 1
        self.started.set()
        await self.release.wait()


def test_missing_stage_credential_fails_before_factory_dispatch() -> None:
    profile = ModelProfile("openai", "gpt-5.1", "MISSING_KEY", "high")
    calls = 0

    def factory(*args: object, **kwargs: object) -> _FakeRuntimeModel:
        nonlocal calls
        del args, kwargs
        calls += 1
        return _FakeRuntimeModel("unexpected")

    with pytest.raises(ValueError, match="MISSING_KEY"):
        create_runtime_model_pool(
            {stage: profile for stage in MODEL_STAGES},
            environ={},
            factory=factory,
        )
    assert calls == 0


def test_explicit_stage_profiles_reach_factory_with_expected_settings() -> None:
    profiles = {
        ModelStage.PLANNING: ModelProfile("openai", "planning", "OPENAI_API_KEY", "high"),
        ModelStage.AUTHORING: ModelProfile("openai", "authoring", "OPENAI_API_KEY", "medium"),
        ModelStage.REPAIR: ModelProfile("openai", "repair", "OPENAI_API_KEY", "xhigh"),
        ModelStage.FINAL_REVIEW: ModelProfile("openai", "review", "OPENAI_API_KEY", "max"),
    }
    calls: list[tuple[str, str, str, str | None]] = []

    def factory(
        provider: str,
        model: str,
        *,
        api_key_env: str,
        reasoning_effort: str | None,
        environ: object = None,
    ) -> _FakeRuntimeModel:
        del environ
        calls.append((provider, model, api_key_env, reasoning_effort))
        return _FakeRuntimeModel(model)

    pool = create_runtime_model_pool(
        profiles,
        environ={"OPENAI_API_KEY": "secret"},
        factory=factory,
    )
    for stage in MODEL_STAGES:
        pool.runtime_model(stage)

    assert calls == [
        ("openai", "planning", "OPENAI_API_KEY", "high"),
        ("openai", "authoring", "OPENAI_API_KEY", "medium"),
        ("openai", "repair", "OPENAI_API_KEY", "xhigh"),
        ("openai", "review", "OPENAI_API_KEY", "max"),
    ]


def test_identical_profiles_share_one_lazy_client() -> None:
    profile = ModelProfile("openai", "gpt-5.1", "OPENAI_API_KEY", "high")
    created: list[_FakeRuntimeModel] = []

    def factory(*args: object, **kwargs: object) -> _FakeRuntimeModel:
        del args, kwargs
        model = _FakeRuntimeModel("shared")
        created.append(model)
        return model

    pool = create_runtime_model_pool(
        {stage: profile for stage in MODEL_STAGES},
        environ={"OPENAI_API_KEY": "secret"},
        factory=factory,
    )

    assert pool.owned_models() == ()
    planning = pool.runtime_model(ModelStage.PLANNING)
    repair = pool.runtime_model(ModelStage.REPAIR)
    assert planning is repair
    assert len(created) == 1
    assert len(pool.owned_models()) == 1


@pytest.mark.asyncio
async def test_close_attempts_every_owned_client_once_even_when_one_close_fails() -> None:
    profiles = {
        ModelStage.PLANNING: ModelProfile("openai", "planning", "OPENAI_API_KEY", "high"),
        ModelStage.AUTHORING: ModelProfile("openai", "authoring", "OPENAI_API_KEY", "high"),
        ModelStage.REPAIR: ModelProfile("openai", "repair", "OPENAI_API_KEY", "high"),
        ModelStage.FINAL_REVIEW: ModelProfile("openai", "review", "OPENAI_API_KEY", "max"),
    }
    created: list[_FakeRuntimeModel] = []

    def factory(provider: str, model: str, **kwargs: object) -> _FakeRuntimeModel:
        del provider, kwargs
        runtime = _FakeRuntimeModel(model, fail_close=(model == "authoring"))
        created.append(runtime)
        return runtime

    pool = create_runtime_model_pool(
        profiles,
        environ={"OPENAI_API_KEY": "secret"},
        factory=factory,
    )
    for stage in MODEL_STAGES:
        pool.runtime_model(stage)

    with pytest.raises(RuntimeError, match="failed closing 1"):
        await pool.close()
    await pool.close()

    assert len(created) == 4
    assert [item.close_calls for item in created] == [1, 1, 1, 1]


@pytest.mark.asyncio
async def test_pool_close_finishes_all_owned_clients_before_propagating_cancellation() -> None:
    planning = ModelProfile("openai", "planning", "OPENAI_API_KEY", "high")
    authoring = ModelProfile("openai", "authoring", "OPENAI_API_KEY", "high")
    profiles = {
        ModelStage.PLANNING: planning,
        ModelStage.AUTHORING: authoring,
        ModelStage.REPAIR: authoring,
        ModelStage.FINAL_REVIEW: authoring,
    }
    blocking = _BlockingCloseModel("planning")
    other = _FakeRuntimeModel("authoring")
    pool = create_runtime_model_pool(
        profiles,
        environ={"OPENAI_API_KEY": "secret"},
        existing_models={planning: blocking, authoring: other},
    )

    close_task = asyncio.create_task(pool.close())
    await blocking.started.wait()
    close_task.cancel()
    blocking.release.set()
    with pytest.raises(asyncio.CancelledError):
        await close_task

    assert blocking.close_calls == 1
    assert other.close_calls == 1
    await pool.close()
    assert blocking.close_calls == 1
    assert other.close_calls == 1


@pytest.mark.asyncio
async def test_session_close_finishes_base_cleanup_before_propagating_cancellation() -> None:
    profile = ModelProfile("openai", "planning", "OPENAI_API_KEY", "high")
    blocking = _BlockingCloseModel("planning")
    pool = create_runtime_model_pool(
        {stage: profile for stage in MODEL_STAGES},
        environ={"OPENAI_API_KEY": "secret"},
        existing_models={profile: blocking},
    )
    base_close_calls = 0

    async def close_base() -> None:
        nonlocal base_close_calls
        base_close_calls += 1

    session = SimpleNamespace(models=pool)
    close_task = asyncio.create_task(_close_profiled_session(cast(Any, session), close_base))
    await blocking.started.wait()
    close_task.cancel()
    blocking.release.set()
    with pytest.raises(asyncio.CancelledError):
        await close_task

    assert blocking.close_calls == 1
    assert base_close_calls == 1


def test_stage_model_provenance_preserves_created_adapter_identity() -> None:
    profile = ModelProfile("openai", "configured-model", "OPENAI_API_KEY", "high")
    runtime = _FakeRuntimeModel("runtime-model")
    pool = create_runtime_model_pool(
        {stage: profile for stage in MODEL_STAGES},
        environ={"OPENAI_API_KEY": "secret"},
        existing_models={profile: runtime},
    )

    provenance = _stage_model_provenance(pool)

    assert provenance.provider == "fixture-adapter"
    assert provenance.model == "runtime-model"
    assert provenance.sdk_version == "test-sdk"


def test_stage_report_keeps_per_stage_and_aggregate_usage_without_creating_unused_clients() -> None:
    profile = ModelProfile("openai", "gpt-5.1", "OPENAI_API_KEY", "high")
    pool = create_runtime_model_pool(
        {stage: profile for stage in MODEL_STAGES},
        environ={"OPENAI_API_KEY": "secret"},
        factory=lambda *args, **kwargs: _FakeRuntimeModel("shared"),
    )
    planning = pool.model(ModelStage.PLANNING).usage
    repair = pool.model(ModelStage.REPAIR).usage
    planning.turns = 2
    planning.input_tokens = 10
    planning.input_tokens_observed = True
    planning.total_tokens = 15
    planning.total_tokens_observed = True
    planning.cached_input_tokens = 6
    planning.cached_input_tokens_observed = True
    planning.cache_write_tokens = 2
    planning.cache_write_tokens_observed = True
    planning.reasoning_output_tokens = 3
    planning.reasoning_output_tokens_observed = True
    planning.latency_seconds = 0.5
    repair.turns = 1
    repair.input_tokens = 7
    repair.input_tokens_observed = True
    repair.total_tokens = 9
    repair.total_tokens_observed = True
    repair.cost_usd = 0.25
    repair.cost_observed = True
    repair.cached_input_tokens = 3
    repair.cached_input_tokens_observed = True
    repair.cache_write_tokens = 1
    repair.cache_write_tokens_observed = True
    repair.reasoning_output_tokens = 1
    repair.reasoning_output_tokens_observed = True
    repair.latency_seconds = 0.2

    report = pool.report_payload()
    stages = report["stages"]
    aggregate = report["aggregate"]

    assert isinstance(stages, dict)
    assert isinstance(aggregate, dict)
    assert stages["planning"]["turns"] == 2
    assert stages["planning"]["cached_input_tokens"] == 6
    assert stages["planning"]["cache_write_tokens"] == 2
    assert stages["planning"]["cache_read_ratio"] == 0.6
    assert stages["planning"]["reasoning_output_tokens"] == 3
    assert stages["repair"]["cost_usd"] == 0.25
    assert stages["final_review"]["client_created"] is False
    assert aggregate["turns"] == 3
    assert aggregate["input_tokens"] == 17
    assert aggregate["cached_input_tokens"] == 9
    assert aggregate["cache_write_tokens"] == 3
    assert aggregate["cache_read_ratio"] == 9 / 17
    assert aggregate["reasoning_output_tokens"] == 4
    assert aggregate["total_tokens"] == 24
    assert aggregate["cost_usd"] == 0.25
    assert pool.owned_models() == ()


def test_authoring_stage_model_owner_follows_extension_wrapper_without_provider_knowledge() -> None:
    class _Inner:
        def __init__(self) -> None:
            self._model = object()

    class _Wrapper:
        def __init__(self, inner: object) -> None:
            self._inner = inner

    inner = _Inner()
    assert _authoring_model_owner(_Wrapper(inner)) is inner


def test_cache_ratio_is_unknown_when_any_observed_turn_lacks_cache_details() -> None:
    profile = ModelProfile("openai", "gpt-5.1", "OPENAI_API_KEY", "high")
    pool = create_runtime_model_pool(
        {stage: profile for stage in MODEL_STAGES},
        environ={"OPENAI_API_KEY": "secret"},
        factory=lambda *args, **kwargs: _FakeRuntimeModel("shared"),
    )
    usage = pool.model(ModelStage.PLANNING).usage
    usage.turns = 2
    usage.input_tokens = 20
    usage.input_tokens_observed = True
    usage.cached_input_tokens = 8
    usage.cached_input_tokens_observed = True
    usage.cached_input_tokens_complete = False

    report = pool.report_payload()
    stages = cast(dict[str, dict[str, object]], report["stages"])
    aggregate = cast(dict[str, object], report["aggregate"])

    assert stages["planning"]["cached_input_tokens"] is None
    assert stages["planning"]["cache_read_ratio"] is None
    assert aggregate["cached_input_tokens"] is None
    assert aggregate["cache_read_ratio"] is None

