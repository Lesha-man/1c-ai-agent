from __future__ import annotations

from typing import cast

import pytest

from agent.discovery import DiscoveryEngine, DiscoveryRequest
from tools.onec import (
    CapabilityName,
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
    TextSnapshot,
)


class ReadCancelTools:
    def __init__(self) -> None:
        self.paths = (
            SourcePath("CommonModules/A/Ext/Module.bsl"),
            SourcePath("CommonModules/B/Ext/Module.bsl"),
        )
        self.read_calls: list[str] = []

    async def search_code(
        self, query: str, controls: OperationControls
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del query, controls
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=tuple(SearchMatch(path, path.value, 1) for path in self.paths),
        )

    async def read_text(
        self, path: SourcePath, controls: OperationControls
    ) -> OperationResult[TextSnapshot]:
        del controls
        self.read_calls.append(path.value)
        scope = OperationScope.partial((ResourceRef.from_source_path(path),))
        result: OperationResult[object] = OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.CANCELLED,
            0.0,
            scope,
            failure=OperationFailure(
                FailureKind.CANCELLED,
                "cancelled read",
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
            ),
        )
        return cast(OperationResult[TextSnapshot], result)


@pytest.mark.asyncio
async def test_read_cancellation_stops_remaining_reads() -> None:
    tools = ReadCancelTools()
    engine = DiscoveryEngine(cast(OneCTools, tools), source_revision="rev", source_origin="fixture")
    bundle = await engine.discover(DiscoveryRequest("goal", ("module",)))
    assert len(tools.read_calls) == 1
    assert bundle.failures[0].operation is CapabilityName.READ_TEXT
    assert bundle.failures[0].status is OperationStatus.CANCELLED
