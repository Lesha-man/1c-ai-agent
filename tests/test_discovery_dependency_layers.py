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


class LayerTools:
    def __init__(self) -> None:
        self.search_calls: list[str] = []
        self.document = SourcePath("Documents/Sale/Ext/ObjectModule.bsl")
        self.main = SourcePath("CommonModules/Shared/Ext/Module.bsl")
        root = "Extensions/Vendor/CommonModules/Shared"
        self.extension = SourcePath(f"{root}/Ext/Module.bsl")
        self.extension_descriptor = SourcePath(f"{root}.xml")
        self.files = {
            self.document.value: "Shared.Validate();\n",
            self.main.value: "Процедура Validate() Экспорт\nКонецПроцедуры\n",
            self.extension.value: "Процедура Validate() Экспорт\nКонецПроцедуры\n",
        }

    async def search_code(
        self, query: str, controls: OperationControls
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del controls
        self.search_calls.append(query)
        matches: tuple[SearchMatch, ...]
        if query == "task":
            matches = (
                SearchMatch(self.document, "Shared.Validate();", 1),
                SearchMatch(self.main, "Shared", 1),
            )
        elif query == "Shared":
            matches = (
                SearchMatch(SourcePath("CommonModules/Shared.xml"), "Shared", 1),
                SearchMatch(self.extension_descriptor, "Shared", 1),
            )
        else:
            matches = ()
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
        content = self.files[path.value]
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.partial((ResourceRef.from_source_path(path),)),
            value=TextSnapshot(path, content, digest),
        )


def _engine(tools: LayerTools) -> DiscoveryEngine:
    return DiscoveryEngine(
        cast(OneCTools, tools),
        source_revision="rev",
        source_origin="fixture",
    )


@pytest.mark.asyncio
async def test_dependency_lookup_verifies_all_layers_even_with_existing_candidate() -> None:
    tools = LayerTools()
    bundle = await _engine(tools).discover(DiscoveryRequest("goal", ("task",)))
    assert tools.search_calls == ["task", "Shared"]
    candidates = {item.source_path.value: item for item in bundle.candidates}
    assert tools.main.value in candidates and tools.extension.value in candidates
    assert candidates[tools.main.value].ambiguous
    assert candidates[tools.extension.value].ambiguous
    questions = bundle.unresolved_questions
    assert any("ambiguous across configuration layers" in item for item in questions)
