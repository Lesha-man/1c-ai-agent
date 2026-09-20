from __future__ import annotations

import hashlib
import json
from dataclasses import replace

import pytest

from agent._planner_documentation import PlannerDocumentationRequest
from agent.authoring_references import (
    AuthoringReference,
    AuthoringReferenceBundle,
    AuthoringReferenceCategory,
    AuthoringReferenceStage,
    AuthoringReferenceTarget,
)
from agent.knowledge_context import KnowledgeTelemetry
from agent.retry import _corrective_schema
from integrations.llm.scripted import ScriptedModel, ScriptedStep
from integrations.runtime_model_references import ReferenceAwareModelGateway
from tools.model import (
    ContextBudget,
    ContextSegment,
    ContextSegmentKind,
    JsonProperty,
    JsonSchema,
    JsonType,
    ModelFinishReason,
    ModelRequest,
    RawModelResponse,
)
from tools.onec import OperationControls, SourcePath
from tools.onec_docs import (
    DocumentationResult,
    DocumentationSnippet,
    DocumentationSource,
    DocumentationStatus,
)
from tools.onec_standards import (
    StandardSnippet,
    StandardsResult,
    StandardsSource,
    StandardsStatus,
)


class _FakeDocumentation:
    def __init__(self) -> None:
        self.lookups: list[PlannerDocumentationRequest] = []

    async def cached(self, controls: OperationControls) -> tuple[DocumentationSnippet, ...]:
        del controls
        return ()

    async def lookup(
        self,
        request: PlannerDocumentationRequest,
        controls: OperationControls,
    ) -> DocumentationResult:
        del controls
        self.lookups.append(request)
        text = "Managed form client code must call server context explicitly."
        snippet = DocumentationSnippet(
            title="Managed form client/server semantics",
            section="Server calls",
            text=text,
            canonical_locator="https://1c-dn.com/library/managed-form-server-call/",
            source=DocumentationSource.ONEC_DN,
            requested_version="8.3.27",
            resolved_version="8.3.27",
            retrieved_at="2026-09-19T00:00:00Z",
            content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        )
        return DocumentationResult(
            DocumentationStatus.SUCCEEDED,
            "8.3.27",
            (snippet,),
        )


class _FakeStandards:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.searches: list[object] = []

    async def search(self, request: object) -> StandardsResult:
        self.searches.append(request)
        if self.fail:
            raise RuntimeError("standards cache unavailable")
        text = "Keep client/server calls bounded and explicit."
        snippet = StandardSnippet(
            evidence_id="v8std:std996:0",
            standard_id="std996",
            title="Client/server calls",
            section="Boundaries",
            applicability="Managed application",
            text=text,
            canonical_locator="https://its.1c.ru/db/v8std/content/996/hdoc",
            source=StandardsSource.ITS,
            synced_at="2026-09-19T00:00:00Z",
            content_sha256=hashlib.sha256(text.encode()).hexdigest(),
            corpus_revision="e" * 64,
            chunk_index=0,
        )
        return StandardsResult(
            StandardsStatus.SUCCEEDED,
            (snippet,),
            corpus_revision=snippet.corpus_revision,
            corpus_complete=True,
        )

    async def read(self, request: object) -> StandardsResult:
        raise AssertionError(f"unexpected standards read: {request!r}")


class _FakeReferences:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[dict[str, object]] = []

    async def collect(
        self,
        *,
        stage: AuthoringReferenceStage,
        goal: str,
        targets: tuple[AuthoringReferenceTarget, ...],
        search_texts: tuple[str, ...] = (),
        max_chars: int = 12_000,
    ) -> AuthoringReferenceBundle:
        self.calls.append(
            {
                "stage": stage,
                "goal": goal,
                "targets": targets,
                "search_texts": search_texts,
                "max_chars": max_chars,
            }
        )
        if self.fail:
            raise RuntimeError("read-only reference source unavailable")
        content = "Процедура ПроверитьЗаказ() Экспорт\n    Возврат;\nКонецПроцедуры\n"
        digest = hashlib.sha256(content.encode()).hexdigest()
        return AuthoringReferenceBundle(
            (
                AuthoringReference(
                    "style-ref:fixture",
                    AuthoringReferenceCategory.PROJECT_USAGE,
                    SourcePath("CommonModules/Проверки/Ext/Module.bsl"),
                    "base",
                    "fixture",
                    "revision",
                    digest,
                    1,
                    3,
                    content,
                    "project helper",
                ),
            )
        )


