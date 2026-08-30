from __future__ import annotations

import asyncio
import os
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
from .indexed_transport import IndexedSourceMcpTransport
from .transport import McpTransport, SdkStdioTransport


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
        effective_transport = transport
        if effective_transport is None:
            effective_transport = IndexedSourceMcpTransport(
                SdkStdioTransport(),
                source_root=settings.source_root,
                cache_root=_source_index_root(settings),
                source_revision=revision,
            )
        super().__init__(settings, transport=effective_transport, environ=environ)
        self._metadata_source_revision = revision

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


def _source_index_root(settings: OneCMcpSettings) -> Path:
    # Local runtime evidence is <task_root>/<task_id>/evidence/mcp. Keep the
    # immutable-source cache at task_root so future tasks reuse the cold build.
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
