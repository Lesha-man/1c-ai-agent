from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import pytest

from agent._planner_documentation import (
    DocumentationEvidenceError,
    PlannerDocumentationOperation,
    PlannerDocumentationRequest,
    documentation_state_evidence,
)
from agent.state import PlanRevision, TaskState
from integrations.runtime_documentation import RuntimeDocumentationService
from tools.onec import OperationControls
from tools.onec_docs import (
    DocumentationReadRequest,
    DocumentationResult,
    DocumentationSearchRequest,
    DocumentationSnippet,
    DocumentationSource,
    DocumentationStatus,
)

NOW = "2026-08-18T20:00:00Z"


def _snippet(text: str = "Official exact-version semantic evidence.") -> DocumentationSnippet:
    return DocumentationSnippet(
        title="Platform semantics",
        section="Transactions",
        text=text,
        canonical_locator="https://1c-dn.com/library/platform-semantics/",
        source=DocumentationSource.ONEC_DN,
        requested_version="8.3.27",
        resolved_version="8.3.27",
        retrieved_at=NOW,
        content_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )


@dataclass
class FakeProvider:
    snippets: tuple[DocumentationSnippet, ...] = field(default_factory=lambda: (_snippet(),))
    searches: list[DocumentationSearchRequest] = field(default_factory=list)
    reads: list[DocumentationReadRequest] = field(default_factory=list)

    async def search(self, request: DocumentationSearchRequest) -> DocumentationResult:
        self.searches.append(request)
        return DocumentationResult(
            DocumentationStatus.SUCCEEDED,
            request.requested_version,
            self.snippets,
        )

    async def read(self, request: DocumentationReadRequest) -> DocumentationResult:
        self.reads.append(request)
        matching = tuple(
            item for item in self.snippets if item.canonical_locator == request.locator
        )
        if not matching:
            return DocumentationResult(
                DocumentationStatus.NO_RESULT,
                request.requested_version,
                message="not found",
            )
        return DocumentationResult(
            DocumentationStatus.SUCCEEDED,
            request.requested_version,
            matching,
        )


@dataclass
class BudgetAwareProvider(FakeProvider):
    async def search(self, request: DocumentationSearchRequest) -> DocumentationResult:
        self.searches.append(request)
        return DocumentationResult(
            DocumentationStatus.SUCCEEDED,
            request.requested_version,
            self.snippets[: request.budget.result_limit],
        )


def _service(
    tmp_path: Path,
    provider: FakeProvider,
    *,
    version: str = "8.3.27",
) -> RuntimeDocumentationService:
    return RuntimeDocumentationService(
        task_dir=tmp_path / "task",
        onec_executable=tmp_path / "1cv8.exe",
        provider=provider,
        version_resolver=lambda _: version,
    )


@pytest.mark.asyncio
async def test_search_is_persisted_and_reused_across_service_instances(tmp_path: Path) -> None:
    provider = FakeProvider()
    request = PlannerDocumentationRequest(
        PlannerDocumentationOperation.SEARCH,
        "Need transaction semantics",
        query="transaction semantics",
    )
    first = _service(tmp_path, provider)

    result = await first.lookup(request, OperationControls())
    cached = await first.lookup(request, OperationControls())

    assert result.status is DocumentationStatus.SUCCEEDED
    assert cached.snippets == result.snippets
    assert len(provider.searches) == 1

    reopened_provider = FakeProvider()
    reopened = _service(tmp_path, reopened_provider)
    reopened_result = await reopened.lookup(request, OperationControls())

    assert reopened_result.snippets == result.snippets
    assert reopened_provider.searches == []
    payload = reopened.report_payload(TaskState.create(task_id="t", goal="g", created_at=NOW))
    assert payload is not None
    assert payload["searches"] == 1
    assert payload["accepted_snippets"] == 1
    assert payload["cache_hits"] == 2