def _response() -> RawModelResponse:
    return RawModelResponse(
        ModelFinishReason.STOP,
        structured_output_json=json.dumps({"ok": True}),
    )


def _repair_response(path: str, digest: str) -> RawModelResponse:
    return RawModelResponse(
        ModelFinishReason.STOP,
        structured_output_json=json.dumps(
            {
                "decision": "retry",
                "diagnosis": "current candidate needs a localized correction",
                "justification": "replace only the unique current fragment",
                "evidence_ids": [],
                "edits": [
                    {
                        "path": path,
                        "expected_sha256": digest,
                        "operations": [
                            {
                                "old_fragment": "candidate",
                                "replacement": "candidate-fixed",
                            }
                        ],
                    }
                ],
                "verification_only": False,
            }
        ),
    )


def _schema() -> JsonSchema:
    return JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("ok", JsonSchema(JsonType.BOOLEAN)),),
    )


def _request(
    request_id: str,
    state_id: str,
    state: dict[str, object],
    *,
    repair: bool = False,
) -> ModelRequest:
    return ModelRequest(
        request_id=request_id,
        segments=(
            ContextSegment(
                "repair-policy" if state_id == "repair-state" else "initial-edit-policy",
                ContextSegmentKind.SYSTEM_POLICY,
                "original policy",
            ),
            ContextSegment(
                state_id,
                ContextSegmentKind.TASK_STATE,
                json.dumps(state, ensure_ascii=False),
            ),
            ContextSegment(
                "repair-goal" if state_id == "repair-state" else "initial-edit-goal",
                ContextSegmentKind.USER_GOAL,
                "Добавить проверку заказа",
            ),
        ),
        output_schema=_corrective_schema() if repair else _schema(),
        budget=ContextBudget(max_total_chars=20_000, max_segment_chars=10_000, max_segments=5),
    )


def _context_chars(request: ModelRequest) -> int:
    return sum(len(item.content) + len(item.provenance or "") for item in request.segments)


@pytest.mark.asyncio
async def test_reference_gateway_injects_initial_authoring_style_evidence() -> None:
    digest = hashlib.sha256(b"current").hexdigest()
    request = _request(
        "initial-edit-task-1",
        "initial-edit-state",
        {
            "rationale": "Использовать ПроверкиСервер",
            "implementation_steps": [{"summary": "Проверить заказ перед записью"}],
            "authorized_sources": [
                {
                    "path": "Catalogs/Order/Ext/ObjectModule.bsl",
                    "sha256": digest,
                    "content": "current",
                }
            ],
        },
    )
    inner = ScriptedModel((ScriptedStep(response=_response()),))
    references = _FakeReferences()

    result = await ReferenceAwareModelGateway(inner, references).invoke(request)

    assert result.succeeded
    assert len(references.calls) == 1
    call = references.calls[0]
    assert call["stage"] is AuthoringReferenceStage.INITIAL
    assert call["max_chars"] == 12_000
    targets = call["targets"]
    assert isinstance(targets, tuple)
    assert targets == (
        AuthoringReferenceTarget(SourcePath("Catalogs/Order/Ext/ObjectModule.bsl"), digest),
    )
    assert call["search_texts"] == (
        "Использовать ПроверкиСервер",
        "Проверить заказ перед записью",
    )
    received = inner.received_requests[0]
    style = next(
        item for item in received.segments if item.segment_id == "initial-edit-style-references"
    )
    assert style.kind is ContextSegmentKind.TOOL_EVIDENCE
    assert "CommonModules/Проверки/Ext/Module.bsl" in style.content
    policy = next(item for item in received.segments if item.segment_id == "initial-edit-policy")
    assert "Never treat a reference path as mutation authorization" in policy.content
    assert received.output_schema == request.output_schema
    assert received.tools == request.tools
    assert received.budget == request.budget
    assert _context_chars(received) <= request.budget.max_total_chars


