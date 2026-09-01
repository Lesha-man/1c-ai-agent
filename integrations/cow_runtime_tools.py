from __future__ import annotations

import asyncio
from collections.abc import Sequence
from time import perf_counter

from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    MutationState,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    Retryability,
    SourcePath,
)
from tools.workspace import WorkspaceError, WorkspacePath

from .onec_mcp.source_layout import metadata_object_folder, metadata_root_source_path
from .runtime_tools import ProductOneCTools


def _cow_mutation_roots(target: ConfigurationTarget) -> tuple[WorkspacePath, WorkspacePath]:
    folder = metadata_object_folder(target.object_type)
    if folder is None:
        raise ValueError("workspace COW preparation cannot derive the target object root")
    root_target = ConfigurationTarget(target.object_type, target.name)
    return (
        WorkspacePath(metadata_root_source_path(root_target).value),
        WorkspacePath(f"{folder}/{target.name}"),
    )


class CopyOnWriteProductOneCTools(ProductOneCTools):
    """Product tools that establish COW originals before external source dumps."""

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        prepare = getattr(self._workspace, "prepare_mutation_root", None)
        if callable(prepare):
            started = perf_counter()
            cancellation = controls.cancellation
            if cancellation is not None and cancellation.is_cancelled:
                return _cow_prepare_failure(
                    scope,
                    started,
                    OperationStatus.CANCELLED,
                    FailureKind.CANCELLED,
                    Retryability.NEVER,
                    "workspace COW preparation was cancelled before dump",
                )
            roots: list[WorkspacePath] = []
            for target in targets:
                try:
                    target_roots = _cow_mutation_roots(target)
                except ValueError:
                    return _cow_prepare_failure(
                        scope,
                        started,
                        OperationStatus.FAILED,
                        FailureKind.SOURCE_VALIDATION,
                        Retryability.NEVER,
                        "workspace COW preparation cannot derive the target object root",
                    )
                for root in target_roots:
                    if root not in roots:
                        roots.append(root)
            try:
                for root in roots:
                    if cancellation is not None and cancellation.is_cancelled:
                        return _cow_prepare_failure(
                            scope,
                            started,
                            OperationStatus.CANCELLED,
                            FailureKind.CANCELLED,
                            Retryability.NEVER,
                            "workspace COW preparation was cancelled before dump",
                        )
                    await asyncio.to_thread(prepare, root)
            except WorkspaceError:
                return _cow_prepare_failure(
                    scope,
                    started,
                    OperationStatus.FAILED,
                    FailureKind.SOURCE_VALIDATION,
                    Retryability.NEVER,
                    "workspace COW preparation failed before external source dump",
                )
        return await super().dump_objects(targets, scope, controls)


def _cow_prepare_failure(
    scope: OperationScope,
    started: float,
    status: OperationStatus,
    kind: FailureKind,
    retryability: Retryability,
    message: str,
) -> OperationResult[tuple[SourcePath, ...]]:
    from tools.onec import OperationFailure

    return OperationResult(
        CapabilityName.DUMP_OBJECTS,
        status,
        max(0.0, perf_counter() - started),
        scope,
        failure=OperationFailure(
            kind,
            message,
            retryability,
            MutationState.NOT_MUTATED,
        ),
    )


__all__ = ["CopyOnWriteProductOneCTools"]
