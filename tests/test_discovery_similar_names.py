from __future__ import annotations

import hashlib
from typing import cast

import pytest

from agent.discovery import DiscoveryEngine, DiscoveryRequest
from tools.onec import (
    CapabilityName,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SearchMatch,
    SourcePath,
    TextSnapshot,
)


class SimilarNameTools:
    def __init__(self) -> None:
        self.paths = (
            SourcePath("Documents/Order/Ext/ObjectModule.bsl"),
            SourcePath("Documents/OrderArchive/Ext/ObjectModule.bsl"),
        )

    async def search_code(
        self,
        query: str,
        controls: OperationControls,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del query, controls
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=tuple(SearchMatch(path, "Order validation", 1) for path in self.paths),
        )

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls,
    ) -> OperationResult[TextSnapshot]:
        del controls
        content = "Процедура Проверить()\nКонецПроцедуры\n"
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.partial((ResourceRef.from_source_path(path),)),
            value=TextSnapshot(path, content, digest),
        )


@pytest.mark.asyncio
async def test_similarly_named_objects_remain_explicit_candidates() -> None:
    tools = SimilarNameTools()
    engine = DiscoveryEngine(
        cast(OneCTools, tools),
        source_revision="fixture-revision",
        source_origin="fixture",
    )

    bundle = await engine.discover(
        DiscoveryRequest("Find order validation", ("Order",))
    )

    assert {item.target.name for item in bundle.candidates if item.target is not None} == {
        "Order",
        "OrderArchive",
    }
    assert all(item.ambiguous for item in bundle.candidates)
    assert any("multiple plausible resources" in item for item in bundle.unresolved_questions)
