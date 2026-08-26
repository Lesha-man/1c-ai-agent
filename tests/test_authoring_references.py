from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from agent.authoring_references import (
    MAX_AUTHORING_REFERENCE_CHARS,
    AuthoringReference,
    AuthoringReferenceBundle,
    AuthoringReferenceCategory,
    AuthoringReferenceStage,
    AuthoringReferenceTarget,
    reference_context_segment,
)
from integrations.runtime_authoring_references import (
    RuntimeAuthoringReferences,
    authoring_reference_report_payload,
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


class _FakeReferenceTools:
    def __init__(
        self,
        snapshots: dict[str, TextSnapshot],
        matches: tuple[SearchMatch, ...],
    ) -> None:
        self.snapshots = snapshots
        self.matches = matches
        self.searches: list[str] = []
        self.reads: list[str] = []

    async def search_code(
        self,
        query: str,
        controls: OperationControls,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del controls
        self.searches.append(query)
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=self.matches,
        )

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls,
    ) -> OperationResult[TextSnapshot]:
        del controls
        self.reads.append(path.value)
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=self.snapshots[path.value],
        )

    def source_provenance(self, path: SourcePath) -> tuple[str, str]:
        if path.value.startswith("Extensions/"):
            return "customer-extension", "captured-ext-sha"
        return "customer-base", "base-revision"


def _snapshot(path: str, content: str) -> TextSnapshot:
    return TextSnapshot(
        SourcePath(path),
        content,
        hashlib.sha256(content.encode()).hexdigest(),
    )


@pytest.mark.asyncio
async def test_runtime_authoring_references_prioritize_logical_base_and_same_module_class(
    tmp_path: Path,
) -> None:
    target_path = SourcePath("Catalogs/Order/Ext/ObjectModule.bsl")
    target_content = '&Перед("ПередЗаписью")\nПроцедура Изменение(Отказ)\nКонецПроцедуры\n'
    base_content = (
        "#Область Проверки\n"
        "Процедура ПередЗаписью(Отказ)\n"
        "    ПроверкиСервер.ПроверитьЗаказ(ЭтотОбъект, Отказ);\n"
        "КонецПроцедуры\n"
        "#КонецОбласти\n"
    )
    analogous = (
        "Процедура ПередЗаписью(Отказ)\n"
        "    ПроверкиСервер.ПроверитьСчет(ЭтотОбъект, Отказ);\n"
        "КонецПроцедуры\n"
    )
    helper = (
        "Процедура ПроверитьЗаказ(Объект, Отказ) Экспорт\n    // project helper\nКонецПроцедуры\n"
    )
    snapshots = {
        target_path.value: _snapshot(target_path.value, base_content),
        "CommonModules/ПроверкиСервер/Ext/Module.bsl": _snapshot(
            "CommonModules/ПроверкиСервер/Ext/Module.bsl",
            helper,
        ),
        "Catalogs/Invoice/Ext/ObjectModule.bsl": _snapshot(
            "Catalogs/Invoice/Ext/ObjectModule.bsl",
            analogous,
        ),
    }
    matches = (
        SearchMatch(SourcePath("CommonModules/ПроверкиСервер/Ext/Module.bsl"), "Проверить", 1),
        SearchMatch(SourcePath("Catalogs/Invoice/Ext/ObjectModule.bsl"), "ПередЗаписью", 1),
    )
    tools = _FakeReferenceTools(snapshots, matches)
    provider = RuntimeAuthoringReferences(
        tools,
        controls=OperationControls(timeout_seconds=30),
        evidence_root=tmp_path,
    )

    bundle = await provider.collect(
        stage=AuthoringReferenceStage.INITIAL,
        goal="Добавить проверку заказа перед записью через ПроверкиСервер",
        search_texts=("Использовать существующую проверку перед записью",),
        targets=(
            AuthoringReferenceTarget(
                target_path,
                hashlib.sha256(target_content.encode()).hexdigest(),
            ),
        ),
    )

    assert bundle.references[0].category is AuthoringReferenceCategory.LOGICAL_BASE
    assert bundle.references[0].content == base_content
    assert bundle.references[0].source_layer == "base"
    analogous_index = next(
        index
        for index, item in enumerate(bundle.references)
        if item.path.value == "Catalogs/Invoice/Ext/ObjectModule.bsl"
    )
    helper_index = next(
        index
        for index, item in enumerate(bundle.references)
        if item.path.value == "CommonModules/ПроверкиСервер/Ext/Module.bsl"
    )
    assert analogous_index < helper_index
    assert (
        bundle.references[analogous_index].category is AuthoringReferenceCategory.ANALOGOUS_MODULE
    )
    assert bundle.references[helper_index].category is AuthoringReferenceCategory.PROJECT_USAGE
    assert len({item.reference_id for item in bundle.references}) == len(bundle.references)
    assert bundle.context_chars <= MAX_AUTHORING_REFERENCE_CHARS

    report = authoring_reference_report_payload(tmp_path)
    assert report is not None
    runs = report["runs"]
    assert isinstance(runs, list)
    assert runs[-1]["stage"] == AuthoringReferenceStage.INITIAL.value
    assert runs[-1]["base_counterpart_included"] is True
    assert runs[-1]["reference_count"] == len(bundle.references)
    references = runs[-1]["references"]
    assert isinstance(references, list)
    reported = references[0]
    assert reported["reference_id"] == bundle.references[0].reference_id
    assert reported["path"] == target_path.value
    assert reported["source_layer"] == "base"
    assert reported["source_origin"] == "customer-base"
    assert reported["source_revision"] == "base-revision"
    assert reported["sha256"] == bundle.references[0].sha256
    assert reported["line_start"] == bundle.references[0].line_start
    assert reported["line_end"] == bundle.references[0].line_end
    assert "content" not in reported
    assert base_content not in json.dumps(report, ensure_ascii=False)


