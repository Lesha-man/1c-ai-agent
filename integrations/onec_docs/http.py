from __future__ import annotations

import asyncio
import json
import socket
import ssl
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from http.client import HTTPResponse as StdlibHttpResponse
from time import monotonic
from typing import Protocol, TypeAlias, cast
from urllib.parse import SplitResult, urlsplit

SocketAddress: TypeAlias = tuple[str, int] | tuple[str, int, int, int]
ResolvedAddress: TypeAlias = tuple[int, int, int, SocketAddress]
_DNS_SCRIPT = """
import json
import socket
import sys
host = sys.argv[1]
port = int(sys.argv[2])
rows = []
for family, socktype, proto, _canon, sockaddr in socket.getaddrinfo(
    host, port, 0, socket.SOCK_STREAM
):
    rows.append([family, socktype, proto, list(sockaddr)])
print(json.dumps(rows[:16]))
"""


@dataclass(frozen=True, slots=True)
class HttpResponse:
    url: str
    status: int
    headers: Mapping[str, str]
    body: bytes


class DocumentationHttpTransport(Protocol):
    async def get(self, url: str, *, timeout_seconds: float, max_bytes: int) -> HttpResponse: ...


class DocumentationResolver(Protocol):
    async def resolve(
        self,
        host: str,
        port: int,
        deadline: float,
    ) -> tuple[ResolvedAddress, ...]: ...


class SubprocessDocumentationResolver:
    """Resolve DNS in an owned subprocess that can be terminated at the total deadline."""

    async def resolve(
        self,
        host: str,
        port: int,
        deadline: float,
    ) -> tuple[ResolvedAddress, ...]:
        process = await asyncio.wait_for(
            asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                _DNS_SCRIPT,
                host,
                str(port),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            ),
            timeout=_remaining(deadline),
        )
        try:
            stdout, _stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=_remaining(deadline),
            )
        except asyncio.CancelledError:
            await _terminate_resolver_after_cancel(process)
            raise
        except TimeoutError as exc:
            await _terminate_resolver_process(process)
            raise TimeoutError("documentation DNS resolution timed out") from exc
        if process.returncode != 0:
            raise OSError("documentation DNS resolution failed")
        return _decode_addresses(stdout)


class UrllibDocumentationTransport:
    """Compatibility-named stdlib HTTPS transport with one terminating total deadline."""

    def __init__(self, resolver: DocumentationResolver | None = None) -> None:
        self._resolver = resolver or SubprocessDocumentationResolver()

    async def get(self, url: str, *, timeout_seconds: float, max_bytes: int) -> HttpResponse:
        parsed = _parse_https_url(url)
        deadline = monotonic() + timeout_seconds
        host = parsed.hostname
        if host is None:
            raise ValueError("documentation transport URL has no host")
        port = parsed.port or 443
        addresses = await self._resolver.resolve(host, port, deadline)
        if not addresses:
            raise OSError("documentation DNS resolution returned no addresses")
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(
                    _get_sync,
                    url,
                    parsed,
                    addresses,
                    max_bytes,
                    deadline,
                ),
                timeout=_remaining(deadline) + 0.1,
            )
        except TimeoutError as exc:
            raise TimeoutError("documentation total request deadline exceeded") from exc


def _get_sync(
    url: str,
    parsed: SplitResult,
    addresses: tuple[ResolvedAddress, ...],
    max_bytes: int,
    deadline: float,
) -> HttpResponse:
    host = parsed.hostname
    if host is None:
        raise ValueError("documentation transport URL has no host")
    port = parsed.port or 443
    connection = HTTPConnection(host, port, timeout=_remaining(deadline))
    connection.sock = _open_tls_socket(host, addresses, deadline)
    try:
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


def _open_tls_socket(
    host: str,
    addresses: tuple[ResolvedAddress, ...],
    deadline: float,
) -> ssl.SSLSocket:
    context = ssl.create_default_context()
    last_error: OSError | None = None
    for family, socktype, proto, sockaddr in addresses:
        raw = socket.socket(family, socktype, proto)
        try:
            raw.settimeout(_remaining(deadline))
            raw.connect(sockaddr)
            raw.settimeout(_remaining(deadline))
            wrapped = context.wrap_socket(raw, server_hostname=host)
            wrapped.settimeout(_remaining(deadline))
            return wrapped
        except OSError as exc:
            last_error = exc
            raw.close()
    if last_error is not None:
        raise last_error
    raise OSError("documentation DNS resolution returned no usable addresses")


def _read_bounded(
    response: StdlibHttpResponse,
    connection: HTTPConnection,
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


def _set_socket_timeout(connection: HTTPConnection, deadline: float) -> None:
    timeout = _remaining(deadline)
    if connection.sock is None:
        raise HTTPException("documentation HTTPS connection has no active socket")
    connection.sock.settimeout(timeout)


async def _terminate_resolver_after_cancel(process: asyncio.subprocess.Process) -> None:
    cleanup = asyncio.create_task(_terminate_resolver_process(process))
    while True:
        try:
            await asyncio.shield(cleanup)
            return
        except asyncio.CancelledError:
            if cleanup.done():
                cleanup.result()
                return


async def _terminate_resolver_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    await process.wait()


def _parse_https_url(url: str) -> SplitResult:
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("documentation transport received a malformed URL") from exc
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("documentation transport requires a canonical HTTPS URL")
    return parsed


def _decode_addresses(stdout: bytes) -> tuple[ResolvedAddress, ...]:
    try:
        raw: object = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OSError("documentation DNS resolver returned malformed output") from exc
    if not isinstance(raw, list):
        raise OSError("documentation DNS resolver returned malformed output")
    result: list[ResolvedAddress] = []
    for item_object in cast(list[object], raw)[:16]:
        if not isinstance(item_object, list) or len(item_object) != 4:
            raise OSError("documentation DNS resolver returned malformed output")
        family, socktype, proto, sockaddr_object = item_object
        if not all(isinstance(value, int) for value in (family, socktype, proto)):
            raise OSError("documentation DNS resolver returned malformed output")
        if not isinstance(sockaddr_object, list):
            raise OSError("documentation DNS resolver returned malformed output")
        sockaddr_values = cast(list[object], sockaddr_object)
        sockaddr: SocketAddress
        if (
            len(sockaddr_values) == 2
            and isinstance(sockaddr_values[0], str)
            and isinstance(sockaddr_values[1], int)
        ):
            sockaddr = (sockaddr_values[0], sockaddr_values[1])
        elif (
            len(sockaddr_values) == 4
            and isinstance(sockaddr_values[0], str)
            and all(isinstance(value, int) for value in sockaddr_values[1:])
        ):
            sockaddr = (
                sockaddr_values[0],
                cast(int, sockaddr_values[1]),
                cast(int, sockaddr_values[2]),
                cast(int, sockaddr_values[3]),
            )
        else:
            raise OSError("documentation DNS resolver returned malformed output")
        result.append((cast(int, family), cast(int, socktype), cast(int, proto), sockaddr))
    return tuple(result)


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("documentation total request deadline exceeded")
    return remaining


__all__ = [
    "DocumentationHttpTransport",
    "DocumentationResolver",
    "HttpResponse",
    "SubprocessDocumentationResolver",
    "UrllibDocumentationTransport",
]
