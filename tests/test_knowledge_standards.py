from __future__ import annotations

import hashlib
import json

from agent.knowledge_context import KnowledgeStage
from agent.knowledge_standards import (
    select_standards,
    standards_follow_up_evidence,
    standards_knowledge_candidates,
)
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
    generic = _snippet("v8std:std994:0", "std994", "General coding", "Modules")
    matched = _snippet(
        "v8std:std995:0",
        "std995",
        "Client server interaction",
        "Server calls",
    )

    candidates = standards_knowledge_candidates(
        (generic, matched),
        relevance_terms=("client", "server", "client-server"),
    )
    scores = {item.evidence_id: item.score for item in candidates}

    assert scores["v8std:std995:0"] > scores["v8std:std994:0"]


def test_official_standard_evidence_never_grants_resource_authority() -> None:
    snippet = _snippet(
        "v8std:std996:0",
        "std996",
        "Managed form standards",
        "Client server calls",
    )
    selection = select_standards(
        (snippet,),
        stage=KnowledgeStage.PLANNING,
        max_chars=4096,
        relevance_terms=("managed", "form", "client", "server"),
    )

    evidence = standards_follow_up_evidence(selection)

    assert len(evidence) == 1
    assert evidence[0].resource_refs == ()
    payload = json.loads(evidence[0].content)
    assert payload["kind"] == "official-1c-standard"
    assert payload["source"] == snippet.canonical_locator


def test_standard_candidate_preserves_provider_truncation() -> None:
    from dataclasses import replace

    snippet = replace(
        _snippet("v8std:std997:0", "std997", "Queries", "Bounds"),
        truncated=True,
    )

    candidate = standards_knowledge_candidates((snippet,))[0]

    assert candidate.truncated is True
