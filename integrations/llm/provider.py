from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from tools.model import DEFAULT_MODEL_CONTROLS, ModelControls, ModelRequest, ModelTurnResult


class ModelProvenance(Protocol):
    @property
    def provider(self) -> str: ...

    @property
    def sdk_version(self) -> str: ...

    @property
    def model(self) -> str: ...


class RuntimeModel(Protocol):
    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult: ...

    def provenance(self) -> ModelProvenance: ...

    async def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    name: str
    default_model: str
    default_api_key_env: str
    proxy_env: str | None
    reasoning_efforts: frozenset[str]

    @property
    def transport_policy(self) -> str:
        return "direct" if self.proxy_env is None else "provider-explicit-proxy"


_PROVIDER_SPECS = {
    "openai": ProviderSpec(
        "openai",
        "gpt-5.1",
        "OPENAI_API_KEY",
        "OPENAI_PROXY_URL",
        frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"}),
    ),
    "deepseek": ProviderSpec(
        "deepseek",
        "deepseek-v4-pro",
        "DEEPSEEK_API_KEY",
        None,
        frozenset({"none", "low", "medium", "high", "xhigh", "max"}),
    ),
}


def provider_spec(provider: str) -> ProviderSpec:
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("provider must be a non-empty string")
    normalized = provider.strip().casefold()
    try:
        return _PROVIDER_SPECS[normalized]
    except KeyError:
        raise ValueError(f"unsupported model provider: {normalized}") from None


def create_runtime_model(
    provider: str,
    model: str,
    *,
    api_key_env: str,
    reasoning_effort: str | None,
    environ: Mapping[str, str] | None = None,
) -> RuntimeModel:
    spec = provider_spec(provider)
    if spec.name == "openai":
        from .openai import OpenAIResponsesModel, OpenAIResponsesSettings

        return OpenAIResponsesModel(
            OpenAIResponsesSettings(
                model,
                api_key_env=api_key_env,
                reasoning_effort=reasoning_effort,
            ),
            environ=environ,
        )
    if spec.name == "deepseek":
        from .deepseek import DeepSeekChatModel, DeepSeekChatSettings

        return DeepSeekChatModel(
            DeepSeekChatSettings(
                model,
                api_key_env=api_key_env,
                reasoning_effort=reasoning_effort,
            ),
            environ=environ,
        )
    raise AssertionError("registered model provider has no factory")


__all__ = [
    "ModelProvenance",
    "ProviderSpec",
    "RuntimeModel",
    "create_runtime_model",
    "provider_spec",
]