@pytest.mark.asyncio
async def test_runtime_authoring_references_deduplicate_overlapping_search_matches() -> None:
    target = SourcePath("CommonModules/Target/Ext/Module.bsl")
    reference = SourcePath("CommonModules/Helper/Ext/Module.bsl")
    content = "Процедура ПроверитьДанные() Экспорт\n    Возврат;\nКонецПроцедуры\n"
    snapshots = {
        target.value: _snapshot(target.value, "target base"),
        reference.value: _snapshot(reference.value, content),
    }
    tools = _FakeReferenceTools(
        snapshots,
        (
            SearchMatch(reference, "ПроверитьДанные", 1),
            SearchMatch(reference, "ПроверитьДанные", 1),
        ),
    )
    provider = RuntimeAuthoringReferences(
        tools,
        controls=OperationControls(timeout_seconds=30),
    )

    bundle = await provider.collect(
        stage=AuthoringReferenceStage.INITIAL,
        goal="Проверить данные",
        targets=(
            AuthoringReferenceTarget(
                target,
                hashlib.sha256(b"mutable target").hexdigest(),
            ),
        ),
    )

    windows = [(item.path.value, item.line_start, item.line_end) for item in bundle.references]
    assert len(windows) == len(set(windows))


@pytest.mark.asyncio
async def test_repair_reference_budget_is_applied_before_telemetry(tmp_path: Path) -> None:
    target = SourcePath("CommonModules/Target/Ext/Module.bsl")
    reference = SourcePath("CommonModules/Large/Ext/Module.bsl")
    large = "Процедура ОченьДлинная()\n" + ('    Сообщить("пример");\n' * 500) + "КонецПроцедуры\n"
    snapshots = {
        target.value: _snapshot(target.value, "same target"),
        reference.value: _snapshot(reference.value, large),
    }
    tools = _FakeReferenceTools(
        snapshots,
        (SearchMatch(reference, "ОченьДлинная", 1),),
    )
    provider = RuntimeAuthoringReferences(
        tools,
        controls=OperationControls(timeout_seconds=30),
        evidence_root=tmp_path,
    )
    target_sha = snapshots[target.value].sha256
    assert target_sha is not None

    first = await provider.collect(
        stage=AuthoringReferenceStage.REPAIR,
        goal="Изменить ОченьДлинная",
        targets=(AuthoringReferenceTarget(target, target_sha),),
        max_chars=300,
    )
    second = await provider.collect(
        stage=AuthoringReferenceStage.REPAIR,
        goal="Изменить ОченьДлинная",
        targets=(AuthoringReferenceTarget(target, target_sha),),
        max_chars=300,
    )

    assert first == second
    assert first.context_chars <= 300
    assert first.truncated is True
    report = authoring_reference_report_payload(tmp_path)
    assert report is not None
    runs = report["runs"]
    assert isinstance(runs, list)
    assert runs[-1]["stage"] == AuthoringReferenceStage.REPAIR.value
    assert runs[-1]["context_chars"] == first.context_chars


def test_reference_context_segment_is_separate_read_only_tool_evidence() -> None:
    path = SourcePath("CommonModules/Helper/Ext/Module.bsl")
    content = "Процедура Помощник() Экспорт\nКонецПроцедуры\n"
    digest = hashlib.sha256(content.encode()).hexdigest()
    bundle = AuthoringReferenceBundle(
        (
            AuthoringReference(
                "style-ref:123",
                AuthoringReferenceCategory.PROJECT_USAGE,
                path,
                "base",
                "fixture",
                "revision",
                digest,
                1,
                2,
                content,
                "project helper",
            ),
        )
    )

    segment = reference_context_segment(bundle, segment_id="initial-edit-style-references")

    assert segment is not None
    assert segment.kind.value == "tool-evidence"
    payload = json.loads(segment.content)
    assert payload["references"][0]["path"] == path.value
    assert payload["references"][0]["content"] == content
    assert "never mutation authorization" in (segment.provenance or "")
