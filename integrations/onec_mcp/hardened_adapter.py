from __future__ import annotations

import shutil
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import TypeVar
from uuid import uuid4

from integrations._workspace_atomic import AnchoredPathError, capture_root_identity
from integrations._workspace_safe_io import read_source_anchored, write_source_anchored
from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    Diagnostic,
    EvidenceKind,
    EvidenceRef,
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
from .source_layout import metadata_root_source_path
from .transport import (
    McpServerSpec,
    McpTransport,
    McpTransportError,
    NativeServer,
    NativeTool,
    TransportFailureKind,
)

_MUTATING_CAPABILITIES = frozenset({CapabilityName.DUMP_OBJECTS, CapabilityName.LOAD_CHANGES})
_MUTATING_SERVERS = frozenset({NativeServer.DUMP, NativeServer.LOAD})
_TRANSIENT_PROBE_FAILURES = frozenset(
    {TransportFailureKind.TIMEOUT, TransportFailureKind.CANCELLED}
)
_DUMP_JUNK_SUFFIXES = ("objects.txt", "designer.out", "ConfigDumpInfo.xml")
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
                if exc.kind is TransportFailureKind.TERMINATION_UNCONFIRMED:
                    raise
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
        if self._validate_runtime:
            result = await self._dump_objects_staged(targets, scope, controls)
        else:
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

    async def _dump_objects_staged(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        unavailable = self._require_available(CapabilityName.DUMP_OBJECTS, scope)
        if unavailable is not None:
            return unavailable
        if not targets:
            return adapter_module._invalid_input(
                CapabilityName.DUMP_OBJECTS,
                scope,
                "targets are empty",
            )
        if not adapter_module._scope_matches_targets(scope, targets):
            return adapter_module._invalid_input(
                CapabilityName.DUMP_OBJECTS,
                scope,
                "dump scope must be partial and match the requested metadata targets",
            )

        stage_parent = self._settings.evidence_root / "native-tmp"
        stage_root = stage_parent / f"dump-{uuid4().hex}"
        try:
            stage_root.mkdir(parents=True, exist_ok=False)
        except OSError:
            return _dump_stage_setup_failure(scope)

        try:
            try:
                reply = await self._transport.call(
                    self._server_spec(NativeServer.DUMP),
                    NativeTool.DUMP_OBJECTS,
                    {
                        "objects": [item.reference for item in targets],
                        "target_dir": str(stage_root),
                        "merge_into_repo": False,
                        "confirm_merge_dev": False,
                        "force_full": False,
                        "target": "dev",
                        "manage_session": False,
                        "force_close": False,
                        "reopen_designer": False,
                    },
                    controls,
                )
                payload = adapter_module._require_ok(reply, CapabilityName.DUMP_OBJECTS)
                dumped = payload.get("dumpedPaths")
                if not isinstance(dumped, list):
                    raise adapter_module._protocol(
                        "dump_objects response must contain dumpedPaths array"
                    )

                paths: list[SourcePath] = []
                for value in dumped:
                    if not isinstance(value, str):
                        raise adapter_module._protocol("dumped path must be a string")
                    normalized = value.replace("\\", "/")
                    if normalized.endswith(_DUMP_JUNK_SUFFIXES):
                        continue
                    try:
                        source_path = SourcePath(normalized)
                    except ValueError as exc:
                        raise adapter_module._protocol(
                            "dumped path must be relative and safe"
                        ) from exc
                    if not _dump_path_matches_targets(source_path, targets):
                        raise adapter_module._protocol(
                            "dumped path is outside the requested metadata object roots"
                        )
                    paths.append(source_path)

                if not paths:
                    raise adapter_module._protocol(
                        "successful dump_objects returned no source files"
                    )

                try:
                    stage_identity = capture_root_identity(stage_root)
                    workspace_identity = capture_root_identity(self._settings.workspace_root)
                    for path in paths:
                        parts = PurePosixPath(path.value).parts
                        content = read_source_anchored(stage_root, stage_identity, parts)
                        write_source_anchored(
                            self._settings.workspace_root,
                            workspace_identity,
                            parts,
                            content,
                        )
                except (AnchoredPathError, OSError):
                    return _dump_publish_unknown(scope, reply.duration_seconds)

                evidence = tuple(
                    EvidenceRef(
                        f"onec-mcp-dump-{uuid4().hex}",
                        EvidenceKind.SOURCE_DUMP,
                        str(adapter_module._under_root(self._settings.workspace_root, path)),
                    )
                    for path in paths
                )
                return OperationResult(
                    CapabilityName.DUMP_OBJECTS,
                    OperationStatus.SUCCEEDED,
                    reply.duration_seconds,
                    scope,
                    value=tuple(paths),
                    affected_resources=scope.resources,
                    evidence=evidence,
                    diagnostics=adapter_module._reply_diagnostics(reply),
                )
            except McpTransportError as exc:
                return adapter_module._transport_failure(
                    CapabilityName.DUMP_OBJECTS,
                    scope,
                    exc,
                    mutating=True,
                )
        finally:
            shutil.rmtree(stage_root, ignore_errors=True)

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


def _dump_path_matches_targets(
    path: SourcePath,
    targets: Sequence[ConfigurationTarget],
) -> bool:
    value = path.value.casefold()
    for target in targets:
        root_target = ConfigurationTarget(target.object_type, target.name)
        try:
            root = metadata_root_source_path(root_target).value
        except ValueError:
            continue
        root_folded = root.casefold()
        if value == root_folded:
            return True
        object_root = root_folded.removesuffix(".xml") + "/"
        if value.startswith(object_root):
            return True
    return False


def _dump_stage_setup_failure(
    scope: OperationScope,
) -> OperationResult[tuple[SourcePath, ...]]:
    return OperationResult(
        CapabilityName.DUMP_OBJECTS,
        OperationStatus.FAILED,
        0.0,
        scope,
        failure=OperationFailure(
            FailureKind.INTERNAL,
            "native dump staging directory could not be created",
            Retryability.SAFE,
            MutationState.NOT_MUTATED,
        ),
    )


def _dump_publish_unknown(
    scope: OperationScope,
    duration: float,
) -> OperationResult[tuple[SourcePath, ...]]:
    return OperationResult(
        CapabilityName.DUMP_OBJECTS,
        OperationStatus.UNKNOWN,
        duration,
        scope,
        affected_resources=scope.resources,
        diagnostics=(
            Diagnostic.bounded(
                "onec_mcp.dump_publish_failed",
                "native dump completed but staged source could not be published safely",
            ),
        ),
        failure=OperationFailure(
            FailureKind.UNKNOWN_STATE,
            "native dump publication is incomplete; reconcile the workspace before retry",
            Retryability.AFTER_RECONCILIATION,
            MutationState.UNKNOWN,
        ),
    )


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
