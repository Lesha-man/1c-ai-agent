from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from tools.onec import OperationControls

from .adapter import OneCMcpSettings, OneCMcpTools as _BaseOneCMcpTools
from .transport import (
    McpServerSpec,
    McpTransport,
    McpTransportError,
    NativeReply,
    NativeServer,
    NativeTool,
    SdkStdioTransport,
    TransportFailureKind,
)

_DIAGNOSTIC_FIELDS = ("step", "objectsToGet", "objectsToCapture", "missingForms", "missingExt")


class _SanitizingTransport:
    """Keep raw native stderr and untrusted error text out of durable tool results."""

    def __init__(self, inner: McpTransport) -> None:
        self._inner = inner

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        try:
            return await self._inner.list_tools(server, controls)
        except McpTransportError as exc:
            raise _sanitized_transport_error(exc) from exc

    async def call(
        self,
        server: McpServerSpec,
        tool: NativeTool,
        arguments: Mapping[str, object],
        controls: OperationControls,
    ) -> NativeReply:
        try:
            reply = await self._inner.call(server, tool, arguments, controls)
        except McpTransportError as exc:
            raise _sanitized_transport_error(exc) from exc
        payload = dict(reply.payload)
        if payload.get("ok") is False:
            payload.pop("error", None)
            payload.pop("warning", None)
            payload["message"] = _safe_failure_summary(payload)
        return NativeReply(
            payload=payload,
            duration_seconds=reply.duration_seconds,
            stderr_excerpt="",
        )

    async def close(self) -> None:
        await self._inner.close()


def _sanitized_transport_error(exc: McpTransportError) -> McpTransportError:
    return McpTransportError(
        exc.kind,
        _safe_transport_message(exc),
        request_started=exc.request_started,
        stderr_excerpt="",
    )


def _safe_transport_message(exc: McpTransportError) -> str:
    if exc.kind is TransportFailureKind.MISSING_TOOL:
        return "pinned MCP server is missing an audited mapped tool"
    if exc.kind is TransportFailureKind.TIMEOUT:
        return "MCP operation exceeded its timeout/deadline"
    if exc.kind is TransportFailureKind.CANCELLED:
        return "MCP operation was cancelled"
    if exc.kind is TransportFailureKind.STARTUP:
        return "pinned MCP server failed to start"
    if exc.kind is TransportFailureKind.CRASH:
        return "pinned MCP server terminated unexpectedly"
    if exc.kind is TransportFailureKind.CLOSED:
        return "MCP transport is closed"
    return "pinned MCP protocol response was invalid"


def _safe_failure_summary(payload: Mapping[str, object]) -> str:
    parts = ["native MCP operation reported failure"]
    for key in _DIAGNOSTIC_FIELDS:
        value = payload.get(key)
        if isinstance(value, str) and value:
            parts.append(f"{key}={value[:512]}")
        elif isinstance(value, list):
            safe_items = [item[:256] for item in value[:32] if isinstance(item, str)]
            if safe_items:
                parts.append(f"{key}={safe_items!r}")
    return "; ".join(parts)[:2048]


def _dotenv_reason(upstream_root: Path) -> str | None:
    candidates = (
        upstream_root / ".env",
        upstream_root.parent / ".env",
        upstream_root / "packages/mcp-1c-files/.env",
        upstream_root / "packages/mcp-1c-dump/.env",
        upstream_root / "packages/mcp-1c-load/.env",
    )
    if any(path.exists() for path in candidates):
        return "pinned MCP materialization is unsafe because an auto-loaded .env file is present"
    return None


class OneCMcpTools(_BaseOneCMcpTools):
    """Secret-safe package entry point around the audited 1C_mcp adapter."""

    def __init__(
        self,
        settings: OneCMcpSettings,
        *,
        transport: McpTransport | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        reason = _dotenv_reason(settings.upstream_root)
        wrapped = _SanitizingTransport(transport or SdkStdioTransport())
        super().__init__(settings, transport=wrapped, environ=environ)
        if reason is not None:
            self._materialization_reason = reason
        self._safe_runtime_cwd = settings.evidence_root / "mcp-runtime-cwd"

    def _server_spec(self, server: NativeServer) -> McpServerSpec:
        reason = _dotenv_reason(self._settings.upstream_root)
        if reason is not None:
            raise McpTransportError(TransportFailureKind.STARTUP, reason)
        self._safe_runtime_cwd.mkdir(parents=True, exist_ok=True)
        if (self._safe_runtime_cwd / ".env").exists():
            raise McpTransportError(
                TransportFailureKind.STARTUP,
                "clean MCP runtime directory contains a prohibited .env file",
            )
        base = super()._server_spec(server)
        return McpServerSpec(
            server=base.server,
            python_executable=base.python_executable,
            script=base.script,
            cwd=self._safe_runtime_cwd,
            environment=base.environment,
        )