@pytest.mark.asyncio
async def test_search_budget_uses_remaining_task_cache_capacity(tmp_path: Path) -> None:
    provider = BudgetAwareProvider(
        snippets=tuple(_snippet(f"first batch {index}") for index in range(3))
    )
    service = _service(tmp_path, provider)

    for index in range(2):
        if index:
            provider.snippets = tuple(
                _snippet(f"second batch {item}") for item in range(3)
            )
        await service.lookup(
            PlannerDocumentationRequest(
                PlannerDocumentationOperation.SEARCH,
                "Need another semantic section",
                query=f"platform semantics batch {index}",
            ),
            OperationControls(),
        )

    provider.snippets = tuple(_snippet(f"repair batch {index}") for index in range(3))
    result = await service.lookup(
        PlannerDocumentationRequest(
            PlannerDocumentationOperation.SEARCH,
            "Repair surfaced another semantic question",
            query="repair platform semantics",
        ),
        OperationControls(),
    )

    assert provider.searches[-1].budget.result_limit == 2
    assert len(result.snippets) == 2
    payload = service.report_payload(TaskState.create(task_id="t", goal="g", created_at=NOW))
    assert payload is not None
    assert payload["accepted_snippets"] == 8


@pytest.mark.asyncio
async def test_resume_rejects_platform_version_drift(tmp_path: Path) -> None:
    provider = FakeProvider()
    request = PlannerDocumentationRequest(
        PlannerDocumentationOperation.SEARCH,
        "Need exact semantics",
        query="platform semantics",
    )
    await _service(tmp_path, provider).lookup(request, OperationControls())

    with pytest.raises(DocumentationEvidenceError, match="platform version"):
        await _service(tmp_path, FakeProvider(), version="8.3.28").cached(OperationControls())


@pytest.mark.asyncio
async def test_version_attestation_failure_blocks_before_provider_call(tmp_path: Path) -> None:
    provider = FakeProvider()

    def fail_version(_: Path) -> str:
        raise RuntimeError("version unavailable")

    service = RuntimeDocumentationService(
        task_dir=tmp_path / "task",
        onec_executable=tmp_path / "1cv8.exe",
        provider=provider,
        version_resolver=fail_version,
    )
    request = PlannerDocumentationRequest(
        PlannerDocumentationOperation.SEARCH,
        "Need exact semantics",
        query="platform semantics",
    )

    with pytest.raises(DocumentationEvidenceError, match="cannot attest"):
        await service.lookup(request, OperationControls())

    assert provider.searches == []


@pytest.mark.asyncio
async def test_read_requires_locator_from_accepted_task_evidence(tmp_path: Path) -> None:
    provider = FakeProvider()
    service = _service(tmp_path, provider)
    request = PlannerDocumentationRequest(
        PlannerDocumentationOperation.READ,
        "Need detail",
        locator="https://1c-dn.com/library/not-searched/",
    )

    with pytest.raises(DocumentationEvidenceError, match="not returned"):
        await service.lookup(request, OperationControls())

    assert provider.reads == []


@pytest.mark.asyncio
async def test_persisted_content_hash_tampering_fails_closed(tmp_path: Path) -> None:
    provider = FakeProvider()
    service = _service(tmp_path, provider)
    request = PlannerDocumentationRequest(
        PlannerDocumentationOperation.SEARCH,
        "Need exact semantics",
        query="platform semantics",
    )
    await service.lookup(request, OperationControls())
    state_path = tmp_path / "task" / "evidence" / "official-documentation.json"
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    snippets = cast(list[dict[str, object]], payload["snippets"])
    snippets[0]["text"] = "tampered"
    state_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(DocumentationEvidenceError, match="content hash"):
        await _service(tmp_path, FakeProvider()).cached(OperationControls())


@pytest.mark.asyncio
async def test_report_marks_documentation_used_by_plan_revision(tmp_path: Path) -> None:
    provider = FakeProvider()
    service = _service(tmp_path, provider)
    request = PlannerDocumentationRequest(
        PlannerDocumentationOperation.SEARCH,
        "Need exact semantics",
        query="platform semantics",
    )
    result = await service.lookup(request, OperationControls())
    evidence = documentation_state_evidence(result.snippets, recorded_at=NOW)[0]
    state = TaskState.create(task_id="t", goal="g", created_at=NOW)
    state = state.add_evidence(evidence, updated_at=NOW)
    state = state.add_plan_revision(
        PlanRevision(1, "plan-1", NOW, "Used official semantics", (evidence.evidence_id,)),
        updated_at=NOW,
    )

    payload = service.report_payload(state)

    assert payload is not None
    assert payload["requested_version"] == "8.3.27"
    report_evidence = cast(list[dict[str, object]], payload["evidence"])
    assert report_evidence[0]["materially_used_by_plan"] is True
