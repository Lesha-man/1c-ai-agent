from __future__ import annotations

import hashlib
from collections.abc import Sequence
from time import perf_counter

from agent.change_policy import MutationTarget
from tools.acceptance import AcceptanceScenario
from tools.metadata_inspection import MetadataInspection, MetadataInspectionRequest
from tools.onec import (
    DEFAULT_CONTROLS,
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    MutationState,
    OneCTools,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
    SearchMatch,
    SourcePath,
    TestObservation,
    TestScenarioId,
    TextSnapshot,
)
from tools.workspace import WorkspaceError, WorkspacePath

from .onec_extension import OneCExtensionAdapter
from .runtime_tools import ProductOneCTools
from .scoped_workspace import ScopedRuntimeWorkspace


class ChangeModeOneCTools:
    """Route infobase mutation/check operations to the durably selected source target."""

    def __init__(
        self,
        base: ProductOneCTools,
        extension: OneCExtensionAdapter | None,
        workspace: ScopedRuntimeWorkspace,
    ) -> None:
        self._base = base
        self._extension = extension
        self._workspace = workspace

    def replace_test_environment(self, *, mcp: OneCTools, cli: OneCTools) -> None:
        self._base.replace_test_environment(mcp=mcp, cli=cli)

    def capabilities(self) -> CapabilityManifest:
        base = self._base.capabilities()
        if self._workspace.mutation_target is not MutationTarget.EXTENSION:
            return base
        if self._extension is None:
            return CapabilityManifest(
                tuple(
                    _extension_unavailable(item)
                    if item.name
                    in {
                        CapabilityName.LOAD_CHANGES,
                        CapabilityName.CHECK_CONFIGURATION,
                        CapabilityName.UPDATE_DATABASE,
                    }
                    else item
                    for item in base.capabilities
                )
            )
        extension = self._extension.capabilities()
        replacements = {item.name: item for item in extension.capabilities}
        return CapabilityManifest(
            tuple(replacements.get(item.name, item) for item in base.capabilities)
        )

    async def search_code(
        self,
        query: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        return await self._base.search_code(query, controls)

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TextSnapshot]:
        if self._workspace.mutation_target is not MutationTarget.EXTENSION:
            return await self._base.read_text(path, controls)
        started = perf_counter()
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return OperationResult(
                CapabilityName.READ_TEXT,
                OperationStatus.CANCELLED,
                0.0,
                OperationScope.partial((ResourceRef.from_source_path(path),)),
                failure=OperationFailure(
                    FailureKind.CANCELLED,
                    "extension source read cancelled before I/O",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        try:
            raw = self._workspace.read_bytes(WorkspacePath(path.value))
            content = raw.decode("utf-8")
        except (WorkspaceError, UnicodeError):
            return OperationResult(
                CapabilityName.READ_TEXT,
                OperationStatus.FAILED,
                max(0.0, perf_counter() - started),
                OperationScope.partial((ResourceRef.from_source_path(path),)),
                failure=OperationFailure(
                    FailureKind.SOURCE_VALIDATION,
                    "selected extension source is unavailable or not UTF-8",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            max(0.0, perf_counter() - started),
            OperationScope.partial((ResourceRef.from_source_path(path),)),
            value=TextSnapshot(path, content, hashlib.sha256(raw).hexdigest()),
        )

    async def inspect_metadata(
        self,
        request: MetadataInspectionRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[MetadataInspection]:
        return await self._base.inspect_metadata(request, controls)

    async def write_text(
        self,
        path: SourcePath,
        content: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        return await self._base.write_text(path, content, controls)

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        if self._workspace.mutation_target is MutationTarget.EXTENSION:
            return OperationResult(
                CapabilityName.DUMP_OBJECTS,
                OperationStatus.UNAVAILABLE,
                0.0,
                scope,
                failure=OperationFailure(
                    FailureKind.CAPABILITY_UNAVAILABLE,
                    "base-object dump is disabled after extension mutation target selection",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        return await self._base.dump_objects(targets, scope, controls)

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        if self._workspace.mutation_target is not MutationTarget.EXTENSION:
            return await self._base.load_changes(paths, scope, controls)
        if self._extension is None:
            return _extension_unavailable_result(CapabilityName.LOAD_CHANGES, scope)
        return await self._extension.load_changes(tuple(paths), scope, controls)

    async def check_configuration(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        if self._workspace.mutation_target is not MutationTarget.EXTENSION:
            return await self._base.check_configuration(controls)
        if self._extension is None:
            return _extension_unavailable_result(
                CapabilityName.CHECK_CONFIGURATION,
                OperationScope.full(),
            )
        return await self._extension.check_configuration(controls)

    async def update_database(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        if self._workspace.mutation_target is not MutationTarget.EXTENSION:
            return await self._base.update_database(controls)
        if self._extension is None:
            return _extension_unavailable_result(
                CapabilityName.UPDATE_DATABASE,
                OperationScope.full(),
            )
        return await self._extension.update_database(controls)

    async def run_test(
        self,
        scenario: TestScenarioId,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TestObservation]:
        return await self._base.run_test(scenario, controls)

    async def run_acceptance(
        self,
        scenario: AcceptanceScenario,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TestObservation]:
        return await self._base.run_acceptance(scenario, controls)


def _extension_unavailable(capability: Capability) -> Capability:
    return Capability(
        capability.name,
        False,
        capability.mutation_effect,
        capability.supports_partial,
        capability.requires_baseline,
        capability.supports_cancellation,
        limitations=capability.limitations,
        unavailable_reason="no validated task extension source is configured",
    )


def _extension_unavailable_result(
    operation: CapabilityName,
    scope: OperationScope,
) -> OperationResult[None]:
    return OperationResult(
        operation,
        OperationStatus.UNAVAILABLE,
        0.0,
        scope,
        failure=OperationFailure(
            FailureKind.CAPABILITY_UNAVAILABLE,
            "no validated task extension source is configured",
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


__all__ = ["ChangeModeOneCTools"]
