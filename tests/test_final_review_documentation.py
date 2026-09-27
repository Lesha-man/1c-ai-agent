from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent._final_review_documentation import final_review_documentation_output_schema
from agent._planner_documentation import (
    PlannerDocumentationRequest,
    documentation_follow_up_evidence,
)
from agent._repair_documentation import (
    bind_repair_operation_controls,
    reset_repair_operation_controls,
)
from agent.final_review import (
    FinalReviewCandidate,
    FinalReviewDecision,
    FinalReviewEvidence,
    FinalReviewEvidenceKind,
)
from agent.final_review_documentation import DocumentationFinalReviewer
from agent.final_review_runtime import FinalReviewAcceptanceVerifier
from agent.knowledge_context import KnowledgeTelemetry
from agent.orchestrator import RepairOrchestrator
from agent.retry import RetryController
from integrations.runtime_final_review import attach_runtime_final_review
from tests.executor_test_support import PATH, FakeTools, FakeWorkspace
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ModelControls,
    ModelFinishReason,
    ModelRequest,
    ModelTurnResult,
    RawModelResponse,
    normalize_response,
)
from tools.onec import OneCTools, OperationControls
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
from tools.workspace import Workspace

NOW = "2026-08-19T14:00:00Z"


def _snippet(text: str = "Official exact-version semantic evidence.") -> DocumentationSnippet:
    return DocumentationSnippet(
        title="Platform semantics",
        section="Managed locks",
        text=text,
        canonical_locator="https://1c-dn.com/library/platform-semantics/",
        source=DocumentationSource.ONEC_DN,
        requested_version="8.3.27",
        resolved_version="8.3.27",
        retrieved_at=NOW,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
    )


def _documentation_evidence_id() -> str:
    return documentation_follow_up_evidence((_snippet(),))[0].segment_id


class FakeStandardsProvider:
    def __init__(self, *, status: StandardsStatus = StandardsStatus.SUCCEEDED) -> None:
        self.status = status
        self.searches: list[object] = []

    async def search(self, request: object) -> StandardsResult:
        self.searches.append(request)
        if self.status is not StandardsStatus.SUCCEEDED:
            return StandardsResult(self.status, message="standards unavailable")
        text = "Keep client/server calls explicit and bounded."
        snippet = StandardSnippet(
            evidence_id="v8std:std995:0",
            standard_id="std995",
            title="Client/server calls",
            section="Boundaries",
            applicability="Managed application",
            text=text,
            canonical_locator="https://its.1c.ru/db/v8std/content/995/hdoc",
            source=StandardsSource.ITS,
            synced_at=NOW,
            content_sha256=hashlib.sha256(text.encode()).hexdigest(),
            corpus_revision="f" * 64,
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


class StandardsVisiblePassModel:
    def __init__(self) -> None:
        self.calls = 0

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        self.calls += 1
        visible = "\n".join(item.content for item in request.segments)
        assert "official-1c-standard" in visible
        assert "Keep client/server calls explicit and bounded." in visible
        state = next(item for item in request.segments if item.segment_id == "final-review-state")
        fingerprint = json.loads(state.content)["candidate_fingerprint"]
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(
                    {
                        "decision": "pass",
                        "candidate_fingerprint": fingerprint,
                        "reason": "Current candidate satisfies visible evidence.",
                        "findings": [],
                    }
                ),
            ),
            duration_seconds=0.0,
        )


class StandardsCitingFindingModel:
    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        state = next(item for item in request.segments if item.segment_id == "final-review-state")
        fingerprint = json.loads(state.content)["candidate_fingerprint"]
        visible = "\n".join(item.content for item in request.segments)
        assert "v8std:std995:0" in visible
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(
                    {
                        "decision": "findings",
                        "candidate_fingerprint": fingerprint,
                        "reason": "Official standard materially exposes one issue.",
                        "findings": [
                            {
                                "finding_id": "std-finding",
                                "severity": "p2",
                                "resources": [PATH.value],
                                "invariant": (
                                    "Server-call boundary must preserve the cited official standard."
                                ),
                                "failure_scenario": (
                                    "The changed path can violate the bounded client/server call "
                                    "contract described by the cited standard."
                                ),
                                "evidence_ids": ["v8std:std995:0"],
                                "suggested_verification": (
                                    "Exercise the affected client/server path under the current candidate."
                                ),
                            }
                        ],
                    }
                ),
            ),
            duration_seconds=0.0,
        )


