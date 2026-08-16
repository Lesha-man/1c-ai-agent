from __future__ import annotations

import importlib
import os
from collections.abc import Mapping
from typing import Any, cast
from urllib.parse import urlsplit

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
        proxy_client = _build_proxy_client(api_key, proxy_url)
        super().__init__(settings, client=proxy_client)
        self._explicit_proxy_client = proxy_client

    async def close(self) -> None:
        proxy_client = self._explicit_proxy_client
        if proxy_client is None:
            await super().close()
            return
        self._explicit_proxy_client = None
        await super().close()
        await proxy_client.close()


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


def _build_proxy_client(api_key: str, proxy_url: str) -> Any:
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
        http_client = http_client_type(proxy=proxy_url, trust_env=False)
        return cast(
            Any,
            client_type(
                api_key=api_key,
                max_retries=0,
                http_client=http_client,
            ),
        )
    except Exception:  # noqa: BLE001 - provider transport errors may contain proxy userinfo
        raise ValueError("OpenAI explicit proxy configuration could not be applied") from None


__all__ = ["OPENAI_PROXY_ENV", "OpenAIResponsesModel"]
