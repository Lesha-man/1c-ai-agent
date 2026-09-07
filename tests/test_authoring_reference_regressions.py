from __future__ import annotations

import hashlib
import json
from typing import cast

import pytest

from agent.authoring import InitialAuthoringDecision, InitialEditAuthor
from agent.authoring_references import (
    AuthoringReference,
    AuthoringReferenceBundle,
    AuthoringReferenceCategory,
    AuthoringReferenceStage,
    AuthoringReferenceTarget,
    bound_reference_bundle,
)
from integrations.llm.scripted import ScriptedModel, ScriptedStep
from integrations.runtime_authoring_references import RuntimeAuthoringReferences
from integrations.runtime_model_references import ReferenceAwareModelGateway
from tests.executor_test_support import ORIGINAL, OTHER, PATH, FakeWorkspace, _state_and_plan
from tools.model import ModelFinishReason, RawModelResponse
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
from tools.workspace import Workspace, WorkspacePath

_SOURCE_SHA = hashlib.sha256(b"whole project-local source revision").hexdigest()


def _reference(
    reference_id: str,
    *,
    path: str,
    line_start: int,
    line_end: int,
    content: str,
    source_sha: str = _SOURCE_SHA,
) -> AuthoringReference:
    return AuthoringReference(
        reference_id,
        AuthoringReferenceCategory.PROJECT_USAGE,
        SourcePath(path),
        "base",
        "fixture",
        "revision",
        source_sha,
        line_start,
        line_end,
        content,
        "project-local regression reference",
    )


def test_reference_budget_deduplicates_overlapping_windows_before_budget() -> None:
    first = _reference(
        "style-ref:first",
        path="CommonModules/Helper/Ext/Module.bsl",
        line_start=10,
        line_end=30,
        content="A" * 100,
    )
    overlapping = _reference(
        "style-ref:second",
        path="commonmodules/helper/ext/module.bsl",
        line_start=20,
        line_end=40,
        content="B" * 100,
    )
    separate = _reference(
        "style-ref:third",
        path="CommonModules/Helper/Ext/Module.bsl",
        line_start=50,
        line_end=60,
        content="C" * 100,
    )

    bounded = bound_reference_bundle(
        AuthoringReferenceBundle((first, overlapping, separate)),
        max_chars=250,
    )

    assert bounded.references == (first, separate)
    assert bounded.context_chars == 200
    assert bounded.truncated is False


def test_reference_metadata_is_bounded_before_context_rendering() -> None:
    with pytest.raises(ValueError, match="reason exceeds"):
        _reference(
            "style-ref:bounded",
            path="CommonModules/Helper/Ext/Module.bsl",
            line_start=1,
            line_end=1,
            content="Возврат;",
        ).__class__(
            "style-ref:bounded",
            AuthoringReferenceCategory.PROJECT_USAGE,
            SourcePath("CommonModules/Helper/Ext/Module.bsl"),
            "base",
            "fixture",
            "revision",
            _SOURCE_SHA,
            1,
            1,
            "Возврат;",
            "x" * 1_025,
        )


class _ReferenceProvider:
    def __init__(self, content: str, *, path: str = OTHER.value) -> None:
        self.content = content
        self.path = path

    async def collect(
        self,
        *,
        stage: AuthoringReferenceStage,
        goal: str,
        targets: tuple[AuthoringReferenceTarget, ...],
        search_texts: tuple[str, ...] = (),
        max_chars: int = 12_000,
    ) -> AuthoringReferenceBundle:
        del goal, targets, search_texts, max_chars
        assert stage is AuthoringReferenceStage.INITIAL
        return AuthoringReferenceBundle(
            (
                _reference(
                    "style-ref:helper",
                    path=self.path,
                    line_start=1,
                    line_end=max(1, self.content.count("\n")),
                    content=self.content,
                    source_sha=hashlib.sha256(self.content.encode()).hexdigest(),
                ),
            )
        )


def _patch_response(
    *,
    path: str,
    expected_sha256: str,
    operations: list[dict[str, str]],
) -> RawModelResponse:
    return RawModelResponse(
        ModelFinishReason.STOP,
        structured_output_json=json.dumps(
            {
                "patches": [
                    {
                        "path": path,
                        "expected_sha256": expected_sha256,
                        "operations": operations,
                    }
                ]
            },
            ensure_ascii=False,
        ),
    )


