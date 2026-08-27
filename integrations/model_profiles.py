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
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_output_tokens: int = 0
    input_tokens_observed: bool = False
    output_tokens_observed: bool = False
    total_tokens_observed: bool = False
    cost_observed: bool = False
    cached_input_tokens_observed: bool = False
    cache_write_tokens_observed: bool = False
    reasoning_output_tokens_observed: bool = False
    input_tokens_complete: bool = True
    cached_input_tokens_complete: bool = True
    cache_write_tokens_complete: bool = True
    reasoning_output_tokens_complete: bool = True
    latency_seconds: float = 0.0

    def record_missing_result(self) -> None:
        self.input_tokens_complete = False
        self.cached_input_tokens_complete = False
        self.cache_write_tokens_complete = False
        self.reasoning_output_tokens_complete = False

    def record_result(self, result: ModelTurnResult) -> None:
        usage = result.usage
        if usage is None:
            self.record_missing_result()
            return
        if usage.input_tokens is None:
            self.input_tokens_complete = False
        else:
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
        if usage.cached_input_tokens is None:
            self.cached_input_tokens_complete = False
        else:
            self.cached_input_tokens += usage.cached_input_tokens
            self.cached_input_tokens_observed = True
        if usage.cache_write_tokens is None:
            self.cache_write_tokens_complete = False
        else:
            self.cache_write_tokens += usage.cache_write_tokens
            self.cache_write_tokens_observed = True
        if usage.reasoning_output_tokens is None:
            self.reasoning_output_tokens_complete = False
        else:
            self.reasoning_output_tokens += usage.reasoning_output_tokens
            self.reasoning_output_tokens_observed = True

    def merge(self, other: ModelStageUsage) -> None:
        self.turns += other.turns
        self.latency_seconds += other.latency_seconds
        for value_name, observed_name in (
            ("input_tokens", "input_tokens_observed"),
            ("output_tokens", "output_tokens_observed"),
            ("total_tokens", "total_tokens_observed"),
            ("cost_usd", "cost_observed"),
            ("cached_input_tokens", "cached_input_tokens_observed"),
            ("cache_write_tokens", "cache_write_tokens_observed"),
            ("reasoning_output_tokens", "reasoning_output_tokens_observed"),
        ):
            if getattr(other, observed_name):
                setattr(
                    self,
                    value_name,
                    getattr(self, value_name) + getattr(other, value_name),
                )
                setattr(self, observed_name, True)
        if other.turns:
            self.input_tokens_complete = (
                self.input_tokens_complete and other.input_tokens_complete
            )
            self.cached_input_tokens_complete = (
                self.cached_input_tokens_complete and other.cached_input_tokens_complete
            )
            self.cache_write_tokens_complete = (
                self.cache_write_tokens_complete and other.cache_write_tokens_complete
            )
            self.reasoning_output_tokens_complete = (
                self.reasoning_output_tokens_complete
                and other.reasoning_output_tokens_complete
            )

    def usage_payload(self) -> dict[str, object]:
        cached_input_tokens = (
            self.cached_input_tokens
            if self.cached_input_tokens_observed and self.cached_input_tokens_complete
            else None
        )
        cache_write_tokens = (
            self.cache_write_tokens
            if self.cache_write_tokens_observed and self.cache_write_tokens_complete
            else None
        )
        reasoning_output_tokens = (
            self.reasoning_output_tokens
            if self.reasoning_output_tokens_observed
            and self.reasoning_output_tokens_complete
            else None
        )
        cache_read_ratio = (
            cached_input_tokens / self.input_tokens
            if cached_input_tokens is not None
            and self.input_tokens_observed
            and self.input_tokens_complete
            and self.input_tokens > 0
            else None
        )
        return {
            "turns": self.turns,
            "input_tokens": self.input_tokens if self.input_tokens_observed else None,
            "cached_input_tokens": cached_input_tokens,
            "cache_write_tokens": cache_write_tokens,
            "cache_read_ratio": cache_read_ratio,
            "output_tokens": self.output_tokens if self.output_tokens_observed else None,
            "reasoning_output_tokens": reasoning_output_tokens,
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
        except asyncio.CancelledError:
            self.usage.record_missing_result()
            raise
        except Exception:  # noqa: BLE001
            self.usage.record_missing_result()
            raise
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
            aggregate.merge(usage)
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
