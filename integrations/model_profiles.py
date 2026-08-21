from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from dataclasses import dataclass
from time import monotonic
from typing import Protocol

from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    MODEL_STAGES,
    ModelControls,
    ModelRequest,
    ModelStage,
    ModelTurnResult,
)

from .llm import ModelProvenance, RuntimeModel, create_runtime_model, provider_spec

_MAX_MODEL_ID_CHARS = 256
_MAX_ENV_NAME_CHARS = 128


@dataclass(frozen=True, slots=True)
class ModelProfile:
    """Effective non-secret model configuration for one or more runtime stages."""

    provider: str
    model: str
    api_key_env: str
    reasoning_effort: str | None = None

    def __post_init__(self) -> None:
        spec = provider_spec(self.provider)
        if not isinstance(self.model, str):
            raise TypeError("model profile model must be a string")
        model = self.model.strip()
        if not model or len(model) > _MAX_MODEL_ID_CHARS:
            raise ValueError("model profile requires a non-empty bounded model ID")
        if not isinstance(self.api_key_env, str):
            raise TypeError("model profile api_key_env must be a string")
        api_key_env = self.api_key_env.strip()
        if (
            not api_key_env
            or len(api_key_env) > _MAX_ENV_NAME_CHARS
            or any(char.isspace() for char in api_key_env)
            or "=" in api_key_env
            or "\x00" in api_key_env
        ):
            raise ValueError("model profile API-key environment name is invalid")
        reasoning = self.reasoning_effort
        if reasoning is not None:
            if not isinstance(reasoning, str):
                raise TypeError("model profile reasoning_effort must be a string or null")
            reasoning = reasoning.strip().casefold()
            if not reasoning or reasoning not in spec.reasoning_efforts:
                raise ValueError(
                    f"unsupported {spec.name} reasoning_effort: {reasoning or '<empty>'}"
                )
        object.__setattr__(self, "provider", spec.name)
        object.__setattr__(self, "model", model)
        object.__setattr__(self, "api_key_env", api_key_env)
        object.__setattr__(self, "reasoning_effort", reasoning)

    def identity_payload(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "model": self.model,
            "api_key_env": self.api_key_env,
            "reasoning_effort": self.reasoning_effort,
        }


@dataclass(slots=True)
class ModelStageUsage:
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    input_tokens_observed: bool = False
    output_tokens_observed: bool = False
    total_tokens_observed: bool = False
    cost_observed: bool = False
    latency_seconds: float = 0.0

    def record_result(self, result: ModelTurnResult) -> None:
        usage = result.usage
        if usage is None:
            return
        if usage.input_tokens is not None:
            self.input_tokens += usage.input_tokens
            self.input_tokens_observed = True
        if usage.output_tokens is not None:
            self.output_tokens += usage.output_tokens
            self.output_tokens_observed = True
        if usage.total_tokens is not None:
            self.total_tokens += usage.total_tokens
            self.total_tokens_observed = True
        if usage.cost_usd is not None:
            self.cost_usd += usage.cost_usd
            self.cost_observed = True

    def usage_payload(self) -> dict[str, object]:
        return {
            "turns": self.turns,
            "input_tokens": self.input_tokens if self.input_tokens_observed else None,
            "output_tokens": self.output_tokens if self.output_tokens_observed else None,
            "total_tokens": self.total_tokens if self.total_tokens_observed else None,
            "cost_usd": self.cost_usd if self.cost_observed else None,
            "latency_seconds": self.latency_seconds,
        }


class RuntimeModelFactory(Protocol):
    def __call__(
        self,
        provider: str,
        model: str,
        *,
        api_key_env: str,
        reasoning_effort: str | None,
        environ: Mapping[str, str] | None = None,
    ) -> RuntimeModel: ...


class StageModelGateway:
    """Provider-neutral stage identity and telemetry over a lazily owned runtime model."""

    def __init__(
        self,
        stage: ModelStage,
        profile: ModelProfile,
        pool: RuntimeModelPool,
    ) -> None:
        self.stage = stage
        self.profile = profile
        self._pool = pool
        self.usage = ModelStageUsage()

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        runtime_model = self._pool.runtime_model(self.stage)
        self.usage.turns += 1
        started = monotonic()
        try:
            result = await runtime_model.invoke(request, controls)
        finally:
            self.usage.latency_seconds += max(0.0, monotonic() - started)
        self.usage.record_result(result)
        return result

    def provenance(self) -> ModelProvenance:
        return self._pool.runtime_model(self.stage).provenance()

    async def close(self) -> None:
        """Stage gateways do not own clients; RuntimeModelPool owns shared lifecycle."""


