from __future__ import annotations

import importlib
import os
import re
import ssl
from collections.abc import Mapping
from typing import Any, cast
from urllib.parse import urlsplit

from openai import APIConnectionError, OpenAIError

from .adapter import (
    OPENAI_SDK_VERSION,
    OpenAIResponsesSettings,
)
from .adapter import (
    OpenAIResponsesModel as _BaseOpenAIResponsesModel,
)

OPENAI_PROXY_ENV = "OPENAI_PROXY_URL"
_MAX_PROXY_URL_CHARS = 4096
_PROXY_SCHEMES = frozenset({"http", "https"})
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_PROXY_AUTH_STATUS = re.compile(r"(?<!\d)407(?!\d)")
_TRANSPORT_MODULE_PREFIXES = ("httpx", "httpcore")


class _ProxyAuthenticationError(OpenAIError):
    status_code = 401


class _ProxyResponsesResource:
    def __init__(self, resource: Any) -> None:
        self._resource = resource

    async def create(self, **kwargs: Any) -> object:
        try:
            return cast(object, await self._resource.create(**kwargs))
        except OpenAIError as exc:
            if _is_proxy_authentication_failure(exc):
                raise _ProxyAuthenticationError("OpenAI proxy authentication failed") from None
            raise


class _ProxyClient:
    def __init__(self, client: Any) -> None:
        self._client = client
        self.responses = _ProxyResponsesResource(client.responses)

    async def close(self) -> None:
        await self._client.close()


class OpenAIResponsesModel(_BaseOpenAIResponsesModel):
    """Public OpenAI adapter with provider-owned explicit proxy routing."""

    def __init__(
        self,
        settings: OpenAIResponsesSettings,
        *,
        environ: Mapping[str, str] | None = None,
        client: Any | None = None,
    ) -> None:
        self._explicit_proxy_client: Any | None = None
        if client is not None:
            super().__init__(settings, environ=environ, client=client)
            return

        environment = dict(os.environ if environ is None else environ)
        proxy_url = _proxy_url(environment)
        if proxy_url is None:
            super().__init__(settings, environ=environment)
            return

        api_key = environment.get(settings.api_key_env, "").strip()
        if not api_key:
            raise ValueError(f"OpenAI credential is missing from {settings.api_key_env}")
        proxy_client = _build_proxy_client(api_key, proxy_url, environment=environment)
        super().__init__(settings, client=proxy_client)
        self._explicit_proxy_client = proxy_client

    async def close(self) -> None:
        proxy_client = self._explicit_proxy_client
        if proxy_client is None:
            await super().close()
            return
        await proxy_client.close()
        self._explicit_proxy_client = None
        await super().close()


def _proxy_url(environment: Mapping[str, str]) -> str | None:
    if OPENAI_PROXY_ENV not in environment:
        return None
    raw = environment[OPENAI_PROXY_ENV]
    if not isinstance(raw, str):
        raise _invalid_proxy()
    value = raw.strip()
    if (
        not value
        or len(value) > _MAX_PROXY_URL_CHARS
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
        or _has_invalid_percent_escape(value)
    ):
        raise _invalid_proxy()
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise _invalid_proxy() from None
    del port
    if (
        parsed.scheme.casefold() not in _PROXY_SCHEMES
        or not parsed.netloc
        or parsed.hostname is None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or ("@" in parsed.netloc and not parsed.username)
    ):
        raise _invalid_proxy()
    return value


def _has_invalid_percent_escape(value: str) -> bool:
    index = 0
    while index < len(value):
        if value[index] != "%":
            index += 1
            continue
        if (
            index + 2 >= len(value)
            or value[index + 1] not in _HEX_DIGITS
            or value[index + 2] not in _HEX_DIGITS
        ):
            return True
        index += 3
    return False


def _invalid_proxy() -> ValueError:
    return ValueError(f"{OPENAI_PROXY_ENV} must be a valid non-empty HTTP/HTTPS proxy URL")


def _is_proxy_authentication_failure(exc: OpenAIError) -> bool:
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending and len(seen) < 8:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        status_code = getattr(current, "status_code", None)
        response = getattr(current, "response", None)
        response_status = getattr(response, "status_code", None)
        if status_code == 407 or response_status == 407:
            return True
        if (
            status_code is None
            and response_status is None
            and _is_transport_exception(current)
            and _contains_proxy_auth_status(current)
        ):
            return True
        cause = current.__cause__
        context = current.__context__
        if cause is not None:
            pending.append(cause)
        if context is not None:
            pending.append(context)
    return False


def _is_transport_exception(exc: BaseException) -> bool:
    return isinstance(exc, APIConnectionError) or exc.__class__.__module__.startswith(
        _TRANSPORT_MODULE_PREFIXES
    )


def _contains_proxy_auth_status(exc: BaseException) -> bool:
    try:
        text = str(exc)
    except Exception:  # noqa: BLE001 - only a bounded status marker is inspected
        return False
    return _PROXY_AUTH_STATUS.search(text) is not None


def _build_proxy_client(
    api_key: str,
    proxy_url: str,
    *,
    environment: Mapping[str, str] | None = None,
) -> Any:
    openai = importlib.import_module("openai")
    version = getattr(openai, "__version__", None)
    if version != OPENAI_SDK_VERSION:
        raise RuntimeError(
            f"OpenAI SDK version mismatch: expected {OPENAI_SDK_VERSION}, got {version!r}"
        )
    client_type = getattr(openai, "AsyncOpenAI", None)
    http_client_type = getattr(openai, "DefaultAsyncHttpxClient", None)
    if client_type is None or http_client_type is None:
        raise RuntimeError("pinned OpenAI SDK does not expose the required async HTTP client")
    try:
        http_options: dict[str, Any] = {"proxy": proxy_url, "trust_env": False}
        tls_context = _proxy_tls_context(environment or {})
        if tls_context is not None:
            http_options["verify"] = tls_context
        http_client = http_client_type(**http_options)
        client = client_type(
            api_key=api_key,
            max_retries=0,
            http_client=http_client,
        )
        return _ProxyClient(client)
    except Exception:  # noqa: BLE001 - provider transport errors may contain proxy userinfo
        raise ValueError("OpenAI explicit proxy configuration could not be applied") from None


def _proxy_tls_context(environment: Mapping[str, str]) -> ssl.SSLContext | None:
    cert_file = environment.get("SSL_CERT_FILE", "").strip() or None
    cert_dir = environment.get("SSL_CERT_DIR", "").strip() or None
    if cert_file is None and cert_dir is None:
        return None
    return ssl.create_default_context(cafile=cert_file, capath=cert_dir)


__all__ = ["OPENAI_PROXY_ENV", "OpenAIResponsesModel"]
