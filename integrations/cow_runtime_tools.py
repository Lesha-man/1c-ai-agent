from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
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

from .cow_workspace import CopyOnWriteFilesystemWorkspace
from .onec_mcp.source_layout import metadata_object_folder, metadata_root_source_path
from .runtime_tools import ProductOneCTools
from .scoped_workspace import ScopedRuntimeWorkspace

_Stop = tuple[OperationStatus, FailureKind, Retryability, str]
_UTF8_BOM = b"\xef\xbb\xbf"


def cow_mutation_roots(target: ConfigurationTarget) -> tuple[WorkspacePath, WorkspacePath]:
    folder = metadata_object_folder(target.object_type)
    if folder is None:
        raise ValueError("workspace COW preparation cannot derive the target object root")
    root_target = ConfigurationTarget(target.object_type, target.name)
    return (
        WorkspacePath(metadata_root_source_path(root_target).value),
        WorkspacePath(f"{folder}/{target.name}"),
    )


_cow_mutation_roots = cow_mutation_roots


def _preserve_source_text_format(content: str, before: bytes) -> str:
    """Keep source representation stable when the semantic editor returns normalized text."""

    has_bom = before.startswith(_UTF8_BOM)
    source = before[len(_UTF8_BOM) :] if has_bom else before
    text = content.removeprefix("\ufeff")

    crlf = source.count(b"\r\n")
    bare_lf = source.count(b"\n") - crlf
    bare_cr = source.count(b"\r") - crlf
    if crlf and bare_lf == 0 and bare_cr == 0:
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    elif bare_lf and crlf == 0 and bare_cr == 0:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    elif bare_cr and crlf == 0 and bare_lf == 0:
        text = text.replace("\r\n", "\n").replace("\n", "\r")

    return ("\ufeff" if has_bom else "") + text


class CowOperationStopped(RuntimeError):
    def __init__(self, outcome: _Stop) -> None:
        super().__init__(outcome[3])
        self.outcome = outcome


@dataclass(frozen=True, slots=True)
class CowOperationBudget:
    controls: OperationControls

    @classmethod
    def start(cls, controls: OperationControls) -> CowOperationBudget:
        deadlines: list[datetime] = []
        if controls.deadline is not None:
            deadlines.append(controls.deadline.astimezone(UTC))
        if controls.timeout_seconds is not None:
            deadlines.append(datetime.now(UTC) + timedelta(seconds=controls.timeout_seconds))
        return cls(
            OperationControls(
                timeout_seconds=None,
                deadline=min(deadlines) if deadlines else None,
                cancellation=controls.cancellation,
            )
        )

    def stop(self) -> _Stop | None:
        cancellation = self.controls.cancellation
        if cancellation is not None and cancellation.is_cancelled:
            return (
                OperationStatus.CANCELLED,
                FailureKind.CANCELLED,
                Retryability.NEVER,
                "workspace COW preparation was cancelled before dump",
            )
        deadline = self.controls.deadline
        if deadline is not None and datetime.now(deadline.tzinfo) >= deadline:
            return (
                OperationStatus.FAILED,
                FailureKind.TIMEOUT,
                Retryability.SAFE,
                "workspace COW preparation exhausted the dump operation deadline",
            )
        return None

    def check(self) -> None:
        stopped = self.stop()
        if stopped is not None:
            raise CowOperationStopped(stopped)


class CopyOnWriteProductOneCTools(ProductOneCTools):
    """Product tools that preserve COW originals around source mutations and dumps."""

    async def write_text(
        self,
        path: SourcePath,
        content: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        cancellation = controls.cancellation
        if cancellation is not None and cancellation.is_cancelled:
            return await super().write_text(path, content, controls)

        logical = WorkspacePath(path.value)
        try:
            before = self._workspace.read_bytes(logical)
        except (OSError, WorkspaceError, KeyError):
            # Preserve ProductOneCTools' audited unavailable/unsafe failure semantics.
            return await super().write_text(path, content, controls)
        return await super().write_text(
            path,
            _preserve_source_text_format(content, before),
            controls,
        )

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        started = perf_counter()
        prepared_controls, failure = await prepare_cow_dump_workspace(
            self._workspace,
            targets,
            scope,
            controls,
        )
        if failure is not None:
            return failure
        result = await super().dump_objects(targets, scope, prepared_controls)
        return replace(result, duration_seconds=max(0.0, perf_counter() - started))


async def prepare_cow_dump_workspace(
    workspace: object,
    targets: Sequence[ConfigurationTarget],
    scope: OperationScope,
    controls: OperationControls = DEFAULT_CONTROLS,
    *,
    additional_paths: Sequence[WorkspacePath] = (),
) -> tuple[OperationControls, OperationResult[tuple[SourcePath, ...]] | None]:
    """Prepare exact COW originals before an external dump may mutate source files."""

    started = perf_counter()
    budget = CowOperationBudget.start(controls)
    stopped = budget.stop()
    if stopped is not None:
        return budget.controls, cow_prepare_failure(scope, started, *stopped)

    prepare_path = getattr(workspace, "prepare_mutation", None)
    prepare_root = getattr(workspace, "prepare_mutation_root", None)
    if not callable(prepare_root):
        return budget.controls, None

    paths = list(dict.fromkeys(additional_paths))
    roots: list[WorkspacePath] = []
    for target in targets:
        try:
            root_xml, descendants = cow_mutation_roots(target)
        except ValueError:
            return budget.controls, cow_prepare_failure(
                scope,
                started,
                OperationStatus.FAILED,
                FailureKind.SOURCE_VALIDATION,
                Retryability.NEVER,
                "workspace COW preparation cannot derive the target object root",
            )
        if root_xml not in paths:
            paths.append(root_xml)
        if descendants not in roots:
            roots.append(descendants)

    budget_aware = isinstance(
        workspace,
        (CopyOnWriteFilesystemWorkspace, ScopedRuntimeWorkspace),
    )
    try:
        for path in paths:
            budget.check()
            if budget_aware and callable(prepare_path):
                await asyncio.to_thread(prepare_path, path, budget.check)
            elif callable(prepare_path):
                await asyncio.to_thread(prepare_path, path)
            elif budget_aware:
                await asyncio.to_thread(prepare_root, path, budget.check)
            else:
                await asyncio.to_thread(prepare_root, path)
            budget.check()
        for root in roots:
            budget.check()
            if budget_aware:
                await asyncio.to_thread(prepare_root, root, budget.check)
            else:
                await asyncio.to_thread(prepare_root, root)
            budget.check()
    except CowOperationStopped as exc:
        return budget.controls, cow_prepare_failure(scope, started, *exc.outcome)
    except WorkspaceError:
        return budget.controls, cow_prepare_failure(
            scope,
            started,
            OperationStatus.FAILED,
            FailureKind.SOURCE_VALIDATION,
            Retryability.NEVER,
            "workspace COW preparation failed before external source dump",
        )
    return budget.controls, None


def cow_prepare_failure(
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


__all__ = [
    "CopyOnWriteProductOneCTools",
    "cow_mutation_roots",
    "prepare_cow_dump_workspace",
]