@pytest.mark.asyncio
async def test_reference_only_path_cannot_become_initial_authoring_write_target() -> None:
    state, plan = _state_and_plan()
    response = _patch_response(
        path=OTHER.value,
        expected_sha256=hashlib.sha256(ORIGINAL).hexdigest(),
        operations=[
            {
                "old_fragment": "Procedure Calculation()",
                "replacement": "Процедура НезаконнаяПравка()",
            }
        ],
    )
    inner = ScriptedModel((ScriptedStep(response=response),))
    provider = _ReferenceProvider("Процедура Помощник() Экспорт\nКонецПроцедуры\n")
    model = ReferenceAwareModelGateway(inner, provider)

    result = await InitialEditAuthor(model, cast(Workspace, FakeWorkspace())).author(state, plan)

    assert result.decision is InitialAuthoringDecision.BLOCKED
    assert "outside plan-authorized" in result.reason
    request = inner.received_requests[0]
    style = next(
        item for item in request.segments if item.segment_id == "initial-edit-style-references"
    )
    assert OTHER.value in style.content


class _MutableReferenceTools:
    def __init__(
        self,
        snapshots: dict[str, TextSnapshot],
        matches: tuple[SearchMatch, ...],
        *,
        origin: str = "customer-base",
        revision: str = "captured-base-revision",
    ) -> None:
        self.snapshots = snapshots
        self.matches = matches
        self.origin = origin
        self.revision = revision
        self.reads: list[str] = []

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
        del path
        return self.origin, self.revision


def _snapshot(path: SourcePath, content: str) -> TextSnapshot:
    return TextSnapshot(path, content, hashlib.sha256(content.encode()).hexdigest())


@pytest.mark.asyncio
async def test_empty_mutable_target_injects_logical_base_before_first_model_turn() -> None:
    state, plan = _state_and_plan()
    workspace = FakeWorkspace()
    workspace.write_bytes(WorkspacePath(PATH.value), b"")
    base_content = ORIGINAL.decode()
    tools = _MutableReferenceTools(
        {PATH.value: _snapshot(PATH, base_content)},
        (),
    )
    provider = RuntimeAuthoringReferences(
        tools,
        controls=OperationControls(timeout_seconds=30),
    )
    candidate = "Procedure Calculation()\n    Result = 2;\nEndProcedure\n"
    response = _patch_response(
        path=PATH.value,
        expected_sha256=hashlib.sha256(b"").hexdigest(),
        operations=[{"old_fragment": "", "replacement": candidate}],
    )
    inner = ScriptedModel((ScriptedStep(response=response),))
    model = ReferenceAwareModelGateway(inner, provider)

    result = await InitialEditAuthor(model, cast(Workspace, workspace)).author(state, plan)

    assert result.decision is InitialAuthoringDecision.SUCCEEDED
    request = inner.received_requests[0]
    style = next(
        item for item in request.segments if item.segment_id == "initial-edit-style-references"
    )
    payload = json.loads(style.content)
    assert payload["references"][0]["category"] == "logical-base"
    assert payload["references"][0]["content"] == base_content
    assert result.edits[0].expected_sha256 == hashlib.sha256(b"").hexdigest()
    assert result.edits[0].content == candidate


@pytest.mark.asyncio
async def test_named_extension_reference_keeps_distinct_layer_and_provenance() -> None:
    target = SourcePath("CommonModules/Target/Ext/Module.bsl")
    helper = SourcePath("Extensions/CustomerExt/CommonModules/Helper/Ext/Module.bsl")
    target_content = "Процедура Цель()\nКонецПроцедуры\n"
    helper_content = "Процедура ПроверитьЗаказ() Экспорт\nКонецПроцедуры\n"
    tools = _MutableReferenceTools(
        {
            target.value: _snapshot(target, target_content),
            helper.value: _snapshot(helper, helper_content),
        },
        (SearchMatch(helper, "ПроверитьЗаказ", 1),),
        origin="customer-extension",
        revision="captured-ext-revision",
    )
    provider = RuntimeAuthoringReferences(
        tools,
        controls=OperationControls(timeout_seconds=30),
    )

    bundle = await provider.collect(
        stage=AuthoringReferenceStage.INITIAL,
        goal="Использовать ПроверитьЗаказ",
        targets=(
            AuthoringReferenceTarget(
                target,
                hashlib.sha256(target_content.encode()).hexdigest(),
            ),
        ),
    )

    reference = next(item for item in bundle.references if item.path == helper)
    assert reference.source_layer == "extension:CustomerExt"
    assert reference.source_origin == "customer-extension"
    assert reference.source_revision == "captured-ext-revision"


