from __future__ import annotations

import asyncio
import importlib
import ssl
from types import SimpleNamespace
from typing import Any, cast

import pytest
from openai import OpenAIError

import integrations.llm.openai.adapter as adapter_module
import integrations.llm.openai.proxy as proxy_module
from integrations.llm.openai import OPENAI_PROXY_ENV, OpenAIResponsesModel, OpenAIResponsesSettings
from tools.model import (
    ContextSegment,
    ContextSegmentKind,
    JsonProperty,
    JsonSchema,
    JsonType,
    ModelFailureKind,
    ModelRequest,
)


class _FakeClient:
    def __init__(self) -> None:
        self.responses = SimpleNamespace()
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


class _FailOnceClient(_FakeClient):
    async def close(self) -> None:
        self.closed += 1
        if self.closed == 1:
            raise RuntimeError("synthetic close failure")


class _CancelOnceClient(_FakeClient):
    async def close(self) -> None:
        self.closed += 1
        if self.closed == 1:
            raise asyncio.CancelledError


class _Proxy407Error(OpenAIError):
    status_code = 407


class _NotFoundModel407(OpenAIError):
    status_code = 404


class _Proxy407Responses:
    def __init__(self) -> None:
        self.calls = 0

    async def create(self, **kwargs: Any) -> object:
        del kwargs
        self.calls += 1
        raise _Proxy407Error("proxy 407 user:secret")


class _Proxy407Client:
    def __init__(self) -> None:
        self.responses = _Proxy407Responses()
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


def _request() -> ModelRequest:
    return ModelRequest(
        request_id="proxy-request",
        segments=(
            ContextSegment(
                "goal",
                ContextSegmentKind.USER_GOAL,
                "Return a structured result.",
            ),
        ),
        output_schema=JsonSchema(
            JsonType.OBJECT,
            properties=(JsonProperty("result", JsonSchema(JsonType.STRING, max_length=16)),),
            max_properties=1,
        ),
    )


@pytest.mark.asyncio
async def test_openai_without_proxy_preserves_existing_client_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeClient()
    seen: list[str] = []

    def build(api_key: str) -> _FakeClient:
        seen.append(api_key)
        return fake

    monkeypatch.setattr(adapter_module, "_build_client", build)
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model"),
        environ={"OPENAI_API_KEY": "private-key"},
    )

    await model.close()

    assert seen == ["private-key"]
    assert fake.closed == 1


@pytest.mark.asyncio
async def test_openai_proxy_uses_complete_authenticated_url_and_owns_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeClient()
    proxy = "http://user:p%40ss%3Aword@proxy.example.com:8080"
    seen: list[tuple[str, str]] = []

    def build(
        api_key: str,
        proxy_url: str,
        *,
        environment: Any = None,
    ) -> _FakeClient:
        del environment
        seen.append((api_key, proxy_url))
        return fake

    monkeypatch.setattr(proxy_module, "_build_proxy_client", build)
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model"),
        environ={
            "OPENAI_API_KEY": "private-key",
            OPENAI_PROXY_ENV: proxy,
        },
    )

    await model.close()
    await model.close()

    assert seen == [("private-key", proxy)]
    assert fake.closed == 1
    assert proxy not in repr(model.provenance())
    assert "p%40ss" not in repr(model.provenance())


@pytest.mark.asyncio
async def test_openai_proxy_close_can_be_retried_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FailOnceClient()

    def build(
        api_key: str,
        proxy_url: str,
        *,
        environment: Any = None,
    ) -> _FailOnceClient:
        del api_key, proxy_url, environment
        return fake

    monkeypatch.setattr(proxy_module, "_build_proxy_client", build)
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model"),
        environ={
            "OPENAI_API_KEY": "private-key",
            OPENAI_PROXY_ENV: "https://proxy.example.com:8443",
        },
    )

    with pytest.raises(RuntimeError, match="synthetic close failure"):
        await model.close()
    await model.close()
    await model.close()

    assert fake.closed == 2


