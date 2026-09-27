from __future__ import annotations

import hashlib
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


class _ExactAnchorTools:
    def __init__(
        self,
        files: dict[str, str],
        searches: dict[str, tuple[SearchMatch, ...]] | None = None,
    ) -> None:
        self.files = files
        self.searches = searches or {}
        self.search_calls: list[str] = []
        self.read_calls: list[str] = []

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
            value=self.searches.get(query, ()),
        )

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls,
    ) -> OperationResult[TextSnapshot]:
        del controls
        self.read_calls.append(path.value)
        content = self.files.get(path.value)
        scope = OperationScope.partial((ResourceRef.from_source_path(path),))
        if content is None:
            return OperationResult(
                CapabilityName.READ_TEXT,
                OperationStatus.FAILED,
                0.0,
                scope,
                failure=OperationFailure(
                    FailureKind.SOURCE_VALIDATION,
                    "source path is absent",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            scope,
            value=TextSnapshot(path, content, digest),
        )


def _engine(tools: _ExactAnchorTools) -> DiscoveryEngine:
    return DiscoveryEngine(
        cast(OneCTools, tools),
        source_revision="a" * 64,
        source_origin="fixture",
    )


@pytest.mark.asyncio
async def test_quoted_exact_metadata_root_anchors_supported_attribute_change() -> None:
    tools = _ExactAnchorTools({"Catalogs/Orders.xml": "<Catalog><Name>Orders</Name></Catalog>"})

    bundle = await _engine(tools).discover(
        DiscoveryRequest(
            "В справочник `Orders` добавьте реквизит `NewAttribute` типа Строка(20).",
            ("Orders", "NewAttribute"),
        )
    )

    assert tools.search_calls == []
    assert len(bundle.candidates) == 1
    candidate = bundle.candidates[0]
    assert candidate.target is not None
    assert candidate.target.reference == "Catalog.Orders"
    assert "exact-metadata-root:Orders" in candidate.reasons


@pytest.mark.asyncio
async def test_quoted_semantic_form_resource_anchors_exact_form_source() -> None:
    form_path = "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml"
    semantic_reference = (
        "Catalog.GoldenItem.Form.ItemForm.InputField.LunaCanaryField.Attribute.Description"
    )
    tools = _ExactAnchorTools({form_path: "<Form><Name>ItemForm</Name></Form>"})

    bundle = await _engine(tools).discover(
        DiscoveryRequest(
            (
                "В управляемой форме `ItemForm` объекта `Catalog.GoldenItem` отсутствует "
                "поле ввода `LunaCanaryField`, связанное с существующим реквизитом "
                "`Description`. Добавьте поле семантическим редактором формы. "
                f"Точный целевой ресурс: `{semantic_reference}`."
            ),
            (
                "управляемой",
                "форме",
                "ItemForm",
                "объекта",
                "Catalog.GoldenItem",
                "отсутствует",
                "поле",
                "ввода",
            ),
        )
    )

    assert tools.search_calls == []
    assert set(tools.read_calls) == {form_path}
    assert len(bundle.candidates) == 1
    candidate = bundle.candidates[0]
    assert candidate.target is not None
    assert candidate.target.reference == "Catalog.GoldenItem.Form.ItemForm"
    assert f"exact-form-root:{semantic_reference}" in candidate.reasons
    assert not any("multiple plausible resources" in item for item in bundle.unresolved_questions)


@pytest.mark.asyncio
async def test_quoted_group_semantic_form_resource_anchors_exact_form_source() -> None:
    form_path = "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml"
    semantic_reference = (
        "Catalog.GoldenItem.Form.ItemForm.Group.MainGroup."
        "InputField.GroupedField.Attribute.Description"
    )
    tools = _ExactAnchorTools({form_path: "<Form><Name>ItemForm</Name></Form>"})

    bundle = await _engine(tools).discover(
        DiscoveryRequest(
            (
                "Добавьте группу `MainGroup` с полем `GroupedField` в форму `ItemForm`. "
                f"Точный целевой ресурс: `{semantic_reference}`."
            ),
            ("MainGroup", "GroupedField", semantic_reference),
        )
    )

    assert tools.search_calls == []
    assert set(tools.read_calls) == {form_path}
    assert len(bundle.candidates) == 1
    candidate = bundle.candidates[0]
    assert candidate.target is not None
    assert candidate.target.reference == "Catalog.GoldenItem.Form.ItemForm"
    assert f"exact-form-root:{semantic_reference}" in candidate.reasons


@pytest.mark.asyncio
async def test_exact_metadata_anchor_preserves_catalog_document_ambiguity() -> None:
    tools = _ExactAnchorTools(
        {
            "Catalogs/Shared.xml": "<Catalog><Name>Shared</Name></Catalog>",
            "Documents/Shared.xml": "<Document><Name>Shared</Name></Document>",
        }
    )

    bundle = await _engine(tools).discover(
        DiscoveryRequest(
            "В объекте `Shared` добавьте реквизит `NewAttribute` типа String(20).",
            ("Shared", "NewAttribute"),
        )
    )

    assert tools.search_calls == []
    assert {item.target.reference for item in bundle.candidates if item.target is not None} == {
        "Catalog.Shared",
        "Document.Shared",
    }
    assert any("multiple plausible resources" in item for item in bundle.unresolved_questions)


@pytest.mark.asyncio
async def test_attribute_name_collision_falls_back_to_full_search() -> None:
    target = SourcePath("Catalogs/Orders.xml")
    colliding_attribute = SourcePath("Catalogs/Customers.xml")
    tools = _ExactAnchorTools(
        {
            target.value: "<Catalog><Name>Orders</Name></Catalog>",
            colliding_attribute.value: "<Catalog><Name>Customers</Name></Catalog>",
        },
        {
            "Orders": (SearchMatch(target, "Orders", 1),),
            "Customers": (SearchMatch(colliding_attribute, "Customers", 1),),
        },
    )

    bundle = await _engine(tools).discover(
        DiscoveryRequest(
            "В справочник `Orders` добавьте реквизит `Customers` типа Строка(20).",
            ("Orders", "Customers"),
        )
    )

    assert tools.search_calls == ["Orders", "Customers"]
    assert all(
        not any(reason.startswith("exact-metadata-root:") for reason in candidate.reasons)
        for candidate in bundle.candidates
    )


@pytest.mark.asyncio
async def test_non_metadata_code_task_with_object_name_keeps_full_text_search() -> None:
    module = SourcePath("Catalogs/Orders/Ext/ObjectModule.bsl")
    tools = _ExactAnchorTools(
        {
            "Catalogs/Orders.xml": "<Catalog><Name>Orders</Name></Catalog>",
            module.value: "Процедура Validate() Экспорт\nКонецПроцедуры\n",
        },
        {
            "Orders": (SearchMatch(module, "Процедура Validate() Экспорт", 1),),
            "Validate": (SearchMatch(module, "Процедура Validate() Экспорт", 1),),
        },
    )

    bundle = await _engine(tools).discover(
        DiscoveryRequest("В `Orders` исправьте `Validate`.", ("Orders", "Validate"))
    )

    assert tools.search_calls == ["Orders", "Validate"]
    assert "Catalogs/Orders.xml" not in tools.read_calls
    assert bundle.candidates[0].source_path == module


@pytest.mark.asyncio
async def test_missing_exact_metadata_root_keeps_full_text_fallback() -> None:
    module = SourcePath("CommonModules/Utility/Ext/Module.bsl")
    tools = _ExactAnchorTools(
        {module.value: "Процедура SharedSymbol() Экспорт\nКонецПроцедуры\n"},
        {"SharedSymbol": (SearchMatch(module, "Процедура SharedSymbol() Экспорт", 1),)},
    )

    bundle = await _engine(tools).discover(
        DiscoveryRequest("Исправьте `SharedSymbol`.", ("SharedSymbol",))
    )

    assert tools.search_calls == ["SharedSymbol"]
    assert bundle.candidates[0].source_path == module
