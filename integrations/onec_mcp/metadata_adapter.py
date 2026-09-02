from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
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
)

from .adapter import OneCMcpSettings
from .hardened_adapter import OneCMcpTools as _HardenedOneCMcpTools
from .hardening_paths import runtime_materialization_reason
from .indexed_transport import IndexedSourceMcpTransport
from .native_prefilter_transport import NativePrefilterIndexedSourceMcpTransport
from .transport import McpTransport, SdkStdioTransport

_SOURCE_SEARCH_PREBUILD_TIMEOUT_SECONDS = 900.0


class OneCMcpTools(_HardenedOneCMcpTools):
    """Hardened 1C_mcp adapter plus repository-owned read-only metadata inspection."""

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
        owns_transport = transport is None
        effective_transport = transport
        owned_indexed_transport: NativePrefilterIndexedSourceMcpTransport | None = None
        if effective_transport is None:
            owned_indexed_transport = NativePrefilterIndexedSourceMcpTransport(
                SdkStdioTransport(),
                source_root=settings.source_root,
                cache_root=_source_index_root(),
                source_revision=revision,
            )
            effective_transport = owned_indexed_transport
            try:
                # Production construction owns the expensive cold preparation. It runs
                # before the runtime can invoke a model and has a separate bound from
                # the semantic search_code operation timeout.
                owned_indexed_transport.prepare_source_search(
                    OperationControls(timeout_seconds=_SOURCE_SEARCH_PREBUILD_TIMEOUT_SECONDS)
                )
            except BaseException:
                owned_indexed_transport.close_source_monitor()
                raise
        self._source_search_transport = (
            effective_transport
            if isinstance(effective_transport, IndexedSourceMcpTransport)
            else None
        )
        super().__init__(settings, transport=effective_transport, environ=environ)
        if owns_transport:
            # The indexed transport is still repository-owned production transport.
            # Preserve the hardened adapter's exact executable-materialization and
            # disposable-database trust boundaries instead of treating it like an
            # externally supplied test transport.
            self._require_database_for_mutation = True
            self._validate_runtime = True
            reason = runtime_materialization_reason(settings.upstream_root)
            if reason is not None:
                self._materialization_reason = reason
        self._metadata_source_revision = revision

    def invalidate_source_search(self) -> None:
        if self._source_search_transport is not None:
            self._source_search_transport.invalidate_source_search()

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


def _source_index_root() -> Path:
    # Search contents are a local performance cache and must never become part of
    # runtime evidence or benchmark artifacts. The user-private temp directory is
    # outside those trees; a cache miss merely rebuilds the index.
    return Path(tempfile.gettempdir()) / "onec-ai-source-index"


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
