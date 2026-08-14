from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
from http.client import HTTPResponse as StdlibHttpResponse
from time import monotonic
from typing import Protocol
from urllib.parse import urlsplit


@dataclass(frozen=True, slots=True)
class HttpResponse:
    url: str
    status: int
    headers: Mapping[str, str]
    body: bytes


class DocumentationHttpTransport(Protocol):
    async def get(self, url: str, *, timeout_seconds: float, max_bytes: int) -> HttpResponse: ...


class UrllibDocumentationTransport:
    """Compatibility-named stdlib HTTPS transport with a terminating total deadline."""

    async def get(self, url: str, *, timeout_seconds: float, max_bytes: int) -> HttpResponse:
        return await asyncio.to_thread(_get_sync, url, timeout_seconds, max_bytes)


def _get_sync(url: str, timeout_seconds: float, max_bytes: int) -> HttpResponse:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("documentation transport received a malformed URL") from exc
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("documentation transport requires a canonical HTTPS URL")

    deadline = monotonic() + timeout_seconds
    connection = HTTPSConnection(parsed.hostname, port or 443, timeout=_remaining(deadline))
    try:
        connection.connect()
        _set_socket_timeout(connection, deadline)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"
        connection.request(
            "GET",
            target,
            headers={
                "User-Agent": "1c-ai-agent-docs/1",
                "Accept": "text/html,application/xhtml+xml",
                "Connection": "close",
            },
        )
        _set_socket_timeout(connection, deadline)
        response = connection.getresponse()
        body = _read_bounded(response, connection, max_bytes, deadline)
        return HttpResponse(
            url,
            int(response.status),
            {key: value for key, value in response.getheaders()},
            body,
        )
    finally:
        connection.close()


def _read_bounded(
    response: StdlibHttpResponse,
    connection: HTTPSConnection,
    max_bytes: int,
    deadline: float,
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        _set_socket_timeout(connection, deadline)
        remaining_capacity = max_bytes + 1 - total
        if remaining_capacity <= 0:
            raise ValueError("documentation response exceeds byte budget")
        chunk = response.read(min(64 * 1024, remaining_capacity))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("documentation response exceeds byte budget")
    return b"".join(chunks)


def _set_socket_timeout(connection: HTTPSConnection, deadline: float) -> None:
    timeout = _remaining(deadline)
    if connection.sock is None:
        raise HTTPException("documentation HTTPS connection has no active socket")
    connection.sock.settimeout(timeout)


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("documentation total request deadline exceeded")
    return remaining


__all__ = ["DocumentationHttpTransport", "HttpResponse", "UrllibDocumentationTransport"]
