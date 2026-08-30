from __future__ import annotations

import asyncio
import importlib
import json
import os
import tempfile
from collections.abc import Coroutine, Mapping
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from time import monotonic
from typing import Any, Protocol, TypeVar

from tools.onec import OperationControls

MAX_NATIVE_RESPONSE_CHARS = 262_144
MAX_STDERR_CHARS = 8_192
_CANCEL_POLL_SECONDS = 0.05

T = TypeVar("T")


class NativeServer(StrEnum):
    FILES = "files"
    DUMP = "dump"
    LOAD = "load"


class NativeTool(StrEnum):
    FILES_SEARCH = "files_search"
    FILES_READ = "files_read"
    DUMP_OBJECTS = "dump_objects"
    LOAD_OBJECTS = "load_objects"


_SERVER_TOOLS: dict[NativeServer, frozenset[NativeTool]] = {
    NativeServer.FILES: frozenset({NativeTool.FILES_SEARCH, NativeTool.FILES_READ}),
    NativeServer.DUMP: frozenset({NativeTool.DUMP_OBJECTS}),
    NativeServer.LOAD: frozenset({NativeTool.LOAD_OBJECTS}),
}


class TransportFailureKind(StrEnum):
    STARTUP = "startup"
    PROTOCOL = "protocol"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    CRASH = "crash"
    MISSING_TOOL = "missing-tool"
    CLOSED = "closed"


class McpTransportError(RuntimeError):
    def __init__(
        self,
        kind: TransportFailureKind,
        message: str,
        *,
        request_started: bool = False,
        stderr_excerpt: str = "",
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.request_started = request_started
        self.stderr_excerpt = stderr_excerpt[:MAX_STDERR_CHARS]


@dataclass(frozen=True, slots=True)
class McpServerSpec:
    server: NativeServer
    python_executable: Path
    script: Path
    cwd: Path
    environment: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        if not self.python_executable.is_absolute():
            raise ValueError("MCP python executable must be absolute")
        if not self.script.is_absolute():
            raise ValueError("MCP server script must be absolute")
        if not self.cwd.is_absolute():
            raise ValueError("MCP server cwd must be absolute")
        keys = tuple(key for key, _ in self.environment)
        if len(keys) != len(set(keys)):
            raise ValueError("MCP server environment must not contain duplicate keys")
        for key, value in self.environment:
            if not key or "=" in key or "\x00" in key or "\x00" in value:
                raise ValueError("MCP server environment contains an invalid entry")

    def env_dict(self) -> dict[str, str]:
        return dict(self.environment)


@dataclass(frozen=True, slots=True)
class NativeReply:
    payload: Mapping[str, object]
    duration_seconds: float
    stderr_excerpt: str = ""


class McpTransport(Protocol):
    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]: ...

    async def call(
        self,
        server: McpServerSpec,
        tool: NativeTool,
        arguments: Mapping[str, object],
        controls: OperationControls,
    ) -> NativeReply: ...

    async def close(self) -> None: ...


@dataclass(slots=True)
class _PersistentSession:
    stack: AsyncExitStack
    errlog: Any
    session: Any
    names: frozenset[str]
    lock: asyncio.Lock