@pytest.mark.asyncio
async def test_reference_gateway_injects_repair_refs_with_smaller_budget_and_patch_schema() -> None:
    digest = hashlib.sha256(b"candidate").hexdigest()
    path = "Catalogs/Order/Ext/ObjectModule.bsl"
    request = _request(
        "repair-task-2",
        "repair-state",
        {
            "failed_criteria": [{"diagnostic": "Метод объекта не обнаружен ПроверитьЗаказ"}],
            "source_context": [
                {
                    "path": path,
                    "sha256": digest,
                    "content": "candidate",
                }
            ],
        },
        repair=True,
    )
    inner = ScriptedModel((ScriptedStep(response=_repair_response(path, digest)),))
    references = _FakeReferences()

    result = await ReferenceAwareModelGateway(inner, references).invoke(request)

    assert result.succeeded
    call = references.calls[0]
    assert call["stage"] is AuthoringReferenceStage.REPAIR
    assert call["max_chars"] == 6_000
    assert call["search_texts"] == ("Метод объекта не обнаружен ПроверитьЗаказ",)
    received = inner.received_requests[0]
    assert any(item.segment_id == "repair-style-references" for item in received.segments)
    policy = next(item for item in received.segments if item.segment_id == "repair-policy")
    assert "must not be returned in repair evidence_ids" in policy.content
    assert "exact-fragment patches" in policy.content
    schema = received.output_schema
    assert schema is not None
    assert "content" not in json.dumps(schema.to_json_schema(), sort_keys=True)
    assert result.structured_output_json is not None
    translated = json.loads(result.structured_output_json)
    assert translated["edits"][0]["content"] == "candidate-fixed"


@pytest.mark.asyncio
async def test_reference_gateway_leaves_other_model_stages_unchanged() -> None:
    request = _request("planner-task-1", "initial-edit-state", {"authorized_sources": []})
    inner = ScriptedModel((ScriptedStep(response=_response(), expected_request=request),))
    references = _FakeReferences()

    await ReferenceAwareModelGateway(inner, references).invoke(request)

    assert references.calls == []
    assert inner.received_requests == (request,)


@pytest.mark.asyncio
async def test_reference_retrieval_failure_degrades_to_original_authoring_request() -> None:
    digest = hashlib.sha256(b"current").hexdigest()
    request = _request(
        "initial-edit-task-3",
        "initial-edit-state",
        {
            "authorized_sources": [
                {
                    "path": "CommonModules/Target/Ext/Module.bsl",
                    "sha256": digest,
                    "content": "current",
                }
            ]
        },
    )
    inner = ScriptedModel((ScriptedStep(response=_response(), expected_request=request),))
    references = _FakeReferences(fail=True)

    await ReferenceAwareModelGateway(inner, references).invoke(request)

    assert len(references.calls) == 1
    assert inner.received_requests == (request,)


@pytest.mark.asyncio
async def test_reference_gateway_never_expands_hard_request_budget() -> None:
    digest = hashlib.sha256(b"current").hexdigest()
    request = _request(
        "initial-edit-task-tight-budget",
        "initial-edit-state",
        {
            "authorized_sources": [
                {
                    "path": "CommonModules/Target/Ext/Module.bsl",
                    "sha256": digest,
                    "content": "current",
                }
            ]
        },
    )
    request = replace(
        request,
        budget=replace(
            request.budget,
            max_total_chars=_context_chars(request) + 9000,
        ),
    )
    inner = ScriptedModel((ScriptedStep(response=_response()),))
    references = _FakeReferences()

    result = await ReferenceAwareModelGateway(inner, references).invoke(request)

    assert result.succeeded
    received = inner.received_requests[0]
    assert received.budget == request.budget
    assert _context_chars(received) <= request.budget.max_total_chars


