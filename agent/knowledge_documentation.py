from __future__ import annotations

import hashlib

from tools.onec_docs import DocumentationSnippet

from .knowledge_context import KnowledgeEvidence, KnowledgeKind


def documentation_knowledge_candidates(
    snippets: tuple[DocumentationSnippet, ...],
    *,
    base_score: int = 180_000,
) -> tuple[KnowledgeEvidence, ...]:
    return tuple(
        KnowledgeEvidence(
            evidence_id=(
                "official-doc:"
                + hashlib.sha256(
                    (
                        item.canonical_locator
                        + "\0"
                        + item.requested_version
                        + "\0"
                        + item.resolved_version
                        + "\0"
                        + item.content_sha256
                    ).encode("utf-8")
                ).hexdigest()[:24]
            ),
            kind=KnowledgeKind.OFFICIAL_DOCUMENTATION,
            reason=(
                "exact-version official 1C platform/API semantics; "
                f"requested={item.requested_version}; resolved={item.resolved_version}"
            ),
            source=item.canonical_locator,
            title=item.title,
            section=item.section,
            content_sha256=item.content_sha256,
            text=item.text,
            score=max(0, base_score - index),
            truncated=item.truncated,
        )
        for index, item in enumerate(snippets)
    )


__all__ = ["documentation_knowledge_candidates"]
