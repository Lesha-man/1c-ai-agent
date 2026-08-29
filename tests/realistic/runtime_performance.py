"""Realistic-only runtime performance adaptations for the private owner-CF benchmark."""

from __future__ import annotations

import asyncio
import importlib
import stat
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any

from integrations import local_runtime_base as _local_runtime_base
from integrations.onec_mcp import adapter as _mcp_adapter
from integrations.onec_mcp.transport import (
    _SERVER_TOOLS,
    MAX_NATIVE_RESPONSE_CHARS,
    McpServerSpec,
    McpTransportError,
    NativeReply,
    NativeTool,
    TransportFailureKind,
    _extract_text_result,
    _parse_native_payload,
    _read_stderr,
    _run_controlled,
)
from integrations.resumable_workspace import ResumableFilesystemWorkspace
from tools.onec import OperationControls
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath

from . import private_tasks as _private_tasks

_TARGET_MARKER = ".onec-realistic-snapshot-target"
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_ORIGINAL_MATERIALIZE = _private_tasks.materialize_seeded_task
_INSTALLED = False


def _target_snapshot_roots(target_path: str) -> tuple[WorkspacePath, ...]:
    target = WorkspacePath(target_path)
    if len(target.parts) < 2:
        raise ValueError("realistic snapshot target must belong to a metadata object")
    folder, object_component = target.parts[:2]
    object_name = (
        object_component[:-4] if object_component.casefold().endswith(".xml") else object_component
    )
    if not object_name:
        raise ValueError("realistic snapshot target has an empty metadata object name")
    return (
        WorkspacePath(f"{folder}/{object_name}.xml"),
        WorkspacePath(f"{folder}/{object_name}"),
    )


def _read_target_marker(workspace_root: Path) -> tuple[WorkspacePath, ...] | None:
    marker = workspace_root.parent / _TARGET_MARKER
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise WorkspaceError(
            WorkspaceErrorKind.INVALID_PATH,
            "realistic snapshot target marker is unavailable",
        ) from exc
    attributes = int(getattr(info, "st_file_attributes", 0))
    if stat.S_ISLNK(info.st_mode) or attributes & _REPARSE_POINT or not stat.S_ISREG(info.st_mode):
        raise WorkspaceError(
            WorkspaceErrorKind.INVALID_PATH,
            "realistic snapshot target marker must be a real file",
        )
    try:
        value = marker.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        raise WorkspaceError(
            WorkspaceErrorKind.INVALID_PATH,
            "realistic snapshot target marker is unreadable",
        ) from exc
    try:
        return _target_snapshot_roots(value)
    except ValueError as exc:
        raise WorkspaceError(
            WorkspaceErrorKind.INVALID_PATH,
            "realistic snapshot target marker is invalid",
        ) from exc


class _RealisticSnapshotWorkspace(ResumableFilesystemWorkspace):
    """Keep Product Alpha writes unrestricted while narrowing durable snapshot I/O."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        state_root: Path | None = None,
        allowed_roots: Sequence[WorkspacePath] | None = None,
        excluded_roots: Sequence[WorkspacePath] = (),
    ) -> None:
        super().__init__(
            workspace_root,
            state_root=state_root,
            allowed_roots=allowed_roots,
            excluded_roots=excluded_roots,
        )
        self._realistic_snapshot_roots = _read_target_marker(self.root)
        if self._realistic_snapshot_roots is not None:
            for root in self._realistic_snapshot_roots:
                self._resolve_workspace_path(root, allow_missing=True, check_scope=False)

    def _scan_bases(self) -> tuple[Path, ...]:
        roots = self._realistic_snapshot_roots
        if roots is None:
            return super()._scan_bases()
        return tuple(
            self._resolve_workspace_path(root, allow_missing=True, check_scope=False)
            for root in roots
            if not self._is_excluded(root)
        )


def _materialize_seeded_task_with_marker(
    source_root: Path | _private_tasks.PrivateSourceIndex,
    task: Mapping[str, Any],
    destination: Path,
    *,
    timeout_seconds: float | None = None,
) -> str:
    snapshot = _ORIGINAL_MATERIALIZE(
        source_root,
        task,
        destination,
        timeout_seconds=timeout_seconds,
    )
    target = task.get("target_path")
    if not isinstance(target, str) or not target.strip():
        raise _private_tasks.RealisticTaskPackError(
            "realistic task target path is unavailable for snapshot scoping"
        )
    try:
        normalized = WorkspacePath(target.strip()).value
    except ValueError as exc:
        raise _private_tasks.RealisticTaskPackError(
            "realistic task target path is invalid for snapshot scoping"
        ) from exc
    marker = destination.parent / _TARGET_MARKER
    if marker.exists() or marker.is_symlink():
        raise _private_tasks.RealisticTaskPackError(
            "realistic snapshot target marker already exists"
        )
    try:
        marker.write_text(normalized + "\n", encoding="utf-8")
    except OSError as exc:
        raise _private_tasks.RealisticTaskPackError(
            "realistic snapshot target marker could not be written"
        ) from exc
    return snapshot


@dataclass(slots=True)
class _PersistentSession:
    stack: AsyncExitStack
    errlog: Any
    session: Any
    names: frozenset[str]
    lock: asyncio.Lock


class _PersistentSdkStdioTransport:
    """Benchmark-only MCP transport that reuses one stdio session per native server."""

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
            return frozenset(
                tool for tool in _SERVER_TOOLS[server.server] if tool.value in live.names
            )

        try:
            return await _run_controlled(operation(), controls, started)
        except (asyncio.CancelledError, McpTransportError):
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
                return NativeReply(
                    payload=payload,
                    duration_seconds=monotonic() - started_at,
                )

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
                await live.stack.aclose()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        if errors:
            raise errors[0]

    def _ensure_open(self) -> None:
        if self._closed:
            raise McpTransportError(TransportFailureKind.CLOSED, "MCP transport is closed")

    async def _get_session(self, server: McpServerSpec) -> _PersistentSession:
        async with self._session_guard:
            current = self._sessions.get(server)
            if current is not None:
                return current
            created = await self._open_session(server)
            self._sessions[server] = created
            return created

    async def _drop_session(self, server: McpServerSpec) -> None:
        async with self._session_guard:
            live = self._sessions.pop(server, None)
        if live is not None:
            try:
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
                mode="w+", encoding="utf-8", errors="replace"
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


def install_realistic_runtime_performance() -> None:
    """Install adaptations only inside an explicitly trusted realistic benchmark process."""

    global _INSTALLED
    if _INSTALLED:
        return
    _private_tasks.materialize_seeded_task = _materialize_seeded_task_with_marker
    vars(_local_runtime_base)["ResumableFilesystemWorkspace"] = _RealisticSnapshotWorkspace
    vars(_mcp_adapter)["SdkStdioTransport"] = _PersistentSdkStdioTransport
    _INSTALLED = True


__all__ = [
    "install_realistic_runtime_performance",
]