@pytest.mark.asyncio
async def test_reference_gateway_shares_one_hard_budget_between_project_and_v8std() -> None:
    digest = hashlib.sha256(b"current").hexdigest()
    request = _request(
        "initial-edit-task-common-knowledge",
        "initial-edit-state",
        {
            "rationale": "Использовать серверную проверку",
            "implementation_steps": [{"summary": "Проверить заказ перед записью"}],
            "authorized_sources": [
                {
                    "path": "Catalogs/Order/Ext/ObjectModule.bsl",
                    "sha256": digest,
                    "content": "current",
                }
            ],
        },
    )
    inner = ScriptedModel((ScriptedStep(response=_response()),))
    references = _FakeReferences()
    standards = _FakeStandards()

    result = await ReferenceAwareModelGateway(
        inner,
        references,
        standards,
    ).invoke(request)

    assert result.succeeded
    assert len(standards.searches) == 1
    received = inner.received_requests[0]
    ids = {item.segment_id for item in received.segments}
    assert "initial-edit-style-references" in ids
    assert "initial-edit-official-standards" in ids
    project_segment = next(
        item for item in received.segments if item.segment_id == "initial-edit-style-references"
    )
    project_payload = json.loads(project_segment.content)
    assert project_payload["kind"] == "project-local-bsl-reference"
    assert project_payload["references"]
    assert received.budget == request.budget
    assert _context_chars(received) <= request.budget.max_total_chars
    standards_segment = next(
        item for item in received.segments if item.segment_id == "initial-edit-official-standards"
    )
    assert "official-1c-standard" in standards_segment.content


@pytest.mark.asyncio
async def test_unavailable_standards_degrades_to_project_references() -> None:
    digest = hashlib.sha256(b"current").hexdigest()
    request = _request(
        "initial-edit-task-standards-unavailable",
        "initial-edit-state",
        {
            "authorized_sources": [
                {
                    "path": "CommonModules/Target/Ext/Module.bsl",
                    "sha256": digest,
                    "content": "current",
                }
            ]
        },
    )
    inner = ScriptedModel((ScriptedStep(response=_response()),))
    references = _FakeReferences()
    standards = _FakeStandards(fail=True)

    await ReferenceAwareModelGateway(inner, references, standards).invoke(request)

    received = inner.received_requests[0]
    ids = {item.segment_id for item in received.segments}
    assert "initial-edit-style-references" in ids
    assert "initial-edit-official-standards" not in ids


@pytest.mark.asyncio
async def test_initial_authoring_exact_version_docs_share_common_budget() -> None:
    digest = hashlib.sha256(b"current").hexdigest()
    request = _request(
        "initial-edit-task-docs",
        "initial-edit-state",
        {
            "rationale": "Managed form client must call a server method.",
            "implementation_steps": [{"summary": "Add explicit server validation call"}],
            "authorized_sources": [
                {
                    "path": "Catalogs/Order/Forms/ItemForm/Ext/Form/Module.bsl",
                    "sha256": digest,
                    "content": "current",
                }
            ],
        },
    )
    inner = ScriptedModel((ScriptedStep(response=_response()),))
    references = _FakeReferences()
    standards = _FakeStandards()
    documentation = _FakeDocumentation()

    result = await ReferenceAwareModelGateway(
        inner,
        references,
        standards,
        documentation=documentation,
    ).invoke(request)

    assert result.succeeded
    assert len(documentation.lookups) == 1
    received = inner.received_requests[0]
    ids = {item.segment_id for item in received.segments}
    assert "initial-edit-style-references" in ids
    assert "initial-edit-official-knowledge" in ids
    official = next(
        item for item in received.segments if item.segment_id == "initial-edit-official-knowledge"
    )
    assert "official-1c-documentation" in official.content
    assert "official-1c-standard" in official.content
    assert received.budget == request.budget
    assert _context_chars(received) <= request.budget.max_total_chars


@pytest.mark.asyncio
async def test_initial_authoring_skips_docs_without_platform_semantic_signal() -> None:
    digest = hashlib.sha256(b"current").hexdigest()
    request = _request(
        "initial-edit-task-no-docs",
        "initial-edit-state",
        {
            "rationale": "Rename a local helper.",
            "implementation_steps": [{"summary": "Rename helper"}],
            "authorized_sources": [
                {
                    "path": "CommonModules/Target/Ext/Module.bsl",
                    "sha256": digest,
                    "content": "current",
                }
            ],
        },
    )
    inner = ScriptedModel((ScriptedStep(response=_response()),))
    documentation = _FakeDocumentation()

    await ReferenceAwareModelGateway(
        inner,
        _FakeReferences(),
        _FakeStandards(),
        documentation=documentation,
    ).invoke(request)

    assert documentation.lookups == []


