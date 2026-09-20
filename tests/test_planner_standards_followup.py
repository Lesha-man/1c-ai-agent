from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field

import pytest

from agent._planner_types import PlanningDecision
from agent.planner import Planner
from agent.state import BlockerKind, TaskStatus
from integrations.llm import ScriptedModel, ScriptedStep
from tests.test_planner import NOW, _bundle, _plan, _response, _state, _tools
from tools.onec_standards import (
    StandardSnippet,
    StandardsResult,
    StandardsSource,
    StandardsStatus,
)


def _snippet(evidence_id: str, text: str) -> StandardSnippet:
    return StandardSnippet(
        evidence_id=evidence_id,
        standard_id="std997",
        title="Development standard",
        section="Bounded guidance",
        applicability="Managed application",
        text=text,
        canonical_locator="https://its.1c.ru/db/v8std/content/997/hdoc",
        source=StandardsSource.ITS,
        synced_at="2026-09-19T00:00:00Z",
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        corpus_revision="d" * 64,
        chunk_index=0,
    )


@dataclass
class _Standards:
    searches: list[StandardsResult]
    reads: dict[str, StandardsResult] = field(default_factory=dict)
    search_requests: list[object] = field(default_factory=list)
    read_requests: list[object] = field(default_factory=list)

    async def search(self, request: object) -> StandardsResult:
        self.search_requests.append(request)
        if not self.searches:
            raise AssertionError("unexpected standards search")
        return self.searches.pop(0)

    async def read(self, request: object) -> StandardsResult:
        self.read_requests.append(request)
        evidence_id = getattr(request, "evidence_id", None)
        if not isinstance(evidence_id, str) or evidence_id not in self.reads:
            raise AssertionError(f"unexpected standards read: {request!r}")
        return self.reads[evidence_id]


def _request(
    *,
    operation: str = "search",
    query: str | None = "managed form server calls",
    evidence_id: str | None = None,
) -> Mapping[str, object]:
    request: dict[str, object] = {"operation": operation}
    if query is not None:
        request["query"] = query
    if evidence_id is not None:
        request["evidence_id"] = evidence_id
    return {
        "decision": "standards",
        "reason": "The plan depends on exact official development guidance.",
        "standards_request": request,
    }


@pytest.mark.asyncio
async def test_planner_can_search_standards_follow_up_then_cite_evidence() -> None:
    state = _state()
    tools, raw = _tools()
    baseline = _snippet("v8std:std997:0", "baseline guidance")
    follow_up = _snippet("v8std:std997:1", "specific managed form guidance")
    standards = _Standards(
        searches=[
            StandardsResult(
                StandardsStatus.SUCCEEDED,
                (baseline,),
                corpus_revision=baseline.corpus_revision,
                corpus_complete=True,
            ),
            StandardsResult(
                StandardsStatus.SUCCEEDED,
                (follow_up,),
                corpus_revision=follow_up.corpus_revision,
                corpus_complete=True,
            ),
        ]
    )
    final = _plan(state, evidence="followup-prefetch-source-1")
    plan = final["plan"]
    assert isinstance(plan, dict)
    provenance = plan["provenance_ids"]
    assert isinstance(provenance, list)
    provenance.append(follow_up.evidence_id)
    model = ScriptedModel(
        (
            ScriptedStep(response=_response(_request())),
            ScriptedStep(response=_response(final)),
        )
    )

    result = await Planner(model, tools, standards=standards).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.PLAN
    assert result.model_turns == 2
    assert result.follow_up_calls == 3
    assert len(standards.search_requests) == 2
    assert follow_up.evidence_id in result.state.plan_revisions[-1].evidence_ids
    assert raw.mutations == []


@pytest.mark.asyncio
async def test_standards_read_requires_previously_accepted_evidence_id() -> None:
    state = _state()
    tools, raw = _tools()
    baseline = _snippet("v8std:std997:0", "baseline guidance")
    standards = _Standards(
        searches=[
            StandardsResult(
                StandardsStatus.SUCCEEDED,
                (baseline,),
                corpus_revision=baseline.corpus_revision,
                corpus_complete=True,
            )
        ]
    )
    model = ScriptedModel(
        (
            ScriptedStep(
                response=_response(
                    _request(
                        operation="read",
                        query=None,
                        evidence_id="v8std:std997:missing",
                    )
                )
            ),
        )
    )

    result = await Planner(model, tools, standards=standards).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.BLOCKED
    assert result.state.status is TaskStatus.BLOCKED
    assert standards.read_requests == []
    assert raw.mutations == []


@pytest.mark.asyncio
async def test_required_standards_without_provider_is_external_dependency() -> None:
    state = _state()
    tools, raw = _tools()
    model = ScriptedModel((ScriptedStep(response=_response(_request())),))

    result = await Planner(model, tools).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.BLOCKED
    assert result.state.blocker is not None
    assert result.state.blocker.kind is BlockerKind.EXTERNAL_DEPENDENCY
    assert raw.mutations == []


def test_non_standards_decision_rejects_leftover_standards_request() -> None:
    from agent.knowledge_standards import parse_standards_request
    from agent._planner_types import PlannerValidationError
    import json

    payload = {
        "decision": "needs-human",
        "reason": "No safe plan.",
        "standards_request": {"operation": "search", "query": "server calls"},
    }
    with pytest.raises(PlannerValidationError, match="cannot include standards_request"):
        parse_standards_request(json.dumps(payload))
