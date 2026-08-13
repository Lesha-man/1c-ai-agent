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


class SameRootTools:
    def __init__(self) -> None:
        self.module = SourcePath("CommonModules/Shared/Ext/Module.bsl")

    async def search_code(
        self, query: str, controls: OperationControls
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del query, controls
        matches = (
            SearchMatch(SourcePath("CommonModules/Shared.xml"), "Shared", 1),
            SearchMatch(self.module, "Shared", 1),
        )
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=matches,
        )

    async def read_text(
        self, path: SourcePath, controls: OperationControls
    ) -> OperationResult[TextSnapshot]:
        del controls
        content = (
            "<CommonModule/>\n"
            if path.value.endswith(".xml")
            else "Процедура Run() Экспорт\nКонецПроцедуры\n"
        )
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.partial((ResourceRef.from_source_path(path),)),
            value=TextSnapshot(path, content, digest),
        )


def _engine(tools: SameRootTools) -> DiscoveryEngine:
    return DiscoveryEngine(
        cast(OneCTools, tools),
        source_revision="rev",
        source_origin="fixture",
    )


@pytest.mark.asyncio
async def test_child_files_of_same_metadata_root_are_not_ambiguous() -> None:
    tools = SameRootTools()
    bundle = await _engine(tools).discover(DiscoveryRequest("goal", ("Shared",)))
    assert len(bundle.candidates) == 2
    assert not any(item.ambiguous for item in bundle.candidates)
    assert not any("multiple plausible resources" in q for q in bundle.unresolved_questions)