class RuntimeModelPool:
    def __init__(
        self,
        profiles: Mapping[ModelStage, ModelProfile],
        *,
        environ: Mapping[str, str] | None = None,
        factory: RuntimeModelFactory = create_runtime_model,
        existing_models: Mapping[ModelProfile, RuntimeModel] | None = None,
    ) -> None:
        self._profiles = _normalize_profiles(profiles)
        self._environment = dict(os.environ if environ is None else environ)
        self._factory = factory
        self._models = dict(existing_models or {})
        self._closed = False
        unique_profiles = tuple(dict.fromkeys(self._profiles.values()))
        for profile in unique_profiles:
            if not self._environment.get(profile.api_key_env, "").strip():
                raise ValueError(
                    "model credential is missing from configured environment variable "
                    f"{profile.api_key_env}"
                )
        self._gateways = {
            stage: StageModelGateway(stage, self._profiles[stage], self) for stage in MODEL_STAGES
        }

    def model(self, stage: ModelStage) -> StageModelGateway:
        if not isinstance(stage, ModelStage):
            raise TypeError("model stage must be a ModelStage")
        return self._gateways[stage]

    def profile(self, stage: ModelStage) -> ModelProfile:
        if not isinstance(stage, ModelStage):
            raise TypeError("model stage must be a ModelStage")
        return self._profiles[stage]

    def created_model(self, stage: ModelStage) -> RuntimeModel | None:
        if not isinstance(stage, ModelStage):
            raise TypeError("model stage must be a ModelStage")
        return self._models.get(self._profiles[stage])

    def runtime_model(self, stage: ModelStage) -> RuntimeModel:
        if not isinstance(stage, ModelStage):
            raise TypeError("model stage must be a ModelStage")
        if self._closed:
            raise RuntimeError("runtime model pool is closed")
        profile = self._profiles[stage]
        model = self._models.get(profile)
        if model is None:
            model = self._factory(
                profile.provider,
                profile.model,
                api_key_env=profile.api_key_env,
                reasoning_effort=profile.reasoning_effort,
                environ=self._environment,
            )
            self._models[profile] = model
        return model

    def owned_models(self) -> tuple[RuntimeModel, ...]:
        seen: set[int] = set()
        owned: list[RuntimeModel] = []
        for model in self._models.values():
            identity = id(model)
            if identity not in seen:
                seen.add(identity)
                owned.append(model)
        return tuple(owned)

    def stage_gateways(self) -> tuple[StageModelGateway, ...]:
        return tuple(self._gateways[stage] for stage in MODEL_STAGES)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        errors: list[Exception] = []
        cancellation: asyncio.CancelledError | None = None
        for model in self.owned_models():
            cleanup = asyncio.create_task(model.close())
            while True:
                try:
                    await asyncio.shield(cleanup)
                    break
                except asyncio.CancelledError as exc:
                    if cancellation is None:
                        cancellation = exc
                    if cleanup.done():
                        if not cleanup.cancelled():
                            try:
                                cleanup.result()
                            except Exception as cleanup_exc:  # noqa: BLE001
                                errors.append(cleanup_exc)
                        break
                    continue
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
                    break
        if cancellation is not None:
            if errors:
                cancellation.add_note(
                    f"{len(errors)} model client close error(s) also occurred during cancellation"
                )
            raise cancellation
        if errors:
            raise RuntimeError(f"failed closing {len(errors)} owned model client(s)") from errors[0]

    def report_payload(self) -> dict[str, object]:
        stages: dict[str, object] = {}
        aggregate = ModelStageUsage()
        for stage in MODEL_STAGES:
            gateway = self._gateways[stage]
            model = self.created_model(stage)
            provenance = None if model is None else model.provenance()
            usage = gateway.usage
            stages[stage.value] = {
                "provider": gateway.profile.provider,
                "provider_adapter": None if provenance is None else provenance.provider,
                "model": gateway.profile.model,
                "reasoning_effort": gateway.profile.reasoning_effort,
                "sdk_version": None if provenance is None else provenance.sdk_version,
                "client_created": model is not None,
                **usage.usage_payload(),
            }
            aggregate.turns += usage.turns
            aggregate.latency_seconds += usage.latency_seconds
            if usage.input_tokens_observed:
                aggregate.input_tokens += usage.input_tokens
                aggregate.input_tokens_observed = True
            if usage.output_tokens_observed:
                aggregate.output_tokens += usage.output_tokens
                aggregate.output_tokens_observed = True
            if usage.total_tokens_observed:
                aggregate.total_tokens += usage.total_tokens
                aggregate.total_tokens_observed = True
            if usage.cost_observed:
                aggregate.cost_usd += usage.cost_usd
                aggregate.cost_observed = True
        return {
            "stages": stages,
            "aggregate": aggregate.usage_payload(),
        }


def create_runtime_model_pool(
    profiles: Mapping[ModelStage, ModelProfile],
    *,
    environ: Mapping[str, str] | None = None,
    factory: RuntimeModelFactory = create_runtime_model,
    existing_models: Mapping[ModelProfile, RuntimeModel] | None = None,
) -> RuntimeModelPool:
    return RuntimeModelPool(
        profiles,
        environ=environ,
        factory=factory,
        existing_models=existing_models,
    )


def _normalize_profiles(
    profiles: Mapping[ModelStage, ModelProfile],
) -> dict[ModelStage, ModelProfile]:
    result: dict[ModelStage, ModelProfile] = {}
    for key, value in profiles.items():
        if not isinstance(key, ModelStage):
            raise TypeError("model profile map keys must be ModelStage values")
        if not isinstance(value, ModelProfile):
            raise TypeError("model profile map values must be ModelProfile values")
        result[key] = value
    missing = [stage.value for stage in MODEL_STAGES if stage not in result]
    if missing:
        raise ValueError("model profile map is missing stages: " + ", ".join(missing))
    return {stage: result[stage] for stage in MODEL_STAGES}


__all__ = [
    "ModelProfile",
    "ModelStageUsage",
    "RuntimeModelPool",
    "StageModelGateway",
    "create_runtime_model_pool",
]