@pytest.mark.asyncio
async def test_change_class_contributes_to_initial_standards_retrieval_terms() -> None:
    digest = hashlib.sha256(b"current").hexdigest()
    request = _request(
        "initial-edit-task-change-class",
        "initial-edit-state",
        {
            "change_class": "metadata",
            "authorized_sources": [
                {
                    "path": "Catalogs/Order/Ext/ObjectModule.bsl",
                    "sha256": digest,
                    "content": "current",
                }
            ],
        },
    )
    inner = ScriptedModel((ScriptedStep(response=_response()),))
    standards = _FakeStandards()

    await ReferenceAwareModelGateway(inner, _FakeReferences(), standards).invoke(request)

    assert len(standards.searches) == 1
    query = getattr(standards.searches[0], "query", "")
    assert "metadata" in query


@pytest.mark.asyncio
async def test_repair_retrieval_terms_use_current_failure_diagnostic() -> None:
    digest = hashlib.sha256(b"current").hexdigest()
    request = _request(
        "repair-task-diagnostic",
        "repair-state",
        {
            "failed_criteria": [
                {
                    "diagnostic": "Managed form server call violates client context.",
                }
            ],
            "source_context": [
                {
                    "path": "Catalogs/Order/Forms/ItemForm/Ext/Form/Module.bsl",
                    "sha256": digest,
                    "content": "current",
                }
            ],
        },
    )
    inner = ScriptedModel((ScriptedStep(response=_response()),))
    standards = _FakeStandards()

    await ReferenceAwareModelGateway(inner, _FakeReferences(), standards).invoke(request)

    assert len(standards.searches) == 1
    query = getattr(standards.searches[0], "query", "")
    assert "Managed form server call violates client context." in query


@pytest.mark.asyncio
async def test_tight_budget_never_rewrites_selected_project_reference_identity() -> None:
    digest = hashlib.sha256(b"current").hexdigest()
    request = _request(
        "initial-edit-task-reference-identity",
        "initial-edit-state",
        {
            "authorized_sources": [
                {
                    "path": "CommonModules/Target/Ext/Module.bsl",
                    "sha256": digest,
                    "content": "current",
                }
            ]
        },
    )
    request = replace(
        request,
        budget=replace(
            request.budget,
            max_total_chars=_context_chars(request) + 5_500,
        ),
    )
    inner = ScriptedModel((ScriptedStep(response=_response()),))
    references = _FakeReferences()
    telemetry = KnowledgeTelemetry()

    result = await ReferenceAwareModelGateway(
        inner,
        references,
        telemetry=telemetry,
    ).invoke(request)

    assert result.succeeded
    received = inner.received_requests[0]
    project = next(
        (item for item in received.segments if item.segment_id == "initial-edit-style-references"),
        None,
    )
    report = telemetry.report_payload()
    selected_ids = report["selected_evidence_ids"]
    assert isinstance(selected_ids, list)
    if project is None:
        assert not any(item.startswith("style-ref:") for item in selected_ids)
    else:
        visible = json.loads(project.content)
        visible_ids = {item["reference_id"] for item in visible["references"]}
        assert visible_ids.issubset(set(selected_ids))


def test_repair_standards_query_keeps_diagnostic_when_goal_is_long() -> None:
    from integrations.runtime_model_references import _standards_query

    diagnostic = "Managed form server call violates client context."
    query = _standards_query(
        AuthoringReferenceStage.REPAIR,
        "goal " * 300,
        (
            AuthoringReferenceTarget(
                SourcePath("Catalogs/Order/Forms/ItemForm/Ext/Form/Module.bsl"),
                "a" * 64,
            ),
        ),
        (diagnostic,),
    )

    assert diagnostic in query
    assert "Catalogs/Order/Forms/ItemForm/Ext/Form/Module.bsl" in query