class SdkStdioTransport:
    """Managed MCP v1 stdio transport with one reusable session per native server."""

    def __init__(self, *, max_response_chars: int = MAX_NATIVE_RESPONSE_CHARS) -> None:
        if max_response_chars <= 0:
            raise ValueError("max_response_chars must be positive")
        self._max_response_chars = max_response_chars
        self._closed = False
        self._sessions: dict[McpServerSpec, _PersistentSession] = {}
        self._session_guard = asyncio.Lock()

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        self._ensure_open()
        started = [False]

        async def operation() -> frozenset[NativeTool]:
            live = await self._get_session(server)
            allowed = _SERVER_TOOLS[server.server]
            return frozenset(tool for tool in allowed if tool.value in live.names)

        try:
            return await _run_controlled(operation(), controls, started)
        except asyncio.CancelledError:
            await self._drop_session(server)
            raise
        except McpTransportError as exc:
            if exc.kind in {
                TransportFailureKind.STARTUP,
                TransportFailureKind.TIMEOUT,
                TransportFailureKind.CANCELLED,
                TransportFailureKind.CRASH,
            }:
                await self._drop_session(server)
            raise

    async def call(
        self,
        server: McpServerSpec,
        tool: NativeTool,
        arguments: Mapping[str, object],
        controls: OperationControls,
    ) -> NativeReply:
        self._ensure_open()
        if tool not in _SERVER_TOOLS[server.server]:
            raise McpTransportError(
                TransportFailureKind.MISSING_TOOL,
                "requested tool is not in the audited server allowlist",
            )
        started = [False]
        started_at = monotonic()

        async def operation() -> NativeReply:
            live = await self._get_session(server)
            if tool.value not in live.names:
                raise McpTransportError(
                    TransportFailureKind.MISSING_TOOL,
                    f"pinned MCP server does not expose required tool {tool.value}",
                )
            async with live.lock:
                started[0] = True
                try:
                    result = await live.session.call_tool(tool.value, arguments=dict(arguments))
                except Exception as exc:
                    raise McpTransportError(
                        TransportFailureKind.CRASH,
                        f"MCP session failed: {type(exc).__name__}",
                        request_started=True,
                        stderr_excerpt=_read_stderr(live.errlog),
                    ) from exc
                raw = _extract_text_result(result, self._max_response_chars)
                if bool(getattr(result, "isError", False)):
                    raise McpTransportError(
                        TransportFailureKind.PROTOCOL,
                        "MCP server returned a tool-level protocol error",
                        request_started=True,
                        stderr_excerpt=raw,
                    )
                payload = _parse_native_payload(raw, self._max_response_chars)
                return NativeReply(payload=payload, duration_seconds=monotonic() - started_at)

        try:
            return await _run_controlled(operation(), controls, started)
        except asyncio.CancelledError:
            await self._drop_session(server)
            raise
        except McpTransportError as exc:
            if exc.kind in {
                TransportFailureKind.STARTUP,
                TransportFailureKind.TIMEOUT,
                TransportFailureKind.CANCELLED,
                TransportFailureKind.CRASH,
            }:
                await self._drop_session(server)
            raise

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        async with self._session_guard:
            sessions = tuple(self._sessions.values())
            self._sessions.clear()
        errors: list[Exception] = []
        for live in sessions:
            try:
                async with live.lock:
                    await live.stack.aclose()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        if errors:
            primary = errors[0]
            for extra in errors[1:]:
                primary.add_note(f"additional MCP session close failure: {type(extra).__name__}")
            raise primary

    def _ensure_open(self) -> None:
        if self._closed:
            raise McpTransportError(TransportFailureKind.CLOSED, "MCP transport is closed")

    async def _get_session(self, server: McpServerSpec) -> _PersistentSession:
        async with self._session_guard:
            self._ensure_open()
            current = self._sessions.get(server)
            if current is not None:
                return current
            created = await self._open_session(server)
            self._sessions[server] = created
            return created

    async def _drop_session(self, server: McpServerSpec) -> None:
        async with self._session_guard:
            live = self._sessions.pop(server, None)
        if live is None:
            return
        try:
            async with live.lock:
                await live.stack.aclose()
        except Exception:  # noqa: BLE001, S110
            pass

    async def _open_session(self, server: McpServerSpec) -> _PersistentSession:
        try:
            mcp = importlib.import_module("mcp")
            stdio = importlib.import_module("mcp.client.stdio")
        except (ImportError, ModuleNotFoundError) as exc:
            raise McpTransportError(
                TransportFailureKind.STARTUP,
                "pinned MCP runtime is not installed",
            ) from exc

        params_type: Any = stdio.StdioServerParameters
        stdio_client: Any = stdio.stdio_client
        session_type: Any = mcp.ClientSession
        stack = AsyncExitStack()
        errlog = stack.enter_context(
            tempfile.TemporaryFile(  # noqa: SIM115
                mode="w+",
                encoding="utf-8",
                errors="replace",
            )
        )
        try:
            params = params_type(
                command=str(server.python_executable),
                args=[str(server.script)],
                env=server.env_dict(),
                cwd=str(server.cwd),
            )
            read_stream, write_stream = await stack.enter_async_context(
                stdio_client(params, errlog=errlog)
            )
            session = await stack.enter_async_context(session_type(read_stream, write_stream))
            await session.initialize()
            listed = await session.list_tools()
            names = frozenset(
                name
                for item in listed.tools
                if isinstance((name := getattr(item, "name", None)), str)
            )
            return _PersistentSession(stack, errlog, session, names, asyncio.Lock())
        except McpTransportError:
            await stack.aclose()
            raise
        except (FileNotFoundError, PermissionError, OSError) as exc:
            stderr_excerpt = _read_stderr(errlog)
            await stack.aclose()
            raise McpTransportError(
                TransportFailureKind.STARTUP,
                f"failed to start pinned MCP server: {type(exc).__name__}",
                stderr_excerpt=stderr_excerpt,
            ) from exc
        except BaseException as exc:
            stderr_excerpt = _read_stderr(errlog)
            await stack.aclose()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise McpTransportError(
                TransportFailureKind.PROTOCOL,
                f"MCP session failed: {type(exc).__name__}",
                stderr_excerpt=stderr_excerpt,
            ) from exc


