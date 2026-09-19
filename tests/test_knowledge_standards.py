from __future__ import annotations

import hashlib

from agent.knowledge_standards import standards_knowledge_candidates
from tools.onec_standards import StandardSnippet, StandardsSource


def _snippet(
    evidence_id: str,
    standard_id: str,
    title: str,
    section: str,
) -> StandardSnippet:
    text = f"{title}: {section}"
    return StandardSnippet(
        evidence_id=evidence_id,
        standard_id=standard_id,
        title=title,
        section=section,
        applicability="Managed application",
        text=text,
        canonical_locator=f"https://its.1c.ru/db/v8std/content/{standard_id}/hdoc",
        source=StandardsSource.ITS,
        synced_at="2026-09-19T00:00:00Z",
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        corpus_revision="a" * 64,
        chunk_index=0,
    )


def test_title_section_and_standard_id_matches_raise_deterministic_relevance() -> None:
    generic = _snippet("v8std:generic:0", "generic", "General coding", "Modules")
    matched = _snippet(
        "v8std:client-server:0",
        "client-server",
        "Client server interaction",
        "Server calls",
    )

    candidates = standards_knowledge_candidates(
        (generic, matched),
        relevance_terms=("client", "server", "client-server"),
    )
    scores = {item.evidence_id: item.score for item in candidates}

    assert scores["v8std:client-server:0"] > scores["v8std:generic:0"]
