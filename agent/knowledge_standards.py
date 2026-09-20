from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, cast

from tools.onec_standards import StandardSnippet

from ._planner_context import FollowUpEvidence
from ._planner_schema import planner_output_schema
from ._planner_types import PlannerValidationError
from .discovery import DiscoveryBundle
from .knowledge_context import (
    KnowledgeBudget,
    KnowledgeEvidence,
    KnowledgeKind,
    KnowledgeSelection,
    KnowledgeStage,
    select_knowledge,
)
from .state import EvidenceKind, EvidenceRef

_MAX_QUERY_CHARS = 512
_MAX_EVIDENCE_ID_CHARS = 512
_MAX_PREFETCH_ITEMS = 5
_STANDARDS_DECISION = "standards"
_MAX_PREFETCH_ITEM_CHARS = 4096


class PlannerStandardsOperation(StrEnum):
    SEARCH = "search"
    READ = "read"


@dataclass(frozen=True, slots=True)
class PlannerStandardsRequest:
    operation: PlannerStandardsOperation
    reason: str
    query: str | None = None
    evidence_id: str | None = None

    def __post_init__(self) -> None:
        reason = self.reason.strip()
        if not reason:
            raise PlannerValidationError("standards request requires a reason")
        object.__setattr__(self, "reason", reason)
        if self.operation is PlannerStandardsOperation.SEARCH:
            query = (self.query or "").strip()
            if not query or len(query) > _MAX_QUERY_CHARS:
                raise PlannerValidationError("standards search requires one concrete bounded query")
            if self.evidence_id is not None:
                raise PlannerValidationError("standards search cannot include evidence_id")
            object.__setattr__(self, "query", query)
            return
        if self.operation is PlannerStandardsOperation.READ:
            evidence_id = (self.evidence_id or "").strip()
            if not evidence_id or len(evidence_id) > _MAX_EVIDENCE_ID_CHARS:
                raise PlannerValidationError(
                    "standards read requires one bounded accepted evidence_id"
                )
            if self.query is not None:
                raise PlannerValidationError("standards read cannot include a query")
            object.__setattr__(self, "evidence_id", evidence_id)
            return
        raise PlannerValidationError("unsupported standards operation")