def _extract_text_result(result: object, max_chars: int) -> str:
    content = getattr(result, "content", None)
    if not isinstance(content, list):
        raise McpTransportError(
            TransportFailureKind.PROTOCOL,
            "MCP tool result content must be a list",
            request_started=True,
        )
    parts: list[str] = []
    total = 0
    for item in content:
        text = getattr(item, "text", None)
        if not isinstance(text, str):
            continue
        total += len(text)
        if total > max_chars:
            raise McpTransportError(
                TransportFailureKind.PROTOCOL,
                "MCP tool result exceeds the native response bound",
                request_started=True,
            )
        parts.append(text)
    if not parts:
        raise McpTransportError(
            TransportFailureKind.PROTOCOL,
            "MCP tool result contains no text payload",
            request_started=True,
        )
    return "\n".join(parts)


def _parse_native_payload(raw: str, max_chars: int) -> Mapping[str, object]:
    if len(raw) > max_chars:
        raise McpTransportError(
            TransportFailureKind.PROTOCOL,
            "MCP JSON response exceeds the native response bound",
            request_started=True,
        )
    try:
        value = json.loads(raw, object_pairs_hook=_strict_object)
    except (json.JSONDecodeError, ValueError) as exc:
        raise McpTransportError(
            TransportFailureKind.PROTOCOL,
            "MCP tool returned malformed JSON",
            request_started=True,
        ) from exc
    if not isinstance(value, dict):
        raise McpTransportError(
            TransportFailureKind.PROTOCOL,
            "MCP JSON response root must be an object",
            request_started=True,
        )
    return value


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _read_stderr(errlog: Any) -> str:
    try:
        errlog.flush()
        errlog.seek(0)
        value = errlog.read()
    except (OSError, ValueError):
        return ""
    if not isinstance(value, str):
        return ""
    return value[-MAX_STDERR_CHARS:]


def _effective_timeout(controls: OperationControls) -> float:
    limits: list[float] = []
    if controls.timeout_seconds is not None:
        limits.append(controls.timeout_seconds)
    if controls.deadline is not None:
        now = datetime.now(tz=controls.deadline.tzinfo)
        limits.append((controls.deadline - now).total_seconds())
    return min(limits)


async def _run_controlled(
    awaitable: Coroutine[Any, Any, T],
    controls: OperationControls,
    request_started: list[bool],
) -> T:
    timeout = _effective_timeout(controls)
    if timeout <= 0:
        awaitable.close()
        raise McpTransportError(TransportFailureKind.TIMEOUT, "MCP deadline already elapsed")
    if controls.cancellation is not None and controls.cancellation.is_cancelled:
        awaitable.close()
        raise McpTransportError(TransportFailureKind.CANCELLED, "MCP operation was cancelled")

    task: asyncio.Task[T] = asyncio.create_task(awaitable)
    started_at = monotonic()
    try:
        while True:
            if controls.cancellation is not None and controls.cancellation.is_cancelled:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
                raise McpTransportError(
                    TransportFailureKind.CANCELLED,
                    "MCP operation was cancelled",
                    request_started=request_started[0],
                )
            remaining = timeout - (monotonic() - started_at)
            if remaining <= 0:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
                raise McpTransportError(
                    TransportFailureKind.TIMEOUT,
                    "MCP operation exceeded its timeout/deadline",
                    request_started=request_started[0],
                )
            done, _ = await asyncio.wait({task}, timeout=min(_CANCEL_POLL_SECONDS, remaining))
            if done:
                return await task
    except asyncio.CancelledError:
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task
        raise


def merge_server_environment(
    base: Mapping[str, str],
    *,
    shared_package: Path,
) -> tuple[tuple[str, str], ...]:
    """Build explicit server env without copying the caller's full environment."""
    environment = dict(base)
    environment["MCP_TRANSPORT"] = "stdio"
    current_pythonpath = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = (
        str(shared_package)
        if not current_pythonpath
        else str(shared_package) + os.pathsep + current_pythonpath
    )
    return tuple(sorted(environment.items()))