class FakeDocumentationPort:
    def __init__(self, *, cached: tuple[DocumentationSnippet, ...] = ()) -> None:
        self.cached_snippets = cached
        self.lookup_calls: list[PlannerDocumentationRequest] = []
        self.controls: list[OperationControls] = []

    async def cached(
        self,
        controls: OperationControls,
    ) -> tuple[DocumentationSnippet, ...]:
        self.controls.append(controls)
        return self.cached_snippets

    async def lookup(
        self,
        request: PlannerDocumentationRequest,
        controls: OperationControls,
    ) -> DocumentationResult:
        self.lookup_calls.append(request)
        self.controls.append(controls)
        snippet = _snippet()
        self.cached_snippets = (*self.cached_snippets, snippet)
        return DocumentationResult(
            DocumentationStatus.SUCCEEDED,
            snippet.requested_version,
            (snippet,),
        )


class DocumentationThenFindingModel:
    def __init__(self) -> None:
        self.calls = 0

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        self.calls += 1
        state = next(item for item in request.segments if item.segment_id == "final-review-state")
        fingerprint = json.loads(state.content)["candidate_fingerprint"]
        if self.calls == 1:
            return normalize_response(
                request,
                RawModelResponse(
                    ModelFinishReason.STOP,
                    structured_output_json=json.dumps(
                        {
                            "decision": "documentation",
                            "candidate_fingerprint": fingerprint,
                            "reason": "Need exact-version managed-lock semantics.",
                            "findings": [],
                            "documentation_request": {
                                "operation": "search",
                                "query": "managed lock transaction semantics",
                            },
                        }
                    ),
                ),
                duration_seconds=0.0,
            )
        visible = "\n".join(item.content for item in request.segments)
        assert "Official exact-version semantic evidence." in visible
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(
                    {
                        "decision": "findings",
                        "candidate_fingerprint": fingerprint,
                        "reason": "Exact-version evidence exposes a contract violation.",
                        "findings": [
                            {
                                "finding_id": "platform-lock-contract",
                                "severity": "p2",
                                "resources": [PATH.value],
                                "invariant": "The change must preserve managed-lock semantics.",
                                "failure_scenario": (
                                    "The changed path violates the exact-version lock contract."
                                ),
                                "evidence_ids": [_documentation_evidence_id()],
                                "suggested_verification": (
                                    "Exercise the managed-lock edge under the pinned platform."
                                ),
                            }
                        ],
                    }
                ),
            ),
            duration_seconds=0.0,
        )


class CachedDocumentationPassModel:
    def __init__(self) -> None:
        self.calls = 0

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        self.calls += 1
        visible = "\n".join(item.content for item in request.segments)
        assert "Official exact-version semantic evidence." in visible
        state = next(item for item in request.segments if item.segment_id == "final-review-state")
        fingerprint = json.loads(state.content)["candidate_fingerprint"]
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(
                    {
                        "decision": "pass",
                        "candidate_fingerprint": fingerprint,
                        "reason": "Cached official evidence is sufficient.",
                        "findings": [],
                    }
                ),
            ),
            duration_seconds=0.0,
        )


def _candidate() -> FinalReviewCandidate:
    return FinalReviewCandidate(
        task_id="final-review-docs",
        goal="Preserve exact 1C platform semantics.",
        changed_resources=(PATH.value,),
        mutation_target="base_configuration",
        evidence=(
            FinalReviewEvidence(
                "final-review-plan",
                FinalReviewEvidenceKind.PLAN,
                "{}",
                "plan",
            ),
            FinalReviewEvidence(
                "final-review-diff",
                FinalReviewEvidenceKind.DIFF,
                "{}",
                "diff",
            ),
            FinalReviewEvidence(
                "final-review-verification",
                FinalReviewEvidenceKind.VERIFICATION,
                "{}",
                "verification",
            ),
        ),
    )


def test_documentation_review_schema_requires_follow_up_before_model_blocked() -> None:
    schema = final_review_documentation_output_schema(
        _candidate(),
        allow_blocked=False,
    ).to_json_schema()
    properties = schema["properties"]
    assert isinstance(properties, Mapping)
    decision = properties["decision"]
    assert isinstance(decision, Mapping)

    assert decision["enum"] == ["pass", "findings", "documentation"]


@pytest.mark.asyncio
async def test_final_review_can_request_exact_version_official_documentation() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    documentation = FakeDocumentationPort()
    model = DocumentationThenFindingModel()
    reviewer = DocumentationFinalReviewer(
        model,
        cast(OneCTools, tools),
        documentation_supplier=lambda: documentation,
    )

    invocation = await reviewer.review(
        _candidate(),
        round_number=1,
        controls=DEFAULT_MODEL_CONTROLS,
    )

    assert invocation.result.decision is FinalReviewDecision.FINDINGS
    assert model.calls == 2
    assert len(documentation.lookup_calls) == 1
    assert documentation.lookup_calls[0].query == "managed lock transaction semantics"
    assert invocation.result.findings[0].evidence_ids == (_documentation_evidence_id(),)


class CancellationMarker:
    @property
    def is_cancelled(self) -> bool:
        return False


