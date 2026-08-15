from __future__ import annotations

import hashlib
from typing import cast

from tests.golden.documentation import grade_documentation_eval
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


def test_capture_rebinds_claimed_digest_to_exact_snippet_text() -> None:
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

    evidence_id = documentation_evidence_id(snippet)
    run = capture_documentation_run(
        "docs-string-prefix-api",
        functional_pass=True,
        result=result,
        consumed_by={evidence_id: ("plan:implementation-1",)},
    )
    documentation = cast(dict[str, object], run["documentation"])
    evidence = cast(list[dict[str, object]], documentation["evidence"])

    assert evidence_id == f"onec-docs:{expected_digest[:24]}"
    assert evidence[0]["content_sha256"] == expected_digest
    assert evidence[0]["content_sha256"] != snippet.content_sha256
    assert grade_documentation_eval("docs-string-prefix-api", run).verified_pass
