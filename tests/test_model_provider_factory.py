from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

import integrations.llm.deepseek.adapter as deepseek_adapter
from integrations.llm import RuntimeModel, create_runtime_model, provider_spec


class _OwnedDeepSeekClient:
    def __init__(self) -> None:
        self.chat = SimpleNamespace(completions=SimpleNamespace())
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


def test_provider_registry_scopes_proxy_policy() -> None:
    openai = provider_spec(" OPENAI ")
    deepseek = provider_spec("DeepSeek")

    assert openai.proxy_env == "OPENAI_PROXY_URL"
    assert openai.transport_policy == "provider-explicit-proxy"
    assert deepseek.proxy_env is None
    assert deepseek.transport_policy == "direct"
    assert deepseek.default_api_key_env == "DEEPSEEK_API_KEY"

    with pytest.raises(ValueError, match="unsupported model provider"):
        provider_spec("unknown")


@pytest.mark.asyncio
async def test_deepseek_factory_does_not_inspect_openai_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _OwnedDeepSeekClient()
    seen: list[str] = []

    def build(api_key: str) -> Any:
        seen.append(api_key)
        return fake

    monkeypatch.setattr(deepseek_adapter, "_build_client", build)
    model = create_runtime_model(
        "deepseek",
        "deepseek-v4-pro",
        api_key_env="DEEPSEEK_API_KEY",
        reasoning_effort=None,
        environ={
            "DEEPSEEK_API_KEY": "deepseek-private",
            "OPENAI_PROXY_URL": "definitely-not-a-valid-proxy",
        },
    )

    assert cast(RuntimeModel, model).provenance().provider == "deepseek-chat-completions"
    assert seen == ["deepseek-private"]
    await model.close()
    assert fake.closed == 1


def test_unknown_provider_fails_before_credentials_or_transport() -> None:
    with pytest.raises(ValueError, match="unsupported model provider"):
        create_runtime_model(
            "not-registered",
            "model",
            api_key_env="MISSING_KEY",
            reasoning_effort=None,
            environ={},
        )


def test_openai_factory_keeps_openai_proxy_validation_provider_scoped() -> None:
    with pytest.raises(ValueError, match="OPENAI_PROXY_URL"):
        create_runtime_model(
            "openai",
            "gpt-test",
            api_key_env="OPENAI_API_KEY",
            reasoning_effort=None,
            environ={
                "OPENAI_API_KEY": "private",
                "OPENAI_PROXY_URL": "ftp://invalid.example.com",
            },
        )
