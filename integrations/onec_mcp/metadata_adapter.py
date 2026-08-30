from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from threading import Event
from time import perf_counter

from integrations.metadata_inspection import inspect_metadata_source
from tools.metadata_inspection import (
    MAX_SOURCE_REVISION_CHARS,
    MetadataInspection,
    MetadataInspectionError,
    MetadataInspectionRequest,
    MetadataOwnership,
)
from tools.onec import (
    DEFAULT_CONTROLS,
    Capability,
    CapabilityManifest,
    CapabilityName,
    Diagnostic,
    FailureKind,
    MutationEffect,
    MutationState,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
    SearchMatch,
)

from .adapter import MAX_SEARCH_RESULTS, OneCMcpSettings
from .hardened_adapter import OneCMcpTools as _HardenedOneCMcpTools
from .source_search_index import (
    PersistentSourceSearchIndex,
    SourceSearchIndexCancelled,
    SourceSearchIndexError,
)
from .transport import McpTransport


class OneCMcpTools(_HardenedOneCMcpTools):
    """Hardened 1C adapter with repository-owned indexed read-only source access."""

    def __init__(
        self,
        settings: OneCMcpSettings,
        *,
        transport: McpTransport | None = None,
        environ: Mapping[str, str] | None = None,
        source_revision: str = "local",
    ) -> None:
        revision = source_revision.strip()
        if not revision:
            raise ValueError("metadata inspection source revision must not be empty")
        if len(revision) > MAX_SOURCE_REVISION_CHARS:
            raise ValueError("metadata inspection source revision exceeds the contract bound")
        super().__init__(settings, transport=transport, environ=environ)
        self._metadata_source_revision = revision
        self._source_search_index = PersistentSourceSearchIndex(
            settings.source_root,
            _source_index_root(settings),
            revision,
        )

    def capabilities(self) -> CapabilityManifest:
        base = super().capabilities()
        read = base.get(CapabilityName.READ_TEXT)
        available = read is not None and read.available
        reason = (
            None
            if available
            else (
                read.unavailable_reason
                if read is not None and read.unavailable_reason
                else "configured metadata source is unavailable"
            )
        )
        inspection = Capability(
            CapabilityName.INSPECT_METADATA,
            available,
            MutationEffect.READ_ONLY,
            True,
            False,
            True,
            limitations=(
                "bounded normalized exported-source metadata only",
                "supported kinds: Catalog, Document, InformationRegister, AccumulationRegister, CommonModule",
                "this adapter owns the configured base source; change-mode routing may add extension scope",
            ),
            unavailable_reason=reason,
        )
        items = list(base.capabilities)
        insert_at = next(
            (
                index + 1
                for index, item in enumerate(items)
                if item.name is CapabilityName.READ_TEXT
            ),
            len(items),
        )
        items.insert(insert_at, inspection)
        return CapabilityManifest(tuple(items))

    async def search_code(
        self,
        query: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        scope = OperationScope.full()
        if not query.strip():
            return OperationResult(
                CapabilityName.SEARCH_CODE,
                OperationStatus.FAILED,
                0.0,
                scope,
                failure=OperationFailure(
                    FailureKind.INVALID_INPUT,
                    "query is empty",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        unavailable = self._require_available(CapabilityName.SEARCH_CODE, scope)
        if unavailable is not None:
            return unavailable
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _search_cancelled(0.0)
        timeout = _remaining_timeout(controls)
        if timeout <= 0:
            return _search_timed_out(0.0)

        started = perf_counter()
        stop = Event()

        def cancelled() -> bool:
            return stop.is_set() or (
                controls.cancellation is not None and controls.cancellation.is_cancelled
            )

        worker = asyncio.create_task(
            asyncio.to_thread(
                self._source_search_index.search,
                query,
                max_results=MAX_SEARCH_RESULTS,
                case_insensitive=True,
                cancelled=cancelled,
            )
        )
        try:
            indexed = await asyncio.wait_for(asyncio.shield(worker), timeout=timeout)
        except TimeoutError:
            stop.set()
            with suppress(BaseException):
                await worker
            return _search_timed_out(perf_counter() - started)
        except asyncio.CancelledError:
            stop.set()
            with suppress(BaseException):
                await worker
            raise
        except SourceSearchIndexCancelled:
            return _search_cancelled(perf_counter() - started)
        except SourceSearchIndexError as exc:
            kind = FailureKind.INVALID_INPUT if exc.invalid_pattern else FailureKind.SOURCE_VALIDATION
            return OperationResult(
                CapabilityName.SEARCH_CODE,
                OperationStatus.FAILED,
                perf_counter() - started,
                scope,
                diagnostics=(Diagnostic.bounded("source_index.search", str(exc)),),
                failure=OperationFailure(
                    kind,
                    str(exc),
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _search_cancelled(perf_counter() - started)
        refresh = indexed.refresh
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            perf_counter() - started,
            scope,
            value=indexed.matches,
            diagnostics=(
                Diagnostic.bounded(
                    "source_index.refresh",
                    "persistent source index refreshed "
                    f"files={refresh.files} added={refresh.added} changed={refresh.changed} "
                    f"removed={refresh.removed} reread_bytes={refresh.bytes_read} "
                    f"trigram={indexed.used_trigram}",
                ),
            ),
        )

    async def inspect_metadata(
        self,
        request: MetadataInspectionRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[MetadataInspection]:
        scope = OperationScope.partial((ResourceRef.from_target(request.target),))
        unavailable = self._require_available(CapabilityName.INSPECT_METADATA, scope)
        if unavailable is not None:
            return unavailable
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _cancelled(scope, 0.0)
        timeout = _remaining_timeout(controls)
        if timeout <= 0:
            return _timed_out(scope, 0.0)
        started = perf_counter()
        try:
            inspection = await asyncio.wait_for(
                asyncio.to_thread(
                    inspect_metadata_source,
                    self._settings.source_root,
                    request,
                    source_revision=self._metadata_source_revision,
                    ownership=MetadataOwnership.BASE,
                ),
                timeout=timeout,
            )
        except TimeoutError:
            return _timed_out(scope, perf_counter() - started)
        except MetadataInspectionError as exc:
            return _inspection_failure(scope, exc, perf_counter() - started)
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _cancelled(scope, perf_counter() - started)
        return OperationResult(
            CapabilityName.INSPECT_METADATA,
            OperationStatus.SUCCEEDED,
            perf_counter() - started,
            scope,
            value=inspection,
        )


def _source_index_root(settings: OneCMcpSettings) -> Path:
    # Local runtime passes <task_root>/<task_id>/evidence/mcp. The third parent is
    # therefore the persistent task_root shared by future tasks for this source.
    shared = Path(os.path.abspath(settings.evidence_root.parent.parent.parent))
    source = settings.source_root
    if shared == source or shared.is_relative_to(source):
        return settings.evidence_root / ".source-search-index"
    return shared / ".source-search-index"


def _inspection_failure(
    scope: OperationScope,
    exc: MetadataInspectionError,
    duration: float,
) -> OperationResult[MetadataInspection]:
    return OperationResult(
        CapabilityName.INSPECT_METADATA,
        OperationStatus.FAILED,
        duration,
        scope,
        diagnostics=(Diagnostic.bounded(f"metadata.{exc.kind.value}", exc.message),),
        failure=OperationFailure(
            FailureKind.SOURCE_VALIDATION,
            exc.message,
            Retryability.NEVER,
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


def _search_cancelled(duration: float) -> OperationResult[tuple[SearchMatch, ...]]:
    return OperationResult(
        CapabilityName.SEARCH_CODE,
        OperationStatus.CANCELLED,
        duration,
        OperationScope.full(),
        failure=OperationFailure(
            FailureKind.CANCELLED,
            "source search was cancelled",
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


def _search_timed_out(duration: float) -> OperationResult[tuple[SearchMatch, ...]]:
    return OperationResult(
        CapabilityName.SEARCH_CODE,
        OperationStatus.FAILED,
        duration,
        OperationScope.full(),
        failure=OperationFailure(
            FailureKind.TIMEOUT,
            "source search exceeded its timeout/deadline",
            Retryability.SAFE,
            MutationState.NOT_MUTATED,
        ),
    )


def _cancelled(scope: OperationScope, duration: float) -> OperationResult[MetadataInspection]:
    return OperationResult(
        CapabilityName.INSPECT_METADATA,
        OperationStatus.CANCELLED,
        duration,
        scope,
        failure=OperationFailure(
            FailureKind.CANCELLED,
            "metadata inspection was cancelled",
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


def _timed_out(scope: OperationScope, duration: float) -> OperationResult[MetadataInspection]:
    return OperationResult(
        CapabilityName.INSPECT_METADATA,
        OperationStatus.FAILED,
        duration,
        scope,
        failure=OperationFailure(
            FailureKind.TIMEOUT,
            "metadata inspection exceeded its timeout/deadline",
            Retryability.SAFE,
            MutationState.NOT_MUTATED,
        ),
    )


__all__ = ["OneCMcpTools"]
