from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace

from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityManifest,
    CapabilityName,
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
from .hardened_transport import DevNullStdioTransport, HardeningTransport
from .hardening_paths import (
    dotenv_ancestor_reason,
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
    NativeTool,
    TransportFailureKind,
)

_NATIVE_CAPABILITY = {
    CapabilityName.SEARCH_CODE: (NativeServer.FILES, NativeTool.FILES_SEARCH),
    CapabilityName.READ_TEXT: (NativeServer.FILES, NativeTool.FILES_READ),
    CapabilityName.DUMP_OBJECTS: (NativeServer.DUMP, NativeTool.DUMP_OBJECTS),
    CapabilityName.LOAD_CHANGES: (NativeServer.LOAD, NativeTool.LOAD_OBJECTS),
}
_MUTATING_CAPABILITIES = frozenset({CapabilityName.DUMP_OBJECTS, CapabilityName.LOAD_CHANGES})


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
        hardening_transport = HardeningTransport(transport or DevNullStdioTransport())
        self._hardening_transport = hardening_transport
        super().__init__(settings, transport=hardening_transport, environ=environ)
        self._validate_runtime = owns_transport
        reason = dotenv_ancestor_reason(settings.upstream_root)
        if reason is None and owns_transport:
            reason = runtime_materialization_reason(settings.upstream_root)
        if reason is not None:
            self._materialization_reason = reason
        self._mutation_safety_reason = mutation_path_reason(
            settings,
            require_database=owns_transport,
        )

    def capabilities(self) -> CapabilityManifest:
        manifest = super().capabilities()
        reason = self._mutation_safety_reason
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
        for server in (NativeServer.FILES, NativeServer.DUMP, NativeServer.LOAD):
            if server in {NativeServer.DUMP, NativeServer.LOAD}:
                mutation_items = tuple(manifest.get(name) for name in _MUTATING_CAPABILITIES)
                if not all(item is not None and item.available for item in mutation_items):
                    continue
            try:
                tools = await self._transport.list_tools(self._server_spec(server), controls)
            except McpTransportError:
                continue
            self._probed[server] = tools

        manifest = self.capabilities()
        items = []
        for item in manifest.capabilities:
            native = _NATIVE_CAPABILITY.get(item.name)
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
            return await super().load_changes(paths, scope, controls)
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

    def _server_spec(self, server: NativeServer) -> McpServerSpec:
        reason = dotenv_ancestor_reason(self._settings.upstream_root)
        if reason is not None:
            raise McpTransportError(TransportFailureKind.STARTUP, reason)
        base = super()._server_spec(server)
        environment = dict(base.environment)
        environment["PYTHON_DOTENV_DISABLED"] = "1"
        return replace(base, environment=tuple(sorted(environment.items())))
