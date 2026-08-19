from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field

import pytest

from agent._planner_documentation import (
    DocumentationEvidenceError,
    PlannerDocumentationRequest,
    documentation_follow_up_evidence,
)
from agent._planner_types import PlanningDecision
from agent.planner import Planner
from agent.state import BlockerKind, TaskStatus
from integrations.llm import ScriptedModel, ScriptedStep
from tests.test_planner import NOW, _bundle, _plan, _response, _state, _tools
from tools.onec import OperationControls
from tools.onec_docs import (
    DocumentationResult,
    DocumentationSnippet,
    DocumentationSource,
    DocumentationStatus,
)


def _snippet(
    text: str = "Transactions are scoped to the current 1C session.",
) -> DocumentationSnippet:
    return DocumentationSnippet(
        title="Transactions",
        section="Platform transactions",
        text=text,
        canonical_locator="https://1c-dn.com/library/transactions/",
        source=DocumentationSource.ONEC_DN,
        requested_version="8.3.27",
        resolved_version="8.3.27",
        retrieved_at="2026-08-18T20:00:00Z",
        content_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )


@dataclass
class FakeDocumentation:
    result: DocumentationResult
    cached_snippets: tuple[DocumentationSnippet, ...] = ()
    lookups: list[PlannerDocumentationRequest] = field(default_factory=list)
    cache_reads: int = 0
    cache_error: DocumentationEvidenceError | None = None

    async def cached(
        self,
        controls: OperationControls,
    ) -> tuple[DocumentationSnippet, ...]:
        del controls
        self.cache_reads += 1
        if self.cache_error is not None:
            raise self.cache_error
        return self.cached_snippets

    async def lookup(
        self,
        request: PlannerDocumentationRequest,
        controls: OperationControls,
    ) -> DocumentationResult:
        del controls
        self.lookups.append(request)
        return self.result


def _documentation_request(
    *,
    operation: str = "search",
    query: str | None = "1C transaction semantics",
    locator: str | None = None,
) -> Mapping[str, object]:
    request: dict[str, object] = {"operation": operation}
    if query is not None:
        request["query"] = query
    if locator is not None:
        request["locator"] = locator
    return {
        "decision": "documentation",
        "reason": "The plan depends on exact 1C platform semantics.",
        "documentation_request": request,
    }


@pytest.mark.asyncio
async def test_planner_requests_exact_documentation_then_cites_durable_evidence() -> None:
    state = _state()
    tools, _ = _tools()
    snippet = _snippet()
    evidence_id = documentation_follow_up_evidence((snippet,))[0].segment_id
    final = _plan(state)
    assert isinstance(final["plan"], dict)
    final["plan"]["provenance_ids"] = ["evidence-1", evidence_id]
    docs = FakeDocumentation(
        DocumentationResult(DocumentationStatus.SUCCEEDED, "8.3.27", (snippet,))
    )
    model = ScriptedModel(
        (
            ScriptedStep(response=_response(_documentation_request())),
            ScriptedStep(response=_response(final)),
        )
    )

    result = await Planner(model, tools, documentation=docs).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.PLAN
    assert result.state.status is TaskStatus.EXECUTING
    assert len(docs.lookups) == 1
    assert docs.lookups[0].query == "1C transaction semantics"
    assert evidence_id in {item.evidence_id for item in result.state.evidence}
    assert evidence_id in result.state.plan_revisions[-1].evidence_ids
    assert any(
        "official-1c-documentation" in segment.content
        for segment in model.received_requests[1].segments
    )


@pytest.mark.asyncio
async def test_required_documentation_no_result_blocks_before_mutation() -> None:
    state = _state()
    tools, raw = _tools()
    docs = FakeDocumentation(
        DocumentationResult(
            DocumentationStatus.NO_RESULT,
            "8.3.27",
            message="no exact-version result",
        )
    )
    model = ScriptedModel((ScriptedStep(response=_response(_documentation_request())),))

    result = await Planner(model, tools, documentation=docs).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.BLOCKED
    assert result.state.status is TaskStatus.BLOCKED
    assert result.state.blocker is not None
    assert result.state.blocker.kind is BlockerKind.EXTERNAL_DEPENDENCY
    assert raw.mutations == []


