from __future__ import annotations

from collections.abc import Sequence
from typing import cast

from tools.onec import (
    DEFAULT_CONTROLS,
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    MutationEffect,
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

from ._types import EnterpriseBackend


class EnterpriseSurface:
    """OneCTools surface for capabilities not owned by Enterprise acceptance."""

    _backend: EnterpriseBackend

    def capabilities(self) -> CapabilityManifest:
        reason = "enterprise acceptance adapter intentionally does not own this capability"
        unavailable = self._backend.availability_reason()
        entries: list[Capability] = []
        for name, effect in (
            (CapabilityName.SEARCH_CODE, MutationEffect.READ_ONLY),
            (CapabilityName.READ_TEXT, MutationEffect.READ_ONLY),
            (CapabilityName.WRITE_TEXT, MutationEffect.WORKSPACE),
            (CapabilityName.DUMP_OBJECTS, MutationEffect.WORKSPACE),
            (CapabilityName.LOAD_CHANGES, MutationEffect.INFOBASE),
            (CapabilityName.CHECK_CONFIGURATION, MutationEffect.READ_ONLY),
            (CapabilityName.UPDATE_DATABASE, MutationEffect.INFOBASE),
        ):
            entries.append(
                Capability(
                    name=name,
                    available=False,
                    mutation_effect=effect,
                    supports_partial=False,
                    requires_baseline=effect is not MutationEffect.READ_ONLY,
                    supports_cancellation=False,
                    unavailable_reason=reason,
                )
            )
        entries.append(
            Capability(
                name=CapabilityName.RUN_TEST,
                available=unavailable is None,
                mutation_effect=MutationEffect.INFOBASE,
                supports_partial=False,
                requires_baseline=True,
                supports_cancellation=True,
                limitations=(
                    "disposable TEST infobases only",
                    "versioned repository-owned Enterprise scenarios only",
                ),
                unavailable_reason=unavailable,
            )
        )
        return CapabilityManifest(tuple(entries))

    async def search_code(
        self, query: str, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del query, controls
        return cast(
            OperationResult[tuple[SearchMatch, ...]],
            self._unavailable(CapabilityName.SEARCH_CODE),
        )

    async def read_text(
        self, path: SourcePath, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[TextSnapshot]:
        del path, controls
        return cast(
            OperationResult[TextSnapshot], self._unavailable(CapabilityName.READ_TEXT)
        )

    async def write_text(
        self,
        path: SourcePath,
        content: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        del path, content, controls
        return cast(OperationResult[None], self._unavailable(CapabilityName.WRITE_TEXT))

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        del targets, scope, controls
        return cast(
            OperationResult[tuple[SourcePath, ...]],
            self._unavailable(CapabilityName.DUMP_OBJECTS),
        )

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        del paths, scope, controls
        return cast(OperationResult[None], self._unavailable(CapabilityName.LOAD_CHANGES))

    async def check_configuration(
        self, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[None]:
        del controls
        return cast(
            OperationResult[None], self._unavailable(CapabilityName.CHECK_CONFIGURATION)
        )

    async def update_database(
        self, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[None]:
        del controls
        return cast(
            OperationResult[None], self._unavailable(CapabilityName.UPDATE_DATABASE)
        )

    def _unavailable(
        self,
        operation: CapabilityName,
        *,
        scope: OperationScope | None = None,
        message: str | None = None,
        duration: float = 0.0,
    ) -> OperationResult[object]:
        reason = message or "capability unavailable from Enterprise acceptance adapter"
        return OperationResult(
            operation=operation,
            status=OperationStatus.UNAVAILABLE,
            duration_seconds=duration,
            scope=scope or OperationScope.full(),
            failure=OperationFailure(
                kind=FailureKind.CAPABILITY_UNAVAILABLE,
                message=reason,
                retryability=Retryability.NEVER,
                mutation_state=MutationState.NOT_MUTATED,
            ),
        )
