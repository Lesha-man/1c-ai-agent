from __future__ import annotations

import hashlib

import pytest

from agent.authoring_references import AuthoringReferenceStage, AuthoringReferenceTarget
from integrations.runtime_authoring_references import RuntimeAuthoringReferences, _search_terms
from tools.onec import (
    CapabilityName,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    SearchMatch,
    SourcePath,
    TextSnapshot,
)


def _snapshot(path: SourcePath, content: str) -> TextSnapshot:
    return TextSnapshot(path, content, hashlib.sha256(content.encode()).hexdigest())


class _CodeAwareSearchTools:
    def __init__(self) -> None:
        self.target = SourcePath("Catalogs/Order/Ext/ObjectModule.bsl")
        self.helper = SourcePath("CommonModules/ПроверкиСервер/Ext/Module.bsl")
        self.target_content = "Процедура ПередЗаписью(Отказ)\nКонецПроцедуры\n"
        self.helper_content = (
            "Процедура ПроверитьЗаказ(Объект, Отказ) Экспорт\n"
            "    // project-local helper\n"
            "КонецПроцедуры\n"
        )
        self.snapshots = {
            self.target.value: _snapshot(self.target, self.target_content),
            self.helper.value: _snapshot(self.helper, self.helper_content),
        }
        self.searches: list[str] = []

    async def search_code(
        self,
        query: str,
        controls: OperationControls,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del controls
        self.searches.append(query)
        matches = (
            (SearchMatch(self.helper, "ПроверитьЗаказ", 1),)
            if query in {"ПроверкиСервер", "ПроверитьЗаказ"}
            else ()
        )
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=matches,
        )

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls,
    ) -> OperationResult[TextSnapshot]:
        del controls
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=self.snapshots[path.value],
        )

    def source_provenance(self, path: SourcePath) -> tuple[str, str]:
        del path
        return "customer-base", "base-revision"


def test_search_terms_prioritize_code_identifiers_over_leading_prose() -> None:
    terms = _search_terms(
        "Добавить проверку заказа",
        (
            "Использовать существующую проверку перед записью через "
            "ПроверкиСервер.ПроверитьЗаказ(ЭтотОбъект)",
        ),
    )

    assert terms[:2] == ("ПроверитьЗаказ", "ПроверкиСервер")


def test_search_terms_keep_stable_prose_fallback_without_code_signals() -> None:
    terms = _search_terms(
        "",
        ("использовать существующую проверку перед записью",),
    )

    assert terms == ("использовать", "существующую", "проверку", "перед")


@pytest.mark.asyncio
async def test_runtime_reference_lookup_reaches_helper_named_late_in_plan_text() -> None:
    tools = _CodeAwareSearchTools()
    provider = RuntimeAuthoringReferences(
        tools,
        controls=OperationControls(timeout_seconds=30),
    )
    target_sha = tools.snapshots[tools.target.value].sha256
    assert target_sha is not None

    bundle = await provider.collect(
        stage=AuthoringReferenceStage.INITIAL,
        goal="Добавить проверку заказа",
        search_texts=(
            "Использовать существующую проверку перед записью через "
            "ПроверкиСервер.ПроверитьЗаказ(ЭтотОбъект)",
        ),
        targets=(AuthoringReferenceTarget(tools.target, target_sha),),
    )

    assert tools.searches[:2] == ["ПроверитьЗаказ", "ПроверкиСервер"]
    assert any(item.path == tools.helper for item in bundle.references)
