from __future__ import annotations

from typing import cast

import pytest

from agent.discovery import DiscoveryEngine, DiscoveryRequest
from tools.onec import (
    CapabilityManifest,
    CapabilityName,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    SearchMatch,
)


class _SearchOnlyTools:
    def __init__(self) -> None:
        self.search_calls: list[str] = []

    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(())

    async def search_code(
        self,
        query: str,
        controls: OperationControls,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del controls
        self.search_calls.append(query)
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=(),
        )


@pytest.mark.asyncio
async def test_explicit_goal_identifiers_avoid_broad_prose_searches() -> None:
    tools = _SearchOnlyTools()
    engine = DiscoveryEngine(
        cast(OneCTools, tools),
        source_revision="revision",
        source_origin="fixture",
    )
    goal = (
        "В существующий справочник `CustomerOrders` добавьте новый реквизит "
        "`BenchmarkCanary` типа Строка(20). Других изменений не вносите."
    )
    request = DiscoveryRequest(
        goal,
        (
            "существующий",
            "справочник",
            "CustomerOrders",
            "добавьте",
            "новый",
            "реквизит",
            "BenchmarkCanary",
            "типа",
        ),
    )

    bundle = await engine.discover(request)

    assert tools.search_calls == ["CustomerOrders", "BenchmarkCanary"]
    assert bundle.search_terms == request.search_terms
    assert "search-term-budget" in bundle.truncation_reasons


@pytest.mark.asyncio
async def test_unquoted_discovery_terms_keep_existing_budget_semantics() -> None:
    tools = _SearchOnlyTools()
    engine = DiscoveryEngine(
        cast(OneCTools, tools),
        source_revision="revision",
        source_origin="fixture",
    )
    request = DiscoveryRequest(
        "Find order validation behavior",
        ("order", "validation", "behavior"),
    )

    await engine.discover(request)

    assert tools.search_calls == ["order", "validation", "behavior"]
