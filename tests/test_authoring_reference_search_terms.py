from __future__ import annotations

import hashlib

import pytest

from agent.authoring_references import (
    AuthoringReference,
    AuthoringReferenceBundle,
    AuthoringReferenceCategory,
    AuthoringReferenceStage,
    AuthoringReferenceTarget,
    bound_reference_bundle,
)
from integrations.runtime_authoring_references import (
    RuntimeAuthoringReferences,
    _module_class,
    _search_terms,
    _window,
)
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
    plan_text = (
        "Использовать существующую проверку перед записью через "
        "ПроверкиСервер.ПроверитьЗаказ(ЭтотОбъект)"
    )
    terms = _search_terms(
        "Добавить проверку заказа",
        (plan_text,),
    )

    assert terms[:2] == ("ПроверитьЗаказ", "ПроверкиСервер")


def test_search_terms_keep_stable_prose_fallback_without_code_signals() -> None:
    terms = _search_terms(
        "",
        ("использовать существующую проверку перед записью",),
    )

    assert terms == ("использовать", "существующую", "проверку", "перед")


def test_module_class_normalizes_named_extension_prefix() -> None:
    base = SourcePath("CommonModules/Checks/Ext/Module.bsl")
    extension = SourcePath("Extensions/CustomerExt/CommonModules/Checks/Ext/Module.bsl")

    assert _module_class(base) == "common-module"
    assert _module_class(extension) == "common-module"


def test_bound_reference_clip_keeps_exact_line_end_on_newline_boundary() -> None:
    content = "one\ntwo\n"
    path = SourcePath("CommonModules/Checks/Ext/Module.bsl")
    digest = hashlib.sha256(content.encode()).hexdigest()
    reference = AuthoringReference(
        "style-ref:newline-boundary",
        AuthoringReferenceCategory.PROJECT_USAGE,
        path,
        "base",
        "fixture",
        "revision",
        digest,
        10,
        11,
        content,
        "newline-boundary regression",
    )

    bounded = bound_reference_bundle(AuthoringReferenceBundle((reference,)), max_chars=4)

    assert bounded.references[0].content == "one\n"
    assert bounded.references[0].line_start == 10
    assert bounded.references[0].line_end == 10


def test_runtime_window_clip_keeps_exact_line_end_on_newline_boundary() -> None:
    first_line = "A" * 3_499 + "\n"
    content = first_line + "second\n"

    start, end, bounded, clipped = _window(content, 1, "A")

    assert clipped is True
    assert bounded == first_line
    assert start == 1
    assert end == 1


@pytest.mark.asyncio
async def test_runtime_reference_lookup_reaches_helper_named_late_in_plan_text() -> None:
    tools = _CodeAwareSearchTools()
    provider = RuntimeAuthoringReferences(
        tools,
        controls=OperationControls(timeout_seconds=30),
    )
    target_sha = tools.snapshots[tools.target.value].sha256
    assert target_sha is not None
    plan_text = (
        "Использовать существующую проверку перед записью через "
        "ПроверкиСервер.ПроверитьЗаказ(ЭтотОбъект)"
    )

    bundle = await provider.collect(
        stage=AuthoringReferenceStage.INITIAL,
        goal="Добавить проверку заказа",
        search_texts=(plan_text,),
        targets=(AuthoringReferenceTarget(tools.target, target_sha),),
    )

    assert tools.searches[:2] == ["ПроверитьЗаказ", "ПроверкиСервер"]
    assert any(item.path == tools.helper for item in bundle.references)
