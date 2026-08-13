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
    Retryability,
    SearchMatch,
    SourcePath,
)


class FailureTools:
    def __init__(self, cancelled: bool) -> None:
        self.cancelled = cancelled
        self.search_calls: list[str] = []

    async def search_code(
        self, query: str, controls: OperationControls
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del controls
        self.search_calls.append(query)
        status = OperationStatus.CANCELLED if self.cancelled else OperationStatus.FAILED
        kind = FailureKind.CANCELLED if self.cancelled else FailureKind.TIMEOUT
        retryability = Retryability.NEVER if self.cancelled else Retryability.SAFE
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            status,
            0.0,
            OperationScope.full(),
            failure=OperationFailure(
                kind,
                "bounded failure",
                retryability,
                MutationState.NOT_MUTATED,
            ),
        )

    async def read_text(self, path: SourcePath, controls: OperationControls) -> object:
        raise AssertionError(f"unexpected read: {path} {controls}")


@pytest.mark.asyncio
async def test_search_cancellation_is_structured_and_stops_calls() -> None:
    tools = FailureTools(cancelled=True)
    engine = DiscoveryEngine(
        cast(OneCTools, tools), source_revision="rev", source_origin="fixture"
    )
    bundle = await engine.discover(DiscoveryRequest("goal", ("first", "second")))
    assert tools.search_calls == ["first"]
    failure = bundle.failures[0]
    assert failure.operation is CapabilityName.SEARCH_CODE
    assert failure.status is OperationStatus.CANCELLED
    assert failure.kind is FailureKind.CANCELLED
    assert failure.retryability is Retryability.NEVER


@pytest.mark.asyncio
async def test_search_timeout_preserves_retryability() -> None:
    tools = FailureTools(cancelled=False)
    engine = DiscoveryEngine(
        cast(OneCTools, tools), source_revision="rev", source_origin="fixture"
    )
    bundle = await engine.discover(DiscoveryRequest("goal", ("only",)))
    failure = bundle.failures[0]
    assert failure.status is OperationStatus.FAILED
    assert failure.kind is FailureKind.TIMEOUT
    assert failure.retryability is Retryability.SAFE