def parse_standards_request(payload: str) -> PlannerStandardsRequest | None:
    canonical = planner_output_schema().validate_json(payload, max_chars=262_144)
    root = cast(dict[str, Any], json.loads(canonical))
    if root["decision"] != _STANDARDS_DECISION:
        if root.get("standards_request") is not None:
            raise PlannerValidationError(
                "non-standards decision cannot include standards_request"
            )
        return None
    if root.get("plan") is not None or root.get("documentation_request") is not None:
        raise PlannerValidationError("standards decision cannot include plan/documentation_request")
    raw = root.get("standards_request")
    if not isinstance(raw, dict):
        raise PlannerValidationError("standards decision requires standards_request")
    try:
        operation = PlannerStandardsOperation(raw["operation"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PlannerValidationError("invalid standards request operation") from exc
    query = raw.get("query")
    evidence_id = raw.get("evidence_id")
    if query is not None and not isinstance(query, str):
        raise PlannerValidationError("standards query must be a string")
    if evidence_id is not None and not isinstance(evidence_id, str):
        raise PlannerValidationError("standards evidence_id must be a string")
    return PlannerStandardsRequest(
        operation,
        cast(str, root["reason"]),
        query=query,
        evidence_id=evidence_id,
    )


def standards_request_signature(
    request: PlannerStandardsRequest,
) -> tuple[str, str, str | None]:
    return request.operation.value, request.query or "", request.evidence_id


def planner_standards_query(goal: str, discovery: DiscoveryBundle) -> str:
    pieces = ["1C development standards", "task", " ".join(goal.split())]
    resources: list[str] = []
    for candidate in discovery.candidates[:4]:
        if candidate.target is not None:
            resources.append(candidate.target.reference)
        else:
            resources.append(candidate.source_path.value)
    if resources:
        pieces.extend(("resources", " ".join(resources)))
    return " | ".join(pieces)[:_MAX_QUERY_CHARS]


def standards_knowledge_candidates(
    snippets: tuple[StandardSnippet, ...],
    *,
    base_score: int = 100_000,
    relevance_terms: tuple[str, ...] = (),
) -> tuple[KnowledgeEvidence, ...]:
    return tuple(
        _standard_evidence(
            item,
            ordinal=index,
            base_score=base_score,
            relevance_terms=relevance_terms,
        )
        for index, item in enumerate(snippets)
    )


def select_standards(
    snippets: tuple[StandardSnippet, ...],
    *,
    stage: KnowledgeStage,
    max_chars: int,
    already_visible_evidence_ids: frozenset[str] = frozenset(),
    relevance_terms: tuple[str, ...] = (),
) -> KnowledgeSelection:
    if max_chars <= 0:
        raise ValueError("standards max_chars must be positive")
    candidates = standards_knowledge_candidates(
        snippets,
        relevance_terms=relevance_terms,
    )
    item_chars = min(_MAX_PREFETCH_ITEM_CHARS, max_chars)
    return select_knowledge(
        candidates,
        stage=stage,
        budget=KnowledgeBudget(
            max_chars=max_chars,
            max_estimated_tokens=max(1, max_chars // 4),
            max_items=_MAX_PREFETCH_ITEMS,
            max_item_chars=item_chars,
        ),
        already_visible_evidence_ids=already_visible_evidence_ids,
    )


def select_planner_standards(
    snippets: tuple[StandardSnippet, ...],
    *,
    max_chars: int,
    already_visible_evidence_ids: frozenset[str] = frozenset(),
    relevance_terms: tuple[str, ...] = (),
) -> KnowledgeSelection:
    return select_standards(
        snippets,
        stage=KnowledgeStage.PLANNING,
        max_chars=max_chars,
        already_visible_evidence_ids=already_visible_evidence_ids,
        relevance_terms=relevance_terms,
    )


def standards_follow_up_evidence(
    selection: KnowledgeSelection,
) -> tuple[FollowUpEvidence, ...]:
    return tuple(
        FollowUpEvidence(
            segment_id=item.evidence_id,
            content=item.context_content,
            provenance=_provenance(item),
            resource_refs=(),
        )
        for item in selection.evidence
    )


def standards_state_evidence(
    selection: KnowledgeSelection,
    *,
    recorded_at: str,
) -> tuple[EvidenceRef, ...]:
    return tuple(
        EvidenceRef(
            evidence_id=item.evidence_id,
            kind=EvidenceKind.IMPLEMENTATION,
            source="official-standards:its.1c.ru",
            recorded_at=recorded_at,
            summary=json.dumps(
                {
                    "kind": item.kind.value,
                    "source": item.source,
                    "title": item.title,
                    "section": item.section,
                    "content_sha256": item.content_sha256,
                    "truncated": item.truncated,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
            artifact_ref=f"{item.source}#{item.section}",
        )
        for item in selection.evidence
    )


def _standard_evidence(
    item: StandardSnippet,
    *,
    ordinal: int,
    base_score: int,
    relevance_terms: tuple[str, ...],
) -> KnowledgeEvidence:
    return KnowledgeEvidence(
        evidence_id=item.evidence_id,
        kind=KnowledgeKind.OFFICIAL_STANDARD,
        reason="official v8std evidence relevant to the task/discovered change surface",
        source=item.canonical_locator,
        title=item.title,
        section=item.section,
        content_sha256=item.content_sha256,
        text=item.text,
        score=min(
            1_000_000,
            max(0, base_score - ordinal + _relevance_bonus(item, relevance_terms)),
        ),
        truncated=item.truncated,
    )


def _relevance_bonus(
    item: StandardSnippet,
    relevance_terms: tuple[str, ...],
) -> int:
    haystack = (
        f"{item.standard_id or ''} {item.title} {item.section} {item.applicability}"
    ).casefold()
    normalized = tuple(
        dict.fromkeys(
            term.strip().casefold()
            for term in relevance_terms[:24]
            if isinstance(term, str) and term.strip()
        )
    )
    return min(100_000, sum(5_000 for term in normalized if term in haystack))


def _provenance(item: KnowledgeEvidence) -> str:
    return f"official-v8std:{item.source}#{item.section};sha256={item.content_sha256}"


__all__ = [
    "PlannerStandardsOperation",
    "PlannerStandardsRequest",
    "parse_standards_request",
    "planner_standards_query",
    "select_planner_standards",
    "select_standards",
    "standards_follow_up_evidence",
    "standards_knowledge_candidates",
    "standards_request_signature",
    "standards_state_evidence",
]
