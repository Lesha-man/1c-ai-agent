from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import tempfile
from collections.abc import Coroutine, Mapping
from contextlib import suppress
from contextvars import ContextVar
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
_TOOL_ERROR_STEP = re.compile(
    r"(?:^|[;| ])step=(fix_forms_incomplete|fix_configuration_ext_incomplete|"
    r"require_storage_for_work|refuse_dev_merge)(?:$|[;| ])",
    re.IGNORECASE,
)
_TOOL_ERROR_EXCEPTION_CODES = (
    ("FileNotFoundError", "mcp.native.exception-file-not-found"),
    ("PermissionError", "mcp.native.exception-permission"),
    ("TimeoutExpired", "mcp.native.exception-timeout"),
    ("UnicodeError", "mcp.native.exception-unicode"),
    ("OSError", "mcp.native.exception-os"),
    ("ValueError", "mcp.native.exception-value"),
)
_TOOL_ERROR_STEP_CODES = {
    "fix_forms_incomplete": "mcp.native.forms-incomplete",
    "fix_configuration_ext_incomplete": "mcp.native.configuration-ext-incomplete",
    "require_storage_for_work": "mcp.native.storage-required",
    "refuse_dev_merge": "mcp.native.refuse-dev-merge",
}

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
    TERMINATION_UNCONFIRMED = "termination-unconfirmed"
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
        diagnostic_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.request_started = request_started
        self.stderr_excerpt = stderr_excerpt[:MAX_STDERR_CHARS]
        self.diagnostic_code = diagnostic_code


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


@dataclass(frozen=True, slots=True)
class _OwnerResult:
    raw: str | None = None
    error: McpTransportError | None = None


@dataclass(slots=True)
class _OwnerCommand:
    tool: NativeTool
    arguments: dict[str, object]
    request_started: list[bool]
    response: asyncio.Future[_OwnerResult]


@dataclass(slots=True)
class _SessionOwner:
    server: McpServerSpec
    queue: asyncio.Queue[_OwnerCommand | None]
    ready: asyncio.Event
    stopped: asyncio.Event
    names: frozenset[str] = frozenset()
    startup_error: McpTransportError | None = None
    terminal_error: McpTransportError | None = None
    task: asyncio.Task[None] | None = None
    sdk_process: Any | None = None
    sdk_terminator: Any | None = None


_SDK_PROCESS_OWNER: ContextVar[_SessionOwner | None] = ContextVar(
    "onec_mcp_sdk_process_owner",
    default=None,
)
_SDK_CAPTURE_MARKER = "_onec_ai_agent_original_create_platform_compatible_process"


def _install_sdk_process_capture(stdio: Any) -> None:
    """Track the exact SDK-owned process without changing its spawn semantics."""
    if getattr(stdio, _SDK_CAPTURE_MARKER, None) is not None:
        return
    spawn = getattr(stdio, "_create_platform_compatible_process", None)
    terminate = getattr(stdio, "_terminate_process_tree", None)
    if not callable(spawn) or not callable(terminate):
        return

    async def tracked_spawn(*args: Any, **kwargs: Any) -> Any:
        process = await spawn(*args, **kwargs)
        owner = _SDK_PROCESS_OWNER.get()
        if owner is not None:
            owner.sdk_process = process
            owner.sdk_terminator = terminate
        return process

    setattr(stdio, _SDK_CAPTURE_MARKER, spawn)
    stdio._create_platform_compatible_process = tracked_spawn


