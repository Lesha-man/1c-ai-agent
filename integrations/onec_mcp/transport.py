from __future__ import annotations

import asyncio
import importlib
import json
import os
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from time import monotonic
from typing import Any, Protocol

from tools.onec import OperationControls

MAX_NATIVE_RESPONSE_CHARS = 262_144
MAX_STDERR_CHARS = 8_192
_CANCEL_POLL_SECONDS = 0.05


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


class SdkStdioTransport:
    """Managed MCP v1 stdio transport; each request owns and cleans its child process."""

    def __init__(self, *, max_response_chars: int = MAX_NATIVE_RESPONSE_CHARS) -> None:
        if max_response_chars <= 0:
            raise ValueError("max_response_chars must be positive")
        self._max_response_chars = max_response_chars
        self._closed = False

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        self._ensure_open()
        started = [False]

        async def operation() -> frozenset[NativeTool]:
            names, _ = await self._session_operation(server, None, None, started)
            mapped: set[NativeTool] = set()
            allowed = _SERVER_TOOLS[server.server]
            for tool in allowed:
                if tool.value in names:
                    mapped.add(tool)
            return frozenset(mapped)

        return await _run_controlled(operation(), controls, started)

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
            _, raw = await self._session_operation(server, tool, dict(arguments), started)
            if raw is None:
                raise McpTransportError(
                    TransportFailureKind.PROTOCOL,
                    "MCP tool returned no payload",
                    request_started=started[0],
                )
            payload = _parse_native_payload(raw, self._max_response_chars)
            return NativeReply(payload=payload, duration_seconds=monotonic() - started_at)

        return await _run_controlled(operation(), controls, started)

    async def close(self) -> None:
        self._closed = True
        await asyncio.sleep(0)

    def _ensure_open(self) -> None:
        if self._closed:
            raise McpTransportError(TransportFailureKind.CLOSED, "MCP transport is closed")

    async def _session_operation(
        self,
        server: McpServerSpec,
        tool: NativeTool | None,
        arguments: dict[str, object] | None,
        request_started: list[bool],
    ) -> tuple[frozenset[str], str | None]:
        try:
            mcp = importlib.import_module("mcp")
            stdio = importlib.import_module("mcp.client.stdio")
        except (ImportError, ModuleNotFoundError) as exc:
            raise McpTransportError(
                TransportFailureKind.STARTUP,
                "pinned MCP runtime is not installed",
            ) from exc

        params_type: Any = getattr(stdio, "StdioServerParameters")
        stdio_client: Any = getattr(stdio, "stdio_client")
        session_type: Any = getattr(mcp, "ClientSession")
        stderr_excerpt = ""
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as errlog:
            try:
                params = params_type(
                    command=str(server.python_executable),
                    args=[str(server.script)],
                    env=server.env_dict(),
                    cwd=str(server.cwd),
                )
                async with stdio_client(params, errlog=errlog) as (read_stream, write_stream):
                    async with session_type(read_stream, write_stream) as session:
                        await session.initialize()
                        listed = await session.list_tools()
                        names = frozenset(
                            name
                            for item in listed.tools
                            if isinstance((name := getattr(item, "name", None)), str)
                        )
                        if tool is None:
                            return names, None
                        if tool.value not in names:
                            raise McpTransportError(
                                TransportFailureKind.MISSING_TOOL,
                                f"pinned MCP server does not expose required tool {tool.value}",
                            )
                        request_started[0] = True
                        result = await session.call_tool(tool.value, arguments=arguments)
                        raw = _extract_text_result(result, self._max_response_chars)
                        if bool(getattr(result, "isError", False)):
                            raise McpTransportError(
                                TransportFailureKind.PROTOCOL,
                                "MCP server returned a tool-level protocol error",
                                request_started=True,
                                stderr_excerpt=raw,
                            )
                        return names, raw
            except McpTransportError:
                raise
            except (FileNotFoundError, PermissionError, OSError) as exc:
                stderr_excerpt = _read_stderr(errlog)
                raise McpTransportError(
                    TransportFailureKind.STARTUP,
                    f"failed to start pinned MCP server: {type(exc).__name__}",
                    request_started=request_started[0],
                    stderr_excerpt=stderr_excerpt,
                ) from exc
            except Exception as exc:
                stderr_excerpt = _read_stderr(errlog)
                kind = (
                    TransportFailureKind.CRASH
                    if request_started[0]
                    else TransportFailureKind.PROTOCOL
                )
                raise McpTransportError(
                    kind,
                    f"MCP session failed: {type(exc).__name__}",
                    request_started=request_started[0],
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
    awaitable: Any,
    controls: OperationControls,
    request_started: list[bool],
) -> Any:
    timeout = _effective_timeout(controls)
    if timeout <= 0:
        if hasattr(awaitable, "close"):
            awaitable.close()
        raise McpTransportError(TransportFailureKind.TIMEOUT, "MCP deadline already elapsed")
    if controls.cancellation is not None and controls.cancellation.is_cancelled:
        if hasattr(awaitable, "close"):
            awaitable.close()
        raise McpTransportError(TransportFailureKind.CANCELLED, "MCP operation was cancelled")

    task = asyncio.create_task(awaitable)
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
            done, _ = await asyncio.wait(
                {task}, timeout=min(_CANCEL_POLL_SECONDS, remaining)
            )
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
