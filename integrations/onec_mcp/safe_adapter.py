from __future__ import annotations

import stat
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import TypeVar

from tools.onec import (
    DEFAULT_CONTROLS,
    ConfigurationTarget,
    Diagnostic,
    FailureKind,
    MutationState,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    Retryability,
    SourcePath,
)

from .adapter import OneCMcpSettings
from .adapter import OneCMcpTools as _BaseOneCMcpTools
from .bootstrap import OneCMcpBootstrapError, _validate_materialization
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
_UNTRUSTED_TEXT_FIELDS = (
    "message",
    "warning",
    "error",
    "storageError",
    "storageAccessError",
)
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_SAFE_TRANSPORT_DIAGNOSTIC_CODES = frozenset(
    {
        "mcp.native.forms-incomplete",
        "mcp.native.configuration-ext-incomplete",
        "mcp.native.storage-required",
        "mcp.native.refuse-dev-merge",
        "mcp.native.exception-file-not-found",
        "mcp.native.exception-permission",
        "mcp.native.exception-timeout",
        "mcp.native.exception-unicode",
        "mcp.native.exception-os",
        "mcp.native.exception-value",
    }
)
T = TypeVar("T")


class _SanitizingTransport:
    """Keep raw native stderr and untrusted error text out of durable tool results."""

    def __init__(self, inner: McpTransport) -> None:
        self._inner = inner
        self._safety_signal: ContextVar[str | None] = ContextVar(
            "onec_mcp_safety_signal",
            default=None,
        )

    def safety_signal(self) -> str | None:
        return self._safety_signal.get()

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        self._safety_signal.set(None)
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
        self._safety_signal.set(None)
        try:
            reply = await self._inner.call(server, tool, arguments, controls)
        except McpTransportError as exc:
            raise _sanitized_transport_error(exc) from exc
        payload = dict(reply.payload)
        if payload.get("ok") is False:
            summary = _safe_failure_summary(payload)
            self._safety_signal.set(summary)
            payload.pop("error", None)
            payload.pop("warning", None)
            payload["message"] = summary
        else:
            for key in _UNTRUSTED_TEXT_FIELDS:
                payload.pop(key, None)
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
        diagnostic_code=(
            exc.diagnostic_code if exc.diagnostic_code in _SAFE_TRANSPORT_DIAGNOSTIC_CODES else None
        ),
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
            parts.append(f"{key}={value[:256]}")
        elif isinstance(value, list):
            safe_items = [item[:128] for item in value[:16] if isinstance(item, str)]
            if safe_items:
                parts.append(f"{key}={safe_items!r}")
    return "; ".join(parts)[:1024]


def _dotenv_reason(upstream_root: Path) -> str | None:
    candidates = (
        upstream_root / ".env",
        upstream_root.parent / ".env",
        upstream_root / "packages/mcp-1c-files/.env",
        upstream_root / "packages/mcp-1c-dump/.env",
        upstream_root / "packages/mcp-1c-load/.env",
    )
    if any(path.exists() or path.is_symlink() for path in candidates):
        return "pinned MCP materialization is unsafe because an auto-loaded .env file is present"
    return None


def _prepare_clean_runtime_cwd(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        info = path.lstat()
    except OSError as exc:
        raise McpTransportError(
            TransportFailureKind.STARTUP,
            "cannot inspect clean MCP runtime directory",
        ) from exc
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise McpTransportError(
            TransportFailureKind.STARTUP,
            "clean MCP runtime path is not a real directory",
        )
    dotenv = path / ".env"
    if dotenv.exists() or dotenv.is_symlink():
        raise McpTransportError(
            TransportFailureKind.STARTUP,
            "clean MCP runtime directory contains a prohibited .env file",
        )


def _runtime_materialization_reason(root: Path) -> str | None:
    try:
        _validate_materialization(root)
    except OneCMcpBootstrapError as exc:
        return f"pinned MCP runtime validation failed: {exc}"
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
        self._validate_runtime = transport is None
        wrapped = _SanitizingTransport(transport or SdkStdioTransport())
        self._sanitizing_transport = wrapped
        super().__init__(settings, transport=wrapped, environ=environ)
        reason = _dotenv_reason(settings.upstream_root)
        if reason is None and self._validate_runtime:
            reason = _runtime_materialization_reason(settings.upstream_root)
        if reason is not None:
            self._materialization_reason = reason
        self._safe_runtime_cwd = settings.evidence_root / "mcp-runtime-cwd"

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        result = await super().dump_objects(targets, scope, controls)
        return self._with_safety_signal(result)

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        result = await super().load_changes(paths, scope, controls)
        return self._with_safety_signal(result)

    def _with_safety_signal(self, result: OperationResult[T]) -> OperationResult[T]:
        summary = self._sanitizing_transport.safety_signal()
        if (
            summary is None
            or result.status is not OperationStatus.UNKNOWN
            or result.failure is None
            or result.failure.kind is not FailureKind.UNKNOWN_STATE
        ):
            return result
        message = f"MCP mutation outcome is unknown; {summary}; reconcile before any retry"
        return replace(
            result,
            diagnostics=(
                *result.diagnostics,
                Diagnostic.bounded(
                    "onec_mcp.safety_signal",
                    "sanitized native reconciliation signal",
                    summary,
                ),
            ),
            failure=OperationFailure(
                FailureKind.UNKNOWN_STATE,
                message,
                Retryability.AFTER_RECONCILIATION,
                MutationState.UNKNOWN,
            ),
        )

    def _server_spec(self, server: NativeServer) -> McpServerSpec:
        reason = _dotenv_reason(self._settings.upstream_root)
        if reason is None and self._validate_runtime:
            reason = _runtime_materialization_reason(self._settings.upstream_root)
        if reason is not None:
            raise McpTransportError(TransportFailureKind.STARTUP, reason)
        _prepare_clean_runtime_cwd(self._safe_runtime_cwd)
        base = super()._server_spec(server)
        environment = dict(base.environment)
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        return McpServerSpec(
            server=base.server,
            python_executable=base.python_executable,
            script=base.script,
            cwd=self._safe_runtime_cwd,
            environment=tuple(sorted(environment.items())),
        )
