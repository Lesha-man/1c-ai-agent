from __future__ import annotations

import hashlib

import pytest

from tests.golden.documentation_capture import (
    capture_documentation_run,
    documentation_evidence_id,
)
from tools.onec_docs import (
    DocumentationResult,
    DocumentationSnippet,
    DocumentationSource,
    DocumentationStatus,
)


def test_capture_rejects_mismatched_source_digest_instead_of_rewriting_it() -> None:
    text = "Official reference for СтрНачинаетсяС prefix semantics."
    expected_digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    snippet = DocumentationSnippet(
        title="String functions",
        section="СтрНачинаетсяС",
        text=text,
        canonical_locator="https://its.1c.ru/db/v8327doc/content/1000",
        source=DocumentationSource.ITS,
        requested_version="8.3.27",
        resolved_version="8.3.27",
        retrieved_at="2026-08-15T12:00:00+00:00",
        content_sha256="f" * 64,
    )
    result = DocumentationResult(
        DocumentationStatus.SUCCEEDED,
        "8.3.27",
        (snippet,),
    )

    assert snippet.content_sha256 != expected_digest
    with pytest.raises(ValueError, match="does not match the exact captured text"):
        documentation_evidence_id(snippet)
    with pytest.raises(ValueError, match="does not match the exact captured text"):
        capture_documentation_run(
            "docs-string-prefix-api",
            functional_pass=True,
            result=result,
        )