class SdkStdioTransport:
    """Managed MCP v1 stdio transport with one persistent owner-session per server."""

    def __init__(self, *, max_response_chars: int = MAX_NATIVE_RESPONSE_CHARS) -> None:
        if max_response_chars <= 0:
            raise ValueError("max_response_chars must be positive")
        self._max_response_chars = max_response_chars
        self._closed = False
        self._owners: dict[NativeServer, _SessionOwner] = {}
        self._owners_lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None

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
        if self._closed and not self._owners:
            return
        self._closed = True
        self._bind_loop()
        async with self._owners_lock:
            owners = tuple(self._owners.values())
        for owner in owners:
            await self._stop_owner(owner)
            async with self._owners_lock:
                if self._owners.get(owner.server.server) is owner:
                    self._owners.pop(owner.server.server, None)

    def _ensure_open(self) -> None:
        if self._closed:
            raise McpTransportError(TransportFailureKind.CLOSED, "MCP transport is closed")
        self._bind_loop()

    def _bind_loop(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise McpTransportError(
                TransportFailureKind.PROTOCOL,
                "MCP transport cannot be shared across event loops",
            )
        return loop

    def _open_stderr_log(self) -> Any:
        return tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")

    def _protocol_error_excerpt(self, raw: str) -> str:
        return raw

    def _load_sdk(self) -> tuple[Any, Any]:
        try:
            mcp = importlib.import_module("mcp")
            stdio = importlib.import_module("mcp.client.stdio")
        except (ImportError, ModuleNotFoundError) as exc:
            raise McpTransportError(
                TransportFailureKind.STARTUP,
                "pinned MCP runtime is not installed",
            ) from exc
        _install_sdk_process_capture(stdio)
        return mcp, stdio

    async def _session_operation(
        self,
        server: McpServerSpec,
        tool: NativeTool | None,
        arguments: dict[str, object] | None,
        request_started: list[bool],
    ) -> tuple[frozenset[str], str | None]:
        owner = await self._get_owner(server)
        if tool is None:
            return owner.names, None
        if tool.value not in owner.names:
            raise McpTransportError(
                TransportFailureKind.MISSING_TOOL,
                f"pinned MCP server does not expose required tool {tool.value}",
            )
        owner_task = owner.task
        if owner_task is None or owner_task.done():
            await self._reset_owner(
                server.server,
                owner,
                request_started=request_started[0],
            )
            owner = await self._get_owner(server)
            if tool.value not in owner.names:
                raise McpTransportError(
                    TransportFailureKind.MISSING_TOOL,
                    f"pinned MCP server does not expose required tool {tool.value}",
                )
            owner_task = owner.task
        if owner_task is None:
            raise McpTransportError(
                TransportFailureKind.CRASH,
                "MCP session owner task is unavailable",
            )

        loop = self._bind_loop()
        response: asyncio.Future[_OwnerResult] = loop.create_future()
        command = _OwnerCommand(tool, arguments or {}, request_started, response)
        await owner.queue.put(command)
        waitables: set[asyncio.Future[Any]] = {response, owner_task}
        try:
            done, _ = await asyncio.wait(
                waitables,
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            await self._reset_owner(
                server.server,
                owner,
                request_started=request_started[0],
            )
            raise

        if response not in done:
            error = owner.terminal_error or McpTransportError(
                TransportFailureKind.CRASH,
                "MCP session stopped before the request completed",
                request_started=request_started[0],
            )
            await self._reset_owner(
                server.server,
                owner,
                request_started=request_started[0],
            )
            raise error

        result = response.result()
        if result.error is not None:
            if result.error.kind in {
                TransportFailureKind.STARTUP,
                TransportFailureKind.TIMEOUT,
                TransportFailureKind.CANCELLED,
                TransportFailureKind.CRASH,
                TransportFailureKind.TERMINATION_UNCONFIRMED,
            }:
                await self._reset_owner(
                    server.server,
                    owner,
                    request_started=result.error.request_started,
                )
            raise result.error
        return owner.names, result.raw

    async def _get_owner(self, server: McpServerSpec) -> _SessionOwner:
        self._ensure_open()
        async with self._owners_lock:
            if self._closed:
                raise McpTransportError(
                    TransportFailureKind.CLOSED,
                    "MCP transport is closed",
                )
            owner = self._owners.get(server.server)
            owner_done = owner is not None and owner.task is not None and owner.task.done()
            if owner is not None and (
                owner.server != server or owner.stopped.is_set() or owner_done
            ):
                await self._stop_owner(owner)
                if self._owners.get(server.server) is owner:
                    self._owners.pop(server.server, None)
                owner = None
            if owner is None:
                owner = _SessionOwner(
                    server=server,
                    queue=asyncio.Queue(),
                    ready=asyncio.Event(),
                    stopped=asyncio.Event(),
                )
                owner.task = asyncio.create_task(
                    self._owner_main(owner),
                    name=f"onec-mcp-{server.server.value}-session",
                )
                self._owners[server.server] = owner

        try:
            await owner.ready.wait()
        except asyncio.CancelledError:
            await self._reset_owner(server.server, owner)
            raise
        if owner.startup_error is not None:
            await self._reset_owner(server.server, owner)
            raise owner.startup_error
        if owner.stopped.is_set():
            error = owner.terminal_error or McpTransportError(
                TransportFailureKind.CRASH,
                "MCP session stopped during startup",
            )
            await self._reset_owner(server.server, owner)
            raise error
        return owner

    async def _reset_owner(
        self,
        server: NativeServer,
        owner: _SessionOwner,
        *,
        request_started: bool = False,
    ) -> None:
        async with self._owners_lock:
            await self._stop_owner(owner, request_started=request_started)
            if self._owners.get(server) is owner:
                self._owners.pop(server, None)

    async def _terminate_owned_process_tree(
        self,
        owner: _SessionOwner,
        *,
        request_started: bool = False,
    ) -> None:
        process = owner.sdk_process
        terminate = owner.sdk_terminator
        if process is None or not callable(terminate):
            return
        try:
            await terminate(process)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise McpTransportError(
                TransportFailureKind.TERMINATION_UNCONFIRMED,
                "MCP owned process-tree termination could not be confirmed",
                request_started=request_started,
            ) from exc
        if owner.sdk_process is process:
            owner.sdk_process = None
        if owner.sdk_terminator is terminate:
            owner.sdk_terminator = None

    async def _stop_owner(
        self,
        owner: _SessionOwner,
        *,
        request_started: bool = False,
    ) -> None:
        await self._terminate_owned_process_tree(owner, request_started=request_started)
        task = owner.task
        if task is None:
            return
        if not task.done():
            task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task

    async def _owner_main(self, owner: _SessionOwner) -> None:
        active: _OwnerCommand | None = None
        terminal: McpTransportError | None = None
        try:
            try:
                mcp, stdio = self._load_sdk()
            except McpTransportError as exc:
                owner.startup_error = exc
                owner.ready.set()
                return

            params_type: Any = stdio.StdioServerParameters
            stdio_client: Any = stdio.stdio_client
            session_type: Any = mcp.ClientSession
            with self._open_stderr_log() as errlog:
                try:
                    params = params_type(
                        command=str(owner.server.python_executable),
                        args=[str(owner.server.script)],
                        env=owner.server.env_dict(),
                        cwd=str(owner.server.cwd),
                    )
                    capture_token = _SDK_PROCESS_OWNER.set(owner)
                    try:
                        async with (
                            stdio_client(params, errlog=errlog) as (read_stream, write_stream),
                            session_type(read_stream, write_stream) as session,
                        ):
                            await session.initialize()
                            listed = await session.list_tools()
                            owner.names = frozenset(
                                name
                                for item in listed.tools
                                if isinstance((name := getattr(item, "name", None)), str)
                            )
                            owner.ready.set()
                            while True:
                                active = await owner.queue.get()
                                if active is None:
                                    return
                                if active.tool.value not in owner.names:
                                    active.response.set_result(
                                        _OwnerResult(
                                            error=McpTransportError(
                                                TransportFailureKind.MISSING_TOOL,
                                                "pinned MCP server does not expose required tool "
                                                f"{active.tool.value}",
                                            )
                                        )
                                    )
                                    active = None
                                    continue
                                try:
                                    active.request_started[0] = True
                                    result = await session.call_tool(
                                        active.tool.value,
                                        arguments=active.arguments,
                                    )
                                    raw = _extract_text_result(result, self._max_response_chars)
                                    if bool(getattr(result, "isError", False)):
                                        active.response.set_result(
                                            _OwnerResult(
                                                error=McpTransportError(
                                                    TransportFailureKind.PROTOCOL,
                                                    "MCP server returned a tool-level protocol error",
                                                    request_started=True,
                                                    stderr_excerpt=self._protocol_error_excerpt(
                                                        raw
                                                    ),
                                                    diagnostic_code=_tool_error_diagnostic_code(
                                                        raw
                                                    ),
                                                )
                                            )
                                        )
                                    else:
                                        active.response.set_result(_OwnerResult(raw=raw))
                                except McpTransportError as exc:
                                    if not active.response.done():
                                        active.response.set_result(_OwnerResult(error=exc))
                                except asyncio.CancelledError:
                                    raise
                                except Exception as exc:  # noqa: BLE001
                                    terminal = McpTransportError(
                                        TransportFailureKind.CRASH,
                                        f"MCP session failed: {type(exc).__name__}",
                                        request_started=active.request_started[0],
                                        stderr_excerpt=_read_stderr(errlog),
                                    )
                                    if not active.response.done():
                                        active.response.set_result(_OwnerResult(error=terminal))
                                    return
                                finally:
                                    active = None
                    finally:
                        _SDK_PROCESS_OWNER.reset(capture_token)
                except asyncio.CancelledError:
                    terminal = McpTransportError(
                        TransportFailureKind.CLOSED if self._closed else TransportFailureKind.CRASH,
                        "MCP session was closed" if self._closed else "MCP session was reset",
                        request_started=active.request_started[0] if active is not None else False,
                        stderr_excerpt=_read_stderr(errlog),
                    )
                    raise
                except (FileNotFoundError, PermissionError, OSError) as exc:
                    terminal = McpTransportError(
                        TransportFailureKind.STARTUP,
                        f"failed to start pinned MCP server: {type(exc).__name__}",
                        request_started=active.request_started[0] if active is not None else False,
                        stderr_excerpt=_read_stderr(errlog),
                    )
                    if not owner.ready.is_set():
                        owner.startup_error = terminal
                        owner.ready.set()
                except Exception as exc:  # noqa: BLE001
                    failure_kind = (
                        TransportFailureKind.CRASH
                        if owner.ready.is_set()
                        else TransportFailureKind.PROTOCOL
                    )
                    terminal = McpTransportError(
                        failure_kind,
                        f"MCP session failed: {type(exc).__name__}",
                        request_started=active.request_started[0] if active is not None else False,
                        stderr_excerpt=_read_stderr(errlog),
                    )
                    if not owner.ready.is_set():
                        owner.startup_error = terminal
                        owner.ready.set()
        finally:
            await self._terminate_owned_process_tree(
                owner,
                request_started=active.request_started[0] if active is not None else False,
            )
            if not owner.ready.is_set():
                owner.startup_error = terminal or McpTransportError(
                    TransportFailureKind.CRASH,
                    "MCP session stopped during startup",
                )
                owner.ready.set()
            owner.terminal_error = terminal
            fallback = terminal or McpTransportError(
                TransportFailureKind.CLOSED if self._closed else TransportFailureKind.CRASH,
                "MCP session closed" if self._closed else "MCP session stopped",
                request_started=active.request_started[0] if active is not None else False,
            )
            if active is not None and not active.response.done():
                active.response.set_result(_OwnerResult(error=fallback))
            while True:
                try:
                    queued = owner.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if queued is not None and not queued.response.done():
                    queued.response.set_result(_OwnerResult(error=fallback))
            owner.stopped.set()


def _tool_error_diagnostic_code(raw: str) -> str | None:
    candidates = [raw]
    start = raw.find("{")
    end = raw.rfind("}")
    if 0 <= start < end:
        candidates.append(raw[start : end + 1])
    for candidate in candidates:
        try:
            payload = json.loads(candidate, object_pairs_hook=_strict_object)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(payload, dict):
            step = payload.get("step")
            if isinstance(step, str):
                code = _TOOL_ERROR_STEP_CODES.get(step.strip().casefold())
                if code is not None:
                    return code
    match = _TOOL_ERROR_STEP.search(raw)
    if match is not None:
        return _TOOL_ERROR_STEP_CODES[match.group(1).casefold()]
    for signature, code in _TOOL_ERROR_EXCEPTION_CODES:
        if signature in raw:
            return code
    return None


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


async def _cancel_controlled_task(task: asyncio.Task[Any]) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return
    except McpTransportError as exc:
        if exc.kind is TransportFailureKind.TERMINATION_UNCONFIRMED:
            raise
    except Exception:  # noqa: BLE001
        return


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
                await _cancel_controlled_task(task)
                raise McpTransportError(
                    TransportFailureKind.CANCELLED,
                    "MCP operation was cancelled",
                    request_started=request_started[0],
                )
            remaining = timeout - (monotonic() - started_at)
            if remaining <= 0:
                await _cancel_controlled_task(task)
                raise McpTransportError(
                    TransportFailureKind.TIMEOUT,
                    "MCP operation exceeded its timeout/deadline",
                    request_started=request_started[0],
                )
            done, _ = await asyncio.wait({task}, timeout=min(_CANCEL_POLL_SECONDS, remaining))
            if done:
                return await task
    except asyncio.CancelledError:
        await _cancel_controlled_task(task)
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
