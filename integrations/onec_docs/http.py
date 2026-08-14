from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, cast
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


@dataclass(frozen=True, slots=True)
class HttpResponse:
    url: str
    status: int
    headers: Mapping[str, str]
    body: bytes


class DocumentationHttpTransport(Protocol):
    async def get(self, url: str, *, timeout_seconds: float, max_bytes: int) -> HttpResponse: ...


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Any,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        del req, fp, code, msg, headers, newurl


class UrllibDocumentationTransport:
    """Small bounded HTTP transport with redirects left to the provider for revalidation."""

    async def get(self, url: str, *, timeout_seconds: float, max_bytes: int) -> HttpResponse:
        return await asyncio.to_thread(_get_sync, url, timeout_seconds, max_bytes)


def _get_sync(url: str, timeout_seconds: float, max_bytes: int) -> HttpResponse:
    opener = build_opener(_NoRedirect())
    request = Request(
        url,
        headers={
            "User-Agent": "1c-ai-agent-docs/1",
            "Accept": "text/html,application/xhtml+xml",
        },
        method="GET",
    )
    try:
        response = opener.open(request, timeout=timeout_seconds)
    except HTTPError as exc:
        body = _read_bounded(exc, max_bytes)
        return HttpResponse(exc.geturl(), exc.code, dict(exc.headers.items()), body)
    except URLError:
        raise
    with response:
        return HttpResponse(
            response.geturl(),
            int(response.status),
            dict(response.headers.items()),
            _read_bounded(response, max_bytes),
        )


def _read_bounded(response: Any, max_bytes: int) -> bytes:
    data = cast(bytes, response.read(max_bytes + 1))
    if len(data) > max_bytes:
        raise ValueError("documentation response exceeds byte budget")
    return data


__all__ = ["DocumentationHttpTransport", "HttpResponse", "UrllibDocumentationTransport"]