@pytest.mark.asyncio
async def test_openai_proxy_close_can_be_retried_after_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _CancelOnceClient()

    def build(
        api_key: str,
        proxy_url: str,
        *,
        environment: Any = None,
    ) -> _CancelOnceClient:
        del api_key, proxy_url, environment
        return fake

    monkeypatch.setattr(proxy_module, "_build_proxy_client", build)
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model"),
        environ={
            "OPENAI_API_KEY": "private-key",
            OPENAI_PROXY_ENV: "https://proxy.example.com:8443",
        },
    )

    with pytest.raises(asyncio.CancelledError):
        await model.close()
    await model.close()

    assert fake.closed == 2


@pytest.mark.parametrize(
    "proxy",
    [
        "",
        "   ",
        "ftp://user:secret@proxy.example.com:21",
        "http://user:secret@",
        "http://:secret@proxy.example.com:8080",
        "http://user:secret@proxy.example.com:not-a-port",
        "http://user:%ZZsecret@proxy.example.com:8080",
        "http://user:secret@proxy.example.com:8080/path",
        "http://user:secret@proxy.example.com:8080?query=secret",
        "http://user:secret@proxy.example.com:8080#secret",
    ],
)
def test_invalid_openai_proxy_fails_before_client_and_redacts_value(
    monkeypatch: pytest.MonkeyPatch,
    proxy: str,
) -> None:
    def build(
        api_key: str,
        proxy_url: str,
        *,
        environment: Any = None,
    ) -> _FakeClient:
        del api_key, proxy_url, environment
        raise AssertionError("invalid proxy must fail before SDK client construction")

    monkeypatch.setattr(proxy_module, "_build_proxy_client", build)

    with pytest.raises(ValueError) as raised:
        OpenAIResponsesModel(
            OpenAIResponsesSettings("model"),
            environ={
                "OPENAI_API_KEY": "private-key",
                OPENAI_PROXY_ENV: proxy,
            },
        )

    assert OPENAI_PROXY_ENV in str(raised.value)
    assert "secret" not in str(raised.value)
    assert proxy not in str(raised.value) or not proxy


def test_explicit_proxy_requires_openai_credential_before_sdk_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def build(
        api_key: str,
        proxy_url: str,
        *,
        environment: Any = None,
    ) -> _FakeClient:
        nonlocal called
        del api_key, proxy_url, environment
        called = True
        return _FakeClient()

    monkeypatch.setattr(proxy_module, "_build_proxy_client", build)

    with pytest.raises(ValueError, match="OpenAI credential is missing"):
        OpenAIResponsesModel(
            OpenAIResponsesSettings("model"),
            environ={OPENAI_PROXY_ENV: "https://proxy.example.com:8443"},
        )

    assert called is False


@pytest.mark.asyncio
async def test_proxy_authentication_failure_is_terminal_and_sanitized() -> None:
    assert (
        proxy_module._is_proxy_authentication_failure(
            _NotFoundModel407("requested model-407 does not exist")
        )
        is False
    )

    raw = _Proxy407Client()
    client = proxy_module._ProxyClient(raw)
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings(
            "model",
            max_transport_retries=2,
            retry_backoff_seconds=0.001,
        ),
        client=client,
    )

    result = await model.invoke(_request())
    await client.close()

    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.AUTHENTICATION
    assert raw.responses.calls == 1
    assert "secret" not in result.failure.message
    assert raw.closed == 1


