from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from time import perf_counter
from typing import cast

from integrations.metadata_inspection import inspect_metadata_source
from integrations.onec_mcp.source_layout import metadata_root_source_path
from tools.acceptance import AcceptanceScenario, AcceptanceTools
from tools.backends import (
    BackendSelectionPolicy,
    BackendTrust,
    CapabilityBackendSelection,
    OneCToolBackend,
    ToolBackendDescriptor,
    ToolBackendIdentity,
    ToolBackendSelectionManifest,
    select_backend,
)
from tools.metadata_inspection import (
    MetadataInspection,
    MetadataInspectionError,
    MetadataInspectionRequest,
    MetadataInspectionTools,
    MetadataOwnership,
)
from tools.onec import (
    DEFAULT_CONTROLS,
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    Diagnostic,
    FailureKind,
    MutationEffect,
    MutationState,
    OneCTools,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceKind,
    ResourceRef,
    Retryability,
    ScopeKind,
    SearchMatch,
    SourcePath,
    TestObservation,
    TestScenarioId,
    TextSnapshot,
)
from tools.runtime_diagnostics import (
    EventLogRequest,
    EventLogResult,
    OneCRuntimeDiagnostics,
    ReadOnlyQueryRequest,
    ReadOnlyQueryResult,
)
from tools.workspace import Workspace, WorkspaceError, WorkspacePath