@pytest.mark.asyncio
async def test_runtime_final_review_late_binds_docs_and_preserves_operation_controls() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    retry = RetryController(CachedDocumentationPassModel())
    orchestrator = RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        retry,
    )
    review_model = CachedDocumentationPassModel()
    attach_runtime_final_review(
        orchestrator,
        cast(Workspace, workspace),
        review_model,
    )
    documentation = FakeDocumentationPort(cached=(_snippet(),))
    cast(Any, retry)._documentation = SimpleNamespace(_documentation=documentation)
    verifier = cast(FinalReviewAcceptanceVerifier, orchestrator._verifier)
    reviewer = verifier._gate._reviewer
    cancellation = CancellationMarker()
    operation_controls = OperationControls(
        timeout_seconds=17.0,
        cancellation=cancellation,
    )
    token = bind_repair_operation_controls(operation_controls)
    try:
        invocation = await reviewer.review(
            _candidate(),
            round_number=1,
            controls=ModelControls(timeout_seconds=2.0),
        )
    finally:
        reset_repair_operation_controls(token)

    assert invocation.result.decision is FinalReviewDecision.PASS
    assert review_model.calls == 1
    assert documentation.controls
    assert documentation.controls[0].timeout_seconds == 17.0
    assert documentation.controls[0].cancellation is cancellation


@pytest.mark.asyncio
async def test_final_review_prefetches_candidate_bound_official_standards() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    standards = FakeStandardsProvider()
    model = StandardsVisiblePassModel()
    reviewer = DocumentationFinalReviewer(
        model,
        cast(OneCTools, tools),
        documentation_supplier=lambda: None,
        standards_provider=standards,
    )

    invocation = await reviewer.review(
        _candidate(),
        round_number=1,
        controls=DEFAULT_MODEL_CONTROLS,
    )

    assert invocation.result.decision is FinalReviewDecision.PASS
    assert model.calls == 1
    assert len(standards.searches) == 1


@pytest.mark.asyncio
async def test_unavailable_final_review_standards_do_not_invent_evidence() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    standards = FakeStandardsProvider(status=StandardsStatus.CACHE_MISSING)
    model = CachedDocumentationPassModel()
    documentation = FakeDocumentationPort(cached=(_snippet(),))
    reviewer = DocumentationFinalReviewer(
        model,
        cast(OneCTools, tools),
        documentation_supplier=lambda: documentation,
        standards_provider=standards,
    )

    invocation = await reviewer.review(
        _candidate(),
        round_number=1,
        controls=DEFAULT_MODEL_CONTROLS,
    )

    assert invocation.result.decision is FinalReviewDecision.PASS
    assert len(standards.searches) == 1


@pytest.mark.asyncio
async def test_final_review_citations_keep_selected_v8std_identity_in_telemetry() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    telemetry = KnowledgeTelemetry()
    reviewer = DocumentationFinalReviewer(
        StandardsCitingFindingModel(),
        cast(OneCTools, tools),
        documentation_supplier=lambda: None,
        standards_provider=FakeStandardsProvider(),
        knowledge_telemetry=telemetry,
    )

    invocation = await reviewer.review(
        _candidate(),
        round_number=1,
        controls=DEFAULT_MODEL_CONTROLS,
    )
    payload = telemetry.report_payload()

    assert invocation.result.decision is FinalReviewDecision.FINDINGS
    selected_ids = payload["selected_evidence_ids"]
    cited_ids = payload["cited_evidence_ids"]
    assert isinstance(selected_ids, list)
    assert isinstance(cited_ids, list)
    assert "v8std:std995:0" in selected_ids
    assert cited_ids == ["v8std:std995:0"]


@pytest.mark.asyncio
async def test_final_review_telemetry_does_not_claim_standards_rejected_by_candidate_budget() -> (
    None
):
    base = _candidate()
    oversized = tuple(
        FinalReviewEvidence(
            f"extra-{index}",
            FinalReviewEvidenceKind.ATTEMPT,
            "x" * 2_000,
            f"fixture:{index}",
        )
        for index in range(17)
    )
    candidate = FinalReviewCandidate(
        task_id=base.task_id,
        goal=base.goal,
        changed_resources=base.changed_resources,
        mutation_target=base.mutation_target,
        evidence=(*base.evidence, *oversized),
    )
    telemetry = KnowledgeTelemetry()
    reviewer = DocumentationFinalReviewer(
        StandardsVisiblePassModel(),
        cast(OneCTools, FakeTools(FakeWorkspace())),
        documentation_supplier=lambda: None,
        standards_provider=FakeStandardsProvider(),
        knowledge_telemetry=telemetry,
    )

    invocation = await reviewer.review(
        candidate,
        round_number=1,
        controls=DEFAULT_MODEL_CONTROLS,
    )
    payload = telemetry.report_payload()

    assert invocation.result.decision is FinalReviewDecision.BLOCKED
    selected_ids = payload["selected_evidence_ids"]
    assert isinstance(selected_ids, list)
    assert "v8std:std995:0" not in selected_ids