@pytest.mark.asyncio
async def test_proxy_builder_injects_sdk_http_client_and_disables_ambient_proxy_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_http: list[dict[str, Any]] = []
    seen_openai: list[dict[str, Any]] = []

    class FakeHttpClient:
        pass

    class FakeOpenAIClient(_FakeClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__()
            seen_openai.append(dict(kwargs))

    def http_client_type(**kwargs: Any) -> FakeHttpClient:
        seen_http.append(dict(kwargs))
        return FakeHttpClient()

    fake_module = SimpleNamespace(
        __version__=adapter_module.OPENAI_SDK_VERSION,
        AsyncOpenAI=FakeOpenAIClient,
        DefaultAsyncHttpxClient=http_client_type,
    )
    monkeypatch.setattr(importlib, "import_module", lambda name: fake_module)

    proxy = "https://proxy.example.com:8443"
    client = proxy_module._build_proxy_client("private-key", proxy, environment={})
    await client.close()

    assert seen_http == [{"proxy": proxy, "trust_env": False}]
    assert len(seen_openai) == 1
    assert seen_openai[0]["api_key"] == "private-key"
    assert seen_openai[0]["max_retries"] == 0
    assert isinstance(seen_openai[0]["http_client"], FakeHttpClient)


@pytest.mark.asyncio
async def test_proxy_builder_preserves_explicit_environment_ca_trust(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_http: list[dict[str, Any]] = []
    seen_openai: list[dict[str, Any]] = []
    seen_tls: list[tuple[str | None, str | None]] = []
    context = cast(ssl.SSLContext, object())

    class FakeHttpClient:
        pass

    class FakeOpenAIClient(_FakeClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__()
            seen_openai.append(dict(kwargs))

    def http_client_type(**kwargs: Any) -> FakeHttpClient:
        seen_http.append(dict(kwargs))
        return FakeHttpClient()

    def create_default_context(
        *,
        purpose: ssl.Purpose = ssl.Purpose.SERVER_AUTH,
        cafile: str | None = None,
        capath: str | None = None,
        cadata: Any = None,
    ) -> ssl.SSLContext:
        del purpose, cadata
        seen_tls.append((cafile, capath))
        return context

    fake_module = SimpleNamespace(
        __version__=adapter_module.OPENAI_SDK_VERSION,
        AsyncOpenAI=FakeOpenAIClient,
        DefaultAsyncHttpxClient=http_client_type,
    )
    monkeypatch.setattr(importlib, "import_module", lambda name: fake_module)
    monkeypatch.setattr(ssl, "create_default_context", create_default_context)

    client = proxy_module._build_proxy_client(
        "private-key",
        "https://proxy.example.com:8443",
        environment={
            "SSL_CERT_FILE": "C:/certs/company-ca.pem",
            "SSL_CERT_DIR": "C:/certs",
        },
    )
    await client.close()

    assert seen_tls == [("C:/certs/company-ca.pem", "C:/certs")]
    assert seen_http == [
        {
            "proxy": "https://proxy.example.com:8443",
            "trust_env": False,
            "verify": context,
        }
    ]
    assert len(seen_openai) == 1


def test_proxy_builder_sanitizes_sdk_transport_constructor_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxy = "http://user:secret@proxy.example.com:8080"

    def failing_http_client(**kwargs: Any) -> object:
        raise RuntimeError(f"failed to parse {kwargs['proxy']}")

    fake_module = SimpleNamespace(
        __version__=adapter_module.OPENAI_SDK_VERSION,
        AsyncOpenAI=object,
        DefaultAsyncHttpxClient=failing_http_client,
    )
    monkeypatch.setattr(importlib, "import_module", lambda name: fake_module)

    with pytest.raises(ValueError) as raised:
        proxy_module._build_proxy_client("private-key", proxy, environment={})

    assert proxy not in str(raised.value)
    assert "secret" not in str(raised.value)
    assert "private-key" not in str(raised.value)


@pytest.mark.asyncio
async def test_pinned_sdk_can_construct_explicit_proxy_without_network_request() -> None:
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings("model"),
        environ={
            "OPENAI_API_KEY": "non-secret-test-key",
            OPENAI_PROXY_ENV: "http://127.0.0.1:65535",
        },
    )

    await model.close()