@pytest.mark.asyncio
async def test_reference_provider_resolves_current_tools_again_for_repair() -> None:
    target = SourcePath("CommonModules/Target/Ext/Module.bsl")
    helper = SourcePath("CommonModules/Helper/Ext/Module.bsl")
    target_content = "Процедура Цель()\nКонецПроцедуры\n"
    first_content = "Процедура ПроверитьЗаказ() Экспорт\n    Возврат 1;\nКонецПроцедуры\n"
    second_content = "Процедура ПроверитьЗаказ() Экспорт\n    Возврат 2;\nКонецПроцедуры\n"
    first_tools = _MutableReferenceTools(
        {
            target.value: _snapshot(target, target_content),
            helper.value: _snapshot(helper, first_content),
        },
        (SearchMatch(helper, "ПроверитьЗаказ", 1),),
        revision="before-recovery",
    )
    second_tools = _MutableReferenceTools(
        {
            target.value: _snapshot(target, target_content),
            helper.value: _snapshot(helper, second_content),
        },
        (SearchMatch(helper, "ПроверитьЗаказ", 1),),
        revision="after-recovery",
    )
    current = [first_tools]
    provider = RuntimeAuthoringReferences(
        first_tools,
        controls=OperationControls(timeout_seconds=30),
        tools_getter=lambda: current[0],
    )
    target_ref = AuthoringReferenceTarget(
        target,
        hashlib.sha256(target_content.encode()).hexdigest(),
    )

    first = await provider.collect(
        stage=AuthoringReferenceStage.INITIAL,
        goal="Использовать ПроверитьЗаказ",
        targets=(target_ref,),
    )
    current[0] = second_tools
    second = await provider.collect(
        stage=AuthoringReferenceStage.REPAIR,
        goal="Исправить ПроверитьЗаказ",
        targets=(target_ref,),
    )

    first_helper = next(item for item in first.references if item.path == helper)
    second_helper = next(item for item in second.references if item.path == helper)
    assert first_helper.content != second_helper.content
    assert first_helper.source_revision == "before-recovery"
    assert second_helper.source_revision == "after-recovery"
    assert second_content in second_helper.content
    assert helper.value in second_tools.reads


def _style_operations(expected_pattern: str) -> list[dict[str, str]]:
    if expected_pattern == "#Область Проверки":
        return [
            {
                "old_fragment": "Procedure Calculation()\n",
                "replacement": "#Область Проверки\nProcedure Calculation()\n",
            },
            {
                "old_fragment": "    Result = 1;\n",
                "replacement": "",
            },
            {
                "old_fragment": "EndProcedure\n",
                "replacement": "EndProcedure\n#КонецОбласти\n",
            },
        ]
    return [
        {
            "old_fragment": "    Result = 1;",
            "replacement": f"    {expected_pattern}",
        }
    ]


@pytest.mark.parametrize(
    ("reference_content", "expected_pattern", "candidate_content"),
    (
        (
            "Процедура Проверить() Экспорт\n    ПроверкиСервер.Проверить();\nКонецПроцедуры\n",
            "ПроверкиСервер.Проверить();",
            "Procedure Calculation()\n    ПроверкиСервер.Проверить();\nEndProcedure\n",
        ),
        (
            "#Область Проверки\nПроцедура Проверить()\nКонецПроцедуры\n#КонецОбласти\n",
            "#Область Проверки",
            "#Область Проверки\nProcedure Calculation()\nEndProcedure\n#КонецОбласти\n",
        ),
        (
            "Функция Значение()\n    Если Не Готово Тогда\n        Возврат Неопределено;\n    КонецЕсли;\nКонецФункции\n",
            "Возврат Неопределено;",
            "Procedure Calculation()\n    Возврат Неопределено;\nEndProcedure\n",
        ),
    ),
)
@pytest.mark.asyncio
async def test_style_reference_corpus_keeps_established_pattern_in_authorized_edit(
    reference_content: str,
    expected_pattern: str,
    candidate_content: str,
) -> None:
    state, plan = _state_and_plan()
    response = _patch_response(
        path=PATH.value,
        expected_sha256=hashlib.sha256(ORIGINAL).hexdigest(),
        operations=_style_operations(expected_pattern),
    )
    inner = ScriptedModel((ScriptedStep(response=response),))
    model = ReferenceAwareModelGateway(inner, _ReferenceProvider(reference_content))

    result = await InitialEditAuthor(model, cast(Workspace, FakeWorkspace())).author(state, plan)

    assert result.decision is InitialAuthoringDecision.SUCCEEDED
    assert result.edits[0].content == candidate_content
    assert expected_pattern in result.edits[0].content
    request = inner.received_requests[0]
    style = next(
        item for item in request.segments if item.segment_id == "initial-edit-style-references"
    )
    assert expected_pattern in style.content
    assert "НезаконнаяПравка" not in result.edits[0].content