@pytest.mark.asyncio
async def test_corrupt_documentation_cache_is_a_safety_blocker() -> None:
    state = _state()
    tools, raw = _tools()
    docs = FakeDocumentation(
        DocumentationResult(
            DocumentationStatus.NO_RESULT,
            "8.3.27",
            message="unused because cached() fails first",
        ),
        cache_error=DocumentationEvidenceError("persisted documentation cache is malformed"),
    )
    model = ScriptedModel(())

    result = await Planner(model, tools, documentation=docs).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.BLOCKED
    assert result.state.blocker is not None
    assert result.state.blocker.kind is BlockerKind.SAFETY_BOUNDARY
    assert raw.mutations == []
    assert model.received_requests == ()


@pytest.mark.asyncio
async def test_documentation_cannot_authorize_mutating_resource() -> None:
    state = _state()
    tools, raw = _tools()
    snippet = _snippet()
    evidence_id = documentation_follow_up_evidence((snippet,))[0].segment_id
    final = _plan(state, evidence=evidence_id)
    docs = FakeDocumentation(
        DocumentationResult(DocumentationStatus.SUCCEEDED, "8.3.27", (snippet,)),
        cached_snippets=(snippet,),
    )
    model = ScriptedModel((ScriptedStep(response=_response(final)),))

    result = await Planner(model, tools, documentation=docs).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.BLOCKED
    assert result.state.status is TaskStatus.BLOCKED
    assert "not linked to its cited discovery evidence" in result.reason
    assert raw.mutations == []


@pytest.mark.asyncio
async def test_documentation_read_requires_previously_accepted_locator() -> None:
    state = _state()
    tools, _ = _tools()
    docs = FakeDocumentation(
        DocumentationResult(DocumentationStatus.SUCCEEDED, "8.3.27", (_snippet(),))
    )
    payload = _documentation_request(
        operation="read",
        query=None,
        locator="https://1c-dn.com/library/not-discovered/",
    )
    model = ScriptedModel((ScriptedStep(response=_response(payload)),))

    result = await Planner(model, tools, documentation=docs).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.state.status is TaskStatus.BLOCKED
    assert result.state.blocker is not None
    assert result.state.blocker.kind is BlockerKind.SAFETY_BOUNDARY
    assert docs.lookups == []


@pytest.mark.asyncio
async def test_source_only_plan_does_not_fetch_documentation() -> None:
    state = _state()
    tools, _ = _tools()
    docs = FakeDocumentation(
        DocumentationResult(DocumentationStatus.SUCCEEDED, "8.3.27", (_snippet(),))
    )
    model = ScriptedModel((ScriptedStep(response=_response(_plan(state))),))

    result = await Planner(model, tools, documentation=docs).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.PLAN
    assert docs.cache_reads == 1
    assert docs.lookups == []


@pytest.mark.asyncio
async def test_planner_can_restore_all_eight_task_cached_documentation_snippets() -> None:
    state = _state()
    tools, _ = _tools()
    snippets = tuple(_snippet(f"cached platform evidence {index}") for index in range(8))
    docs = FakeDocumentation(
        DocumentationResult(DocumentationStatus.SUCCEEDED, "8.3.27", snippets),
        cached_snippets=snippets,
    )
    model = ScriptedModel((ScriptedStep(response=_response(_plan(state))),))

    result = await Planner(model, tools, documentation=docs).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.PLAN
    assert docs.cache_reads == 1
    assert docs.lookups == []
    assert (
        len(
            {
                item.evidence_id
                for item in result.state.evidence
                if item.source.startswith("official-docs:")
            }
        )
        == 8
    )
