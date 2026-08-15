from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TypeVar

from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityManifest,
    CapabilityName,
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
    SearchMatch,
    SourcePath,
    TextSnapshot,
)

from . import adapter as adapter_module
from .adapter import OneCMcpSettings
from .hardened_transport import DevNullStdioTransport, HardeningTransport
from .hardening_paths import (
    dotenv_ancestor_reason,
    dump_paths_reason,
    load_paths_reason,
    mutation_path_reason,
    runtime_materialization_reason,
)
from .safe_adapter import OneCMcpTools as _SafeOneCMcpTools
from .transport import (
    McpServerSpec,
    McpTransport,
    McpTransportError,
    NativeServer,
    TransportFailureKind,
)

_MUTATING_CAPABILITIES = frozenset({CapabilityName.DUMP_OBJECTS, CapabilityName.LOAD_CHANGES})
_MUTATING_SERVERS = frozenset({NativeServer.DUMP, NativeServer.LOAD})
_TRANSIENT_PROBE_FAILURES = frozenset(
    {TransportFailureKind.TIMEOUT, TransportFailureKind.CANCELLED}
)
T = TypeVar("T")


class OneCMcpTools(_SafeOneCMcpTools):
    """Package-exported 1C_mcp adapter with native/filesystem hardening."""

    def __init__(
        self,
        settings: OneCMcpSettings,
        *,
        transport: McpTransport | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        owns_transport = transport is None
        self._require_database_for_mutation = owns_transport
        hardening_transport = HardeningTransport(transport or DevNullStdioTransport())
        self._hardening_transport = hardening_transport
        super().__init__(settings, transport=hardening_transport, environ=environ)
        self._validate_runtime = owns_transport
        reason = dotenv_ancestor_reason(settings.upstream_root)
        if reason is None and owns_transport:
            reason = runtime_materialization_reason(settings.upstream_root)
        if reason is not None:
            self._materialization_reason = reason

    def capabilities(self) -> CapabilityManifest:
        manifest = super().capabilities()
        reason = mutation_path_reason(
            self._settings,
            require_database=self._require_database_for_mutation,
        )
        if reason is None:
            return manifest
        return CapabilityManifest(
            tuple(
                replace(item, available=False, unavailable_reason=reason)
                if item.name in _MUTATING_CAPABILITIES
                else item
                for item in manifest.capabilities
            )
        )

    async def probe_capabilities(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> CapabilityManifest:
        manifest = self.capabilities()
        shared_controls = _shared_probe_controls(controls)
        for server in (NativeServer.FILES, NativeServer.DUMP, NativeServer.LOAD):
            if server in _MUTATING_SERVERS:
                mutation_items = tuple(manifest.get(name) for name in _MUTATING_CAPABILITIES)
                if not all(item is not None and item.available for item in mutation_items):
                    continue
            try:
                tools = await self._transport.list_tools(self._server_spec(server), shared_controls)
            except McpTransportError as exc:
                if exc.kind not in _TRANSIENT_PROBE_FAILURES:
                    self._probed[server] = frozenset()
                continue
            self._probed[server] = tools

        manifest = self.capabilities()
        items = []
        for item in manifest.capabilities:
            native = adapter_module._native_for_capability(item.name)
            if native is None or not item.available:
                items.append(item)
                continue
            server, tool = native
            probed = self._probed.get(server)
            if probed is not None and tool not in probed:
                items.append(
                    replace(
                        item,
                        available=False,
                        unavailable_reason="pinned MCP server is missing the audited mapped tool",
                    )
                )
            else:
                items.append(item)
        return CapabilityManifest(tuple(items))

    async def search_code(
        self,
        query: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        result = await super().search_code(query, controls)
        return _with_nonretryable_protocol_failure(result)

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TextSnapshot]:
        result = await super().read_text(path, controls)
        return _with_nonretryable_protocol_failure(result)

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        result = await super().dump_objects(targets, scope, controls)
        result = _with_nonretryable_protocol_failure(result)
        if result.status is not OperationStatus.SUCCEEDED or result.value is None:
            return result
        reason = dump_paths_reason(self._settings.workspace_root, result.value)
        if reason is None:
            return result
        return OperationResult(
            CapabilityName.DUMP_OBJECTS,
            OperationStatus.UNKNOWN,
            result.duration_seconds,
            scope,
            affected_resources=scope.resources,
            diagnostics=(
                *result.diagnostics,
                Diagnostic.bounded(
                    "onec_mcp.dump_output_invalid",
                    "native dump reported success but workspace output is not a stable real file",
                ),
            ),
            failure=OperationFailure(
                FailureKind.UNKNOWN_STATE,
                "native dump output is incomplete or unsafe; reconcile the workspace before retry",
                Retryability.AFTER_RECONCILIATION,
                MutationState.UNKNOWN,
            ),
        )

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        unavailable = self._require_available(CapabilityName.LOAD_CHANGES, scope)
        if unavailable is not None:
            return unavailable
        reason = load_paths_reason(self._settings.workspace_root, paths, scope) if paths else None
        if reason is not None:
            return OperationResult(
                CapabilityName.LOAD_CHANGES,
                OperationStatus.FAILED,
                0.0,
                scope,
                failure=OperationFailure(
                    FailureKind.INVALID_INPUT,
                    reason,
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        try:
            result = await super().load_changes(paths, scope, controls)
        except OSError:
            outcome = self._hardening_transport.outcome_signal()
            if outcome is None:
                raise
            return OperationResult(
                CapabilityName.LOAD_CHANGES,
                OperationStatus.UNKNOWN,
                0.0,
                scope,
                affected_resources=scope.resources,
                diagnostics=(
                    Diagnostic.bounded(
                        "onec_mcp.evidence_write_failed",
                        "native load completed but durable evidence could not be written",
                        outcome,
                    ),
                ),
                failure=OperationFailure(
                    FailureKind.UNKNOWN_STATE,
                    "native load completed but durable evidence is unavailable; "
                    "reconcile before retry",
                    Retryability.AFTER_RECONCILIATION,
                    MutationState.UNKNOWN,
                ),
            )
        return _with_nonretryable_protocol_failure(result)

    def _server_spec(self, server: NativeServer) -> McpServerSpec:
        if server in _MUTATING_SERVERS:
            mutation_reason = mutation_path_reason(
                self._settings,
                require_database=self._require_database_for_mutation,
            )
            if mutation_reason is not None:
                raise McpTransportError(TransportFailureKind.STARTUP, mutation_reason)
        reason = dotenv_ancestor_reason(self._settings.upstream_root)
        if reason is not None:
            raise McpTransportError(TransportFailureKind.STARTUP, reason)
        base = super()._server_spec(server)
        environment = dict(base.environment)
        environment["PYTHON_DOTENV_DISABLED"] = "1"
        return replace(base, environment=tuple(sorted(environment.items())))


def _shared_probe_controls(controls: OperationControls) -> OperationControls:
    deadlines = []
    if controls.timeout_seconds is not None:
        deadlines.append(datetime.now(UTC) + timedelta(seconds=controls.timeout_seconds))
    if controls.deadline is not None:
        deadlines.append(controls.deadline.astimezone(UTC))
    return OperationControls(
        timeout_seconds=None,
        deadline=min(deadlines),
        cancellation=controls.cancellation,
    )


def _with_nonretryable_protocol_failure(result: OperationResult[T]) -> OperationResult[T]:
    failure = result.failure
    if (
        result.status is OperationStatus.FAILED
        and failure is not None
        and failure.kind is FailureKind.INTERNAL
        and failure.retryability is Retryability.SAFE
        and any(item.code == "mcp.protocol" for item in result.diagnostics)
    ):
        return replace(result, failure=replace(failure, retryability=Retryability.NEVER))
    return result
