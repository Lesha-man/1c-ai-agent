from __future__ import annotations

import hashlib

from agent.knowledge_documentation import documentation_knowledge_candidates
from tools.onec_docs import DocumentationSnippet, DocumentationSource


def _snippet(locator: str) -> DocumentationSnippet:
    text = "Identical platform semantics."
    return DocumentationSnippet(
        title="Platform semantics",
        section="Method",
        text=text,
        canonical_locator=locator,
        source=DocumentationSource.ONEC_DN,
        requested_version="8.3.27",
        resolved_version="8.3.27",
        retrieved_at="2026-09-20T00:00:00Z",
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
    )


def test_identical_text_from_distinct_official_locators_has_distinct_identity() -> None:
    candidates = documentation_knowledge_candidates(
        (
            _snippet("https://1c-dn.com/library/page-a/"),
            _snippet("https://1c-dn.com/library/page-b/"),
        )
    )

    assert candidates[0].content_sha256 == candidates[1].content_sha256
    assert candidates[0].evidence_id != candidates[1].evidence_id
