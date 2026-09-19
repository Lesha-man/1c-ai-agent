from __future__ import annotations

import json

from tools.onec_standards import StandardSnippet

from ._planner_context import FollowUpEvidence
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
_MAX_PREFETCH_ITEMS = 5
_MAX_PREFETCH_ITEM_CHARS = 4096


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


def select_planner_standards(
    snippets: tuple[StandardSnippet, ...],
    *,
    max_chars: int,
    already_visible_evidence_ids: frozenset[str] = frozenset(),
) -> KnowledgeSelection:
    if max_chars <= 0:
        raise ValueError("planner standards max_chars must be positive")
    candidates = tuple(
        _standard_evidence(item, ordinal=index)
        for index, item in enumerate(snippets)
    )
    item_chars = min(_MAX_PREFETCH_ITEM_CHARS, max_chars)
    return select_knowledge(
        candidates,
        stage=KnowledgeStage.PLANNING,
        budget=KnowledgeBudget(
            max_chars=max_chars,
            max_estimated_tokens=max(1, max_chars // 4),
            max_items=_MAX_PREFETCH_ITEMS,
            max_item_chars=item_chars,
        ),
        already_visible_evidence_ids=already_visible_evidence_ids,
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


def _standard_evidence(item: StandardSnippet, *, ordinal: int) -> KnowledgeEvidence:
    return KnowledgeEvidence(
        evidence_id=item.evidence_id,
        kind=KnowledgeKind.OFFICIAL_STANDARD,
        reason="official v8std evidence relevant to the task/discovered change surface",
        source=item.canonical_locator,
        title=item.title,
        section=item.section,
        content_sha256=item.content_sha256,
        text=item.text,
        score=max(0, 100_000 - ordinal),
    )


def _provenance(item: KnowledgeEvidence) -> str:
    return (
        f"official-v8std:{item.source}#{item.section};"
        f"sha256={item.content_sha256}"
    )


__all__ = [
    "planner_standards_query",
    "select_planner_standards",
    "standards_follow_up_evidence",
    "standards_state_evidence",
]
