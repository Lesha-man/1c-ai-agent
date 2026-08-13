from __future__ import annotations

import importlib
import os
from collections.abc import Mapping
from contextvars import ContextVar
from typing import Any

from tools.onec import OperationControls, SourcePath

from .transport import (
    McpServerSpec,
    McpTransport,
    McpTransportError,
    NativeReply,
    NativeTool,
    SdkStdioTransport,
    TransportFailureKind,
    _extract_text_result,
)

_DIAGNOSTIC_FIELDS = ("step", "objectsToGet", "objectsToCapture", "missingForms", "missingExt")
_UNTRUSTED_TEXT_FIELDS = (
    "message",
    "warning",
    "error",
    "storageError",
    "storageAccessError",
)


class DevNullStdioTransport(SdkStdioTransport):
    """Run pinned MCP children without retaining provider-controlled stderr."""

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

        params_type: Any = stdio.StdioServerParameters
        stdio_client: Any = stdio.stdio_client
        session_type: Any = mcp.ClientSession
        with open(os.devnull, mode="w", encoding="utf-8", errors="replace") as errlog:  # noqa: ASYNC230
            try:
                params = params_type(
                    command=str(server.python_executable),
                    args=[str(server.script)],
                    env=server.env_dict(),
                    cwd=str(server.cwd),
                )
                async with (
                    stdio_client(params, errlog=errlog) as (read_stream, write_stream),
                    session_type(read_stream, write_stream) as session,
                ):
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
                        )
                    return names, raw
            except McpTransportError:
                raise
            except (FileNotFoundError, PermissionError, OSError) as exc:
                raise McpTransportError(
                    TransportFailureKind.STARTUP,
                    f"failed to start pinned MCP server: {type(exc).__name__}",
                    request_started=request_started[0],
                ) from exc
            except Exception as exc:
                kind = (
                    TransportFailureKind.CRASH
                    if request_started[0]
                    else TransportFailureKind.PROTOCOL
                )
                raise McpTransportError(
                    kind,
                    f"MCP session failed: {type(exc).__name__}",
                    request_started=request_started[0],
                ) from exc


class HardeningTransport:
    """Validate/redact native output before the existing secret-safe adapter sees it."""

    def __init__(self, inner: McpTransport) -> None:
        self._inner = inner
        self._outcome_signal: ContextVar[str | None] = ContextVar(
            "onec_mcp_hardened_outcome",
            default=None,
        )

    def outcome_signal(self) -> str | None:
        return self._outcome_signal.get()

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        self._outcome_signal.set(None)
        return await self._inner.list_tools(server, controls)

    async def call(
        self,
        server: McpServerSpec,
        tool: NativeTool,
        arguments: Mapping[str, object],
        controls: OperationControls,
    ) -> NativeReply:
        self._outcome_signal.set(None)
        reply = await self._inner.call(server, tool, arguments, controls)
        payload = dict(reply.payload)
        if payload.get("ok") is True:
            _validate_success_payload(tool, payload)
            if tool is NativeTool.LOAD_OBJECTS:
                self._outcome_signal.set(_safe_success_summary(payload))
            for key in (*_UNTRUSTED_TEXT_FIELDS, *_DIAGNOSTIC_FIELDS):
                payload.pop(key, None)
        elif payload.get("ok") is False:
            for key in _UNTRUSTED_TEXT_FIELDS:
                payload.pop(key, None)
            for key in _DIAGNOSTIC_FIELDS:
                value = payload.get(key)
                if isinstance(value, str):
                    payload[key] = "<redacted>"
                elif isinstance(value, list):
                    payload[key] = f"count:{min(len(value), 16)}"
        return NativeReply(payload, reply.duration_seconds, stderr_excerpt="")

    async def close(self) -> None:
        await self._inner.close()


def _validate_success_payload(tool: NativeTool, payload: Mapping[str, object]) -> None:
    if tool is NativeTool.FILES_READ and "truncated" in payload:
        truncated = payload.get("truncated")
        if not isinstance(truncated, bool):
            raise McpTransportError(
                TransportFailureKind.PROTOCOL,
                "files_read truncated flag must be boolean",
                request_started=True,
            )
        if truncated:
            raise McpTransportError(
                TransportFailureKind.PROTOCOL,
                "files_read returned a truncated snapshot",
                request_started=True,
            )
    if tool is NativeTool.FILES_SEARCH:
        hits = payload.get("hits")
        if not isinstance(hits, list):
            return
        for hit in hits:
            if not isinstance(hit, Mapping):
                continue
            relative = hit.get("rel")
            if not isinstance(relative, str):
                continue
            try:
                SourcePath(relative)
            except ValueError as exc:
                raise McpTransportError(
                    TransportFailureKind.PROTOCOL,
                    "files_search returned an unsafe source path",
                    request_started=True,
                ) from exc
    if tool is NativeTool.LOAD_OBJECTS:
        _validate_load_success(payload)


def _validate_load_success(payload: Mapping[str, object]) -> None:
    exit_code = payload.get("exitCode")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        raise McpTransportError(
            TransportFailureKind.PROTOCOL,
            "load_objects success must contain an integer exitCode",
            request_started=True,
        )
    if exit_code != 0:
        raise McpTransportError(
            TransportFailureKind.PROTOCOL,
            "load_objects reported success with a nonzero 1C exit code",
            request_started=True,
        )
    for key in ("storageOffline", "storageError", "storageAccessError"):
        if key not in payload:
            continue
        value = payload.get(key)
        if not isinstance(value, bool):
            raise McpTransportError(
                TransportFailureKind.PROTOCOL,
                f"load_objects {key} success flag must be boolean",
                request_started=True,
            )
        if value:
            raise McpTransportError(
                TransportFailureKind.PROTOCOL,
                f"load_objects reported success while {key} is set",
                request_started=True,
            )


def _safe_success_summary(payload: Mapping[str, object]) -> str:
    parts = ["native MCP load reported success"]
    for key in ("exitCode", "count", "truncated", "storageOffline"):
        value = payload.get(key)
        if isinstance(value, bool) or (isinstance(value, int) and not isinstance(value, bool)):
            parts.append(f"{key}={value}")
    if isinstance(payload.get("step"), str) and payload.get("step"):
        parts.append("step=present")
    return "; ".join(parts)[:1024]