class ProductOneCTools:
    """Route stable semantic capabilities to their audited production owners."""

    def __init__(
        self,
        *,
        mcp: OneCTools,
        cli: OneCTools,
        workspace: Workspace,
        enterprise: OneCTools | None = None,
        source_backend_identity: ToolBackendIdentity | None = None,
        platform_backend_identity: ToolBackendIdentity | None = None,
        workspace_backend_identity: ToolBackendIdentity | None = None,
        enterprise_backend_identity: ToolBackendIdentity | None = None,
        enterprise_backends: tuple[OneCToolBackend, ...] = (),
        enterprise_selection_policy: BackendSelectionPolicy | None = None,
        runtime_diagnostics: OneCRuntimeDiagnostics | None = None,
    ) -> None:
        if enterprise is not None and enterprise_backends:
            raise ValueError("enterprise and enterprise_backends are mutually exclusive")
        if enterprise is None and enterprise_backend_identity is not None:
            raise ValueError("enterprise_backend_identity requires enterprise")
        if not isinstance(enterprise_backends, tuple) or any(
            not isinstance(item, OneCToolBackend) for item in enterprise_backends
        ):
            raise TypeError("enterprise_backends must be OneCToolBackend values")
        if enterprise_selection_policy is None:
            enterprise_selection_policy = BackendSelectionPolicy()
        if not isinstance(enterprise_selection_policy, BackendSelectionPolicy):
            raise TypeError("enterprise_selection_policy must be BackendSelectionPolicy")
        if enterprise_backends:
            selection = select_backend(
                CapabilityName.RUN_TEST,
                tuple(item.descriptor for item in enterprise_backends),
                enterprise_selection_policy,
            )
            selected = next(
                item
                for item in enterprise_backends
                if item.identity.backend_id == selection.backend.identity.backend_id
            )
            enterprise = selected.tools
            enterprise_backend_identity = selected.identity
        self._mcp = mcp
        self._cli = cli
        self._workspace = workspace
        self._enterprise = enterprise
        self._runtime_diagnostics = runtime_diagnostics
        self._source_backend_identity = source_backend_identity or _default_backend_identity(
            "source",
            mcp,
            BackendTrust.EXTERNAL,
        )
        self._platform_backend_identity = platform_backend_identity or _default_backend_identity(
            "platform",
            cli,
            BackendTrust.OFFICIAL,
        )
        self._workspace_backend_identity = workspace_backend_identity or ToolBackendIdentity(
            "repository-workspace",
            "repository",
            "workspace-contract-v1",
            f"{type(workspace).__module__}.{type(workspace).__qualname__}",
            BackendTrust.REPOSITORY,
        )
        self._enterprise_backend_identity = (
            enterprise_backend_identity
            if enterprise_backend_identity is not None
            else (
                None
                if enterprise is None
                else _default_backend_identity(
                    "enterprise",
                    enterprise,
                    BackendTrust.EXTERNAL,
                )
            )
        )
        extension_root = getattr(workspace, "extension_root", None)
        self._extension_source_root = extension_root if isinstance(extension_root, Path) else None
        self._extension_source_revision = (
            None
            if self._extension_source_root is None
            else "extension:"
            + hashlib.sha256(f"{workspace.workspace_id}|extension".encode()).hexdigest()
        )

    def replace_test_environment(self, *, mcp: OneCTools, cli: OneCTools) -> None:
        """Atomically rebind TEST-owned adapters after authoritative environment recreation."""

        mcp_manifest = mcp.capabilities()
        cli_manifest = cli.capabilities()
        for name in (
            CapabilityName.SEARCH_CODE,
            CapabilityName.READ_TEXT,
            CapabilityName.DUMP_OBJECTS,
            CapabilityName.LOAD_CHANGES,
        ):
            _capability(mcp_manifest, name)
        for name in (CapabilityName.CHECK_CONFIGURATION, CapabilityName.UPDATE_DATABASE):
            _capability(cli_manifest, name)
        self._mcp = mcp
        self._cli = cli

    def capabilities(self) -> CapabilityManifest:
        mcp = self._mcp.capabilities()
        cli = self._cli.capabilities()
        enterprise = None if self._enterprise is None else self._enterprise.capabilities()
        inspection = _optional_read_only_capability(mcp, CapabilityName.INSPECT_METADATA)
        if inspection.available and self._extension_source_root is not None:
            inspection = Capability(
                inspection.name,
                True,
                inspection.mutation_effect,
                inspection.supports_partial,
                inspection.requires_baseline,
                inspection.supports_cancellation,
                limitations=tuple(
                    dict.fromkeys(
                        (
                            *inspection.limitations,
                            "base and task-owned extension scopes; ambiguous unpinned ownership fails closed",
                        )
                    )
                ),
            )
        capabilities = [
            _capability(mcp, CapabilityName.SEARCH_CODE),
            _capability(mcp, CapabilityName.READ_TEXT),
            inspection,
            Capability(
                CapabilityName.WRITE_TEXT,
                True,
                MutationEffect.WORKSPACE,
                True,
                True,
                True,
                limitations=("existing workspace source files only",),
            ),
            _capability(mcp, CapabilityName.DUMP_OBJECTS),
            _capability(mcp, CapabilityName.LOAD_CHANGES),
            _capability(cli, CapabilityName.CHECK_CONFIGURATION),
            _capability(cli, CapabilityName.UPDATE_DATABASE),
            (
                _unavailable_run_test()
                if enterprise is None
                else _capability(enterprise, CapabilityName.RUN_TEST)
            ),
        ]
        if self._runtime_diagnostics is not None:
            diagnostics = self._runtime_diagnostics.capabilities()
            capabilities.extend(
                (
                    _capability(diagnostics, CapabilityName.READ_ONLY_QUERY),
                    _capability(diagnostics, CapabilityName.READ_EVENT_LOG),
                )
            )
        return CapabilityManifest(tuple(capabilities))

    def backend_selection(self) -> ToolBackendSelectionManifest:
        """Return the exact capability owners used by this runtime composition."""

        effective = self.capabilities()
        source = ToolBackendDescriptor(
            self._source_backend_identity,
            self._mcp.capabilities(),
        )
        platform = ToolBackendDescriptor(
            self._platform_backend_identity,
            self._cli.capabilities(),
        )
        workspace_capability = effective.require(CapabilityName.WRITE_TEXT)
        workspace = ToolBackendDescriptor(
            self._workspace_backend_identity,
            CapabilityManifest((workspace_capability,)),
        )
        owners: tuple[
            tuple[ToolBackendDescriptor, tuple[CapabilityName, ...]],
            ...,
        ] = (
            (
                source,
                (
                    CapabilityName.SEARCH_CODE,
                    CapabilityName.READ_TEXT,
                    CapabilityName.INSPECT_METADATA,
                    CapabilityName.DUMP_OBJECTS,
                    CapabilityName.LOAD_CHANGES,
                ),
            ),
            (
                platform,
                (
                    CapabilityName.CHECK_CONFIGURATION,
                    CapabilityName.UPDATE_DATABASE,
                ),
            ),
            (workspace, (CapabilityName.WRITE_TEXT,)),
        )
        if self._enterprise is not None and self._enterprise_backend_identity is not None:
            owners = (
                *owners,
                (
                    ToolBackendDescriptor(
                        self._enterprise_backend_identity,
                        self._enterprise.capabilities(),
                    ),
                    (CapabilityName.RUN_TEST,),
                ),
            )
        if self._runtime_diagnostics is not None:
            owners = (
                *owners,
                (
                    ToolBackendDescriptor(
                        self._runtime_diagnostics.backend_identity,
                        self._runtime_diagnostics.capabilities(),
                    ),
                    (
                        CapabilityName.READ_ONLY_QUERY,
                        CapabilityName.READ_EVENT_LOG,
                    ),
                ),
            )
        selections: list[CapabilityBackendSelection] = []
        for backend, capabilities in owners:
            for name in capabilities:
                advertised = effective.get(name)
                provider_capability = backend.capabilities.get(name)
                if (
                    advertised is not None
                    and advertised.available
                    and provider_capability is not None
                    and provider_capability.available
                ):
                    selections.append(CapabilityBackendSelection(name, backend))
        return ToolBackendSelectionManifest(tuple(selections))

    async def search_code(
        self,
        query: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        return await self._mcp.search_code(query, controls)

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TextSnapshot]:
        return await self._mcp.read_text(path, controls)

    async def inspect_metadata(
        self,
        request: MetadataInspectionRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[MetadataInspection]:
        manifest = self._mcp.capabilities()
        capability = manifest.get(CapabilityName.INSPECT_METADATA)
        method = getattr(self._mcp, "inspect_metadata", None)
        if capability is None or not capability.available or method is None:
            reason = (
                capability.unavailable_reason
                if capability is not None and capability.unavailable_reason
                else "semantic metadata inspection is not implemented by the configured source adapter"
            )
            return _unavailable_metadata_inspection(request, reason)
        if request.ownership is MetadataOwnership.BASE or self._extension_source_root is None:
            return await cast(MetadataInspectionTools, self._mcp).inspect_metadata(
                request, controls
            )
        if request.ownership is MetadataOwnership.EXTENSION:
            return await self._inspect_extension_metadata(request, controls)

        base_request = MetadataInspectionRequest(request.target, MetadataOwnership.BASE)
        extension_request = MetadataInspectionRequest(
            request.target,
            MetadataOwnership.EXTENSION,
        )
        base_result, extension_result = await asyncio.gather(
            cast(MetadataInspectionTools, self._mcp).inspect_metadata(base_request, controls),
            self._inspect_extension_metadata(extension_request, controls),
        )
        for result in (base_result, extension_result):
            if result.status is OperationStatus.CANCELLED:
                return result
        base_ok = base_result.succeeded and base_result.value is not None
        extension_ok = extension_result.succeeded and extension_result.value is not None
        if base_ok and extension_ok:
            return _metadata_failure(
                request,
                "metadata.ambiguous",
                (
                    f"metadata target {request.target.reference} exists in both base and extension; "
                    "pin ownership explicitly"
                ),
            )
        if base_ok:
            return base_result if _is_metadata_not_found(extension_result) else extension_result
        if extension_ok:
            return extension_result if _is_metadata_not_found(base_result) else base_result
        if not _is_metadata_not_found(base_result):
            return base_result
        if not _is_metadata_not_found(extension_result):
            return extension_result
        return _metadata_failure(
            request,
            "metadata.not_found",
            f"metadata target not found in base or extension: {request.target.reference}",
        )

    async def _inspect_extension_metadata(
        self,
        request: MetadataInspectionRequest,
        controls: OperationControls,
    ) -> OperationResult[MetadataInspection]:
        root = self._extension_source_root
        revision = self._extension_source_revision
        if root is None or revision is None:
            return _unavailable_metadata_inspection(
                request,
                "task-owned extension metadata source is not configured",
            )
        scope = OperationScope.partial((ResourceRef.from_target(request.target),))
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return OperationResult(
                CapabilityName.INSPECT_METADATA,
                OperationStatus.CANCELLED,
                0.0,
                scope,
                failure=OperationFailure(
                    FailureKind.CANCELLED,
                    "extension metadata inspection was cancelled",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        timeout = _remaining_timeout(controls)
        if timeout <= 0:
            return _metadata_timeout(scope, 0.0)
        started = perf_counter()
        try:
            inspection = await asyncio.wait_for(
                asyncio.to_thread(
                    inspect_metadata_source,
                    root,
                    request,
                    source_revision=revision,
                    ownership=MetadataOwnership.EXTENSION,
                ),
                timeout=timeout,
            )
        except TimeoutError:
            return _metadata_timeout(scope, perf_counter() - started)
        except MetadataInspectionError as exc:
            return _metadata_failure(
                request,
                f"metadata.{exc.kind.value}",
                exc.message,
                duration=perf_counter() - started,
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return OperationResult(
                CapabilityName.INSPECT_METADATA,
                OperationStatus.CANCELLED,
                perf_counter() - started,
                scope,
                failure=OperationFailure(
                    FailureKind.CANCELLED,
                    "extension metadata inspection was cancelled",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        return OperationResult(
            CapabilityName.INSPECT_METADATA,
            OperationStatus.SUCCEEDED,
            perf_counter() - started,
            scope,
            value=inspection,
        )

    async def read_only_query(
        self,
        request: ReadOnlyQueryRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[ReadOnlyQueryResult]:
        if self._runtime_diagnostics is None:
            return cast(
                OperationResult[ReadOnlyQueryResult],
                _unavailable_runtime_diagnostic(CapabilityName.READ_ONLY_QUERY),
            )
        return await self._runtime_diagnostics.read_only_query(request, controls)

    async def read_event_log(
        self,
        request: EventLogRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[EventLogResult]:
        if self._runtime_diagnostics is None:
            return cast(
                OperationResult[EventLogResult],
                _unavailable_runtime_diagnostic(CapabilityName.READ_EVENT_LOG),
            )
        return await self._runtime_diagnostics.read_event_log(request, controls)

    async def write_text(
        self,
        path: SourcePath,
        content: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        started = perf_counter()
        scope = OperationScope.partial((ResourceRef.from_source_path(path),))
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _failure(
                CapabilityName.WRITE_TEXT,
                scope,
                OperationStatus.CANCELLED,
                FailureKind.CANCELLED,
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
                "workspace write cancelled before mutation",
                started,
            )
        try:
            encoded = content.encode("utf-8")
        except UnicodeEncodeError:
            return _failure(
                CapabilityName.WRITE_TEXT,
                scope,
                OperationStatus.FAILED,
                FailureKind.INVALID_INPUT,
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
                "workspace write content is not UTF-8 encodable",
                started,
            )
        logical = WorkspacePath(path.value)
        try:
            before = self._workspace.read_bytes(logical)
        except (OSError, WorkspaceError, KeyError):
            return _failure(
                CapabilityName.WRITE_TEXT,
                scope,
                OperationStatus.FAILED,
                FailureKind.SOURCE_VALIDATION,
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
                "workspace write target is unavailable or unsafe",
                started,
            )
        if before == encoded:
            return OperationResult(
                CapabilityName.WRITE_TEXT,
                OperationStatus.SUCCEEDED,
                max(0.0, perf_counter() - started),
                scope,
                affected_resources=scope.resources,
            )
        try:
            self._workspace.write_bytes(logical, encoded)
            after = self._workspace.read_bytes(logical)
        except (OSError, WorkspaceError, KeyError):
            return _failure(
                CapabilityName.WRITE_TEXT,
                scope,
                OperationStatus.UNKNOWN,
                FailureKind.UNKNOWN_STATE,
                Retryability.AFTER_RECONCILIATION,
                MutationState.UNKNOWN,
                "workspace write result could not be authoritatively re-read",
                started,
            )
        if after != encoded:
            return _failure(
                CapabilityName.WRITE_TEXT,
                scope,
                OperationStatus.FAILED,
                FailureKind.INTERNAL,
                Retryability.AFTER_RECONCILIATION,
                MutationState.MUTATED,
                "workspace write readback does not match requested content",
                started,
            )
        return OperationResult(
            CapabilityName.WRITE_TEXT,
            OperationStatus.SUCCEEDED,
            max(0.0, perf_counter() - started),
            scope,
            affected_resources=scope.resources,
        )

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        return await self._mcp.dump_objects(targets, scope, controls)

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        confirmed_paths = _load_paths_with_parent_confirmation(paths, scope)
        return await self._mcp.load_changes(confirmed_paths, scope, controls)

    async def check_configuration(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        return await self._cli.check_configuration(controls)

    async def update_database(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        return await self._cli.update_database(controls)

    async def run_test(
        self,
        scenario: TestScenarioId,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TestObservation]:
        if self._enterprise is None:
            return cast(OperationResult[TestObservation], _unavailable_run_test_result(scenario))
        return await self._enterprise.run_test(scenario, controls)

    async def run_acceptance(
        self,
        scenario: AcceptanceScenario,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TestObservation]:
        if self._enterprise is None or not isinstance(self._enterprise, AcceptanceTools):
            return cast(
                OperationResult[TestObservation],
                _unavailable_run_test_result(scenario.scenario_id),
            )
        return await cast(AcceptanceTools, self._enterprise).run_acceptance(scenario, controls)


def _default_backend_identity(
    role: str,
    tools: OneCTools,
    trust: BackendTrust,
) -> ToolBackendIdentity:
    implementation = f"{type(tools).__module__}.{type(tools).__qualname__}"
    return ToolBackendIdentity(
        f"configured-{role}",
        implementation,
        "runtime-configured",
        implementation,
        trust,
    )


def _load_paths_with_parent_confirmation(
    paths: Sequence[SourcePath],
    scope: OperationScope,
) -> tuple[SourcePath, ...]:
    requested = tuple(paths)
    if scope.kind is not ScopeKind.PARTIAL:
        return requested

    roots: list[SourcePath] = []
    for resource in scope.resources:
        if resource.kind is not ResourceKind.METADATA_OBJECT:
            return requested
        parts = resource.identifier.split(".")
        if len(parts) != 2:
            continue
        try:
            root = metadata_root_source_path(ConfigurationTarget(parts[0], parts[1]))
        except ValueError:
            continue
        roots.append(root)
    return tuple(dict.fromkeys((*roots, *requested)))


def _capability(manifest: CapabilityManifest, name: CapabilityName) -> Capability:
    item = manifest.get(name)
    if item is None:
        raise ValueError(f"semantic capability owner omitted {name.value}")
    return item


def _optional_read_only_capability(
    manifest: CapabilityManifest,
    name: CapabilityName,
) -> Capability:
    item = manifest.get(name)
    if item is not None:
        return item
    return Capability(
        name,
        False,
        MutationEffect.READ_ONLY,
        True,
        False,
        True,
        unavailable_reason="configured source adapter does not implement this semantic capability",
    )


def _is_metadata_not_found(result: OperationResult[MetadataInspection]) -> bool:
    return any(item.code == "metadata.not_found" for item in result.diagnostics)


def _metadata_failure(
    request: MetadataInspectionRequest,
    code: str,
    message: str,
    *,
    duration: float = 0.0,
) -> OperationResult[MetadataInspection]:
    return OperationResult(
        CapabilityName.INSPECT_METADATA,
        OperationStatus.FAILED,
        duration,
        OperationScope.partial((ResourceRef.from_target(request.target),)),
        diagnostics=(Diagnostic.bounded(code, message),),
        failure=OperationFailure(
            FailureKind.SOURCE_VALIDATION,
            message,
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


def _metadata_timeout(
    scope: OperationScope, duration: float
) -> OperationResult[MetadataInspection]:
    return OperationResult(
        CapabilityName.INSPECT_METADATA,
        OperationStatus.FAILED,
        duration,
        scope,
        failure=OperationFailure(
            FailureKind.TIMEOUT,
            "extension metadata inspection exceeded its timeout/deadline",
            Retryability.SAFE,
            MutationState.NOT_MUTATED,
        ),
    )


def _remaining_timeout(controls: OperationControls) -> float:
    values: list[float] = []
    if controls.timeout_seconds is not None:
        values.append(controls.timeout_seconds)
    if controls.deadline is not None:
        values.append((controls.deadline - datetime.now(controls.deadline.tzinfo)).total_seconds())
    return min(values) if values else 0.0


def _unavailable_metadata_inspection(
    request: MetadataInspectionRequest,
    reason: str,
) -> OperationResult[MetadataInspection]:
    scope = OperationScope.partial((ResourceRef.from_target(request.target),))
    return OperationResult(
        CapabilityName.INSPECT_METADATA,
        OperationStatus.UNAVAILABLE,
        0.0,
        scope,
        failure=OperationFailure(
            FailureKind.CAPABILITY_UNAVAILABLE,
            reason,
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


def _unavailable_run_test() -> Capability:
    return Capability(
        CapabilityName.RUN_TEST,
        False,
        MutationEffect.INFOBASE,
        False,
        True,
        False,
        unavailable_reason="Enterprise acceptance is not configured for this runtime",
    )


def _unavailable_run_test_result(scenario: TestScenarioId) -> OperationResult[object]:
    scope = OperationScope.partial((ResourceRef(ResourceKind.TEST_SCENARIO, scenario.value),))
    return OperationResult(
        CapabilityName.RUN_TEST,
        OperationStatus.UNAVAILABLE,
        0.0,
        scope,
        failure=OperationFailure(
            FailureKind.CAPABILITY_UNAVAILABLE,
            "Enterprise acceptance is not configured for this runtime",
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


def _failure(
    operation: CapabilityName,
    scope: OperationScope,
    status: OperationStatus,
    kind: FailureKind,
    retryability: Retryability,
    mutation_state: MutationState,
    message: str,
    started: float,
) -> OperationResult[None]:
    return OperationResult(
        operation,
        status,
        max(0.0, perf_counter() - started),
        scope,
        failure=OperationFailure(kind, message, retryability, mutation_state),
    )


__all__ = ["ProductOneCTools"]


def _unavailable_runtime_diagnostic(name: CapabilityName) -> OperationResult[object]:
    return OperationResult(
        name,
        OperationStatus.UNAVAILABLE,
        0.0,
        OperationScope.full(),
        failure=OperationFailure(
            FailureKind.CAPABILITY_UNAVAILABLE,
            "runtime diagnostics backend is not configured",
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )
