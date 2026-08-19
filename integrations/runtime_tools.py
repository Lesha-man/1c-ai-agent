from __future__ import annotations

from collections.abc import Sequence
from time import perf_counter
from typing import cast

from tools.metadata_inspection import (
    MetadataInspection,
    MetadataInspectionRequest,
    MetadataInspectionTools,
)
from tools.onec import (
    DEFAULT_CONTROLS,
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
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
    SearchMatch,
    SourcePath,
    TestObservation,
    TestScenarioId,
    TextSnapshot,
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
    ) -> None:
        self._mcp = mcp
        self._cli = cli
        self._workspace = workspace
        self._enterprise = enterprise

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
        return CapabilityManifest(
            (
                _capability(mcp, CapabilityName.SEARCH_CODE),
                _capability(mcp, CapabilityName.READ_TEXT),
                _optional_read_only_capability(mcp, CapabilityName.INSPECT_METADATA),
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
            )
        )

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
        return await cast(MetadataInspectionTools, self._mcp).inspect_metadata(request, controls)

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
        return await self._mcp.load_changes(paths, scope, controls)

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
