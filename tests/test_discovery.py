from __future__ import annotations

import hashlib
from typing import cast

import pytest

from agent.discovery import DiscoveryEngine, DiscoveryRequest, resolve_source_resource
from tools.onec import (
    CapabilityName,
    OneCTools,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SearchMatch,
    SourcePath,
    TextSnapshot,
)


class FakeDiscoveryTools:
    def __init__(
        self,
        searches: dict[str, tuple[SearchMatch, ...]],
        files: dict[str, str],
    ) -> None:
        self.searches = searches
        self.files = files
        self.search_calls: list[str] = []
        self.read_calls: list[str] = []

    async def search_code(
        self,
        query: str,
        controls: object = None,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del controls
        self.search_calls.append(query)
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=self.searches.get(query, ()),
        )

    async def read_text(
        self,
        path: SourcePath,
        controls: object = None,
    ) -> OperationResult[TextSnapshot]:
        del controls
        self.read_calls.append(path.value)
        content = self.files[path.value]
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.partial((ResourceRef.from_source_path(path),)),
            value=TextSnapshot(path, content, digest),
        )


def _engine(fake: FakeDiscoveryTools) -> DiscoveryEngine:
    return DiscoveryEngine(
        cast(OneCTools, fake),
        source_revision="0123456789abcdef",
        source_origin="fixture-repository",
    )


@pytest.mark.asyncio
async def test_direct_source_and_term_dedupe() -> None:
    module = SourcePath("CommonModules/М/Ext/Module.bsl")
    fake = FakeDiscoveryTools(
        {"М": (SearchMatch(module, "Функция ЗначениеФикстуры()", 1),)},
        {module.value: "Функция ЗначениеФикстуры() Экспорт\nВозврат \"baseline\";\n"},
    )

    bundle = await _engine(fake).discover(
        DiscoveryRequest("Find fixture value behavior", ("М", "м", " М "))
    )

    assert bundle.search_terms == ("М",)
    assert fake.search_calls == ["М"]
    assert len(bundle.candidates) == 1
    candidate = bundle.candidates[0]
    assert candidate.target is not None
    assert candidate.target.reference == "CommonModule.М.Module"
    assert bundle.snippets[0].provenance.path == module.value
    assert bundle.snippets[0].provenance.sha256 is not None


@pytest.mark.asyncio
async def test_direct_common_module_dependency_has_reason() -> None:
    document = SourcePath("Documents/Sale/Ext/ObjectModule.bsl")
    metadata = SourcePath("CommonModules/SharedChecks.xml")
    dependency = SourcePath("CommonModules/SharedChecks/Ext/Module.bsl")
    fake = FakeDiscoveryTools(
        {
            "sale validation": (SearchMatch(document, "SharedChecks.Validate();", 2),),
            "SharedChecks": (SearchMatch(metadata, "SharedChecks", 1),),
        },
        {
            document.value: "Процедура Проверить()\nSharedChecks.Validate();\nКонецПроцедуры\n",
            dependency.value: "Процедура Validate() Экспорт\nКонецПроцедуры\n",
        },
    )

    bundle = await _engine(fake).discover(
        DiscoveryRequest("Trace sale validation", ("sale validation",))
    )

    paths = {item.source_path.value: item for item in bundle.candidates}
    assert dependency.value in paths
    assert f"direct-reference:{document.value}" in paths[dependency.value].reasons
    assert dependency.value in fake.read_calls


def test_resource_resolution_for_forms_and_extensions() -> None:
    layer, form = resolve_source_resource(
        SourcePath("Documents/Заказ/Forms/ФормаДокумента/Ext/Form/Module.bsl")
    )
    assert layer == "main"
    assert form is not None
    assert form.reference == "Document.Заказ.Form.ФормаДокумента.Module"

    layer, extension = resolve_source_resource(
        SourcePath("Extensions/Vendor/Catalogs/Items/Ext/ObjectModule.bsl")
    )
    assert layer == "extension:Vendor"
    assert extension is not None
    assert extension.reference == "Catalog.Items.ObjectModule"
