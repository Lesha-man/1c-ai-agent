from __future__ import annotations

from tests.golden.documentation import grade_documentation_eval
from tests.golden.documentation_capture import capture_documentation_run
from tools.onec_docs import DocumentationResult, DocumentationStatus


def test_correct_version_retrieval_is_distinct_from_consumption() -> None:
    run = {
        "task_id": "docs-string-prefix-api",
        "functional_pass": True,
        "documentation": {
            "requested": True,
            "status": "succeeded",
            "evidence": [
                {
                    "evidence_id": "docs-retrieved-only",
                    "source": "its.1c.ru",
                    "requested_version": "8.3.27",
                    "resolved_version": "8.3.27",
                    "canonical_locator": "https://its.1c.ru/db/v8327doc/content/1000",
                    "title": "String functions",
                    "section": "СтрНачинаетсяС",
                    "text": "Official platform reference for СтрНачинаетсяС prefix semantics.",
                    "retrieved_at": "2026-08-15T12:00:00+00:00",
                    "content_sha256": "c" * 64,
                    "consumed_by": [],
                }
            ],
        },
    }

    grade = grade_documentation_eval("docs-string-prefix-api", run)

    assert grade.documentation_retrieved
    assert grade.correct_version_retrieved
    assert not grade.documentation_consumed
    assert not grade.documentation_evidence_pass
    assert not grade.verified_pass
    assert grade.rejected_evidence_ids == ("docs-retrieved-only",)


def test_unsuccessful_normalized_issue_51_result_remains_inconclusive() -> None:
    result = DocumentationResult(
        DocumentationStatus.SOURCE_UNAVAILABLE,
        "8.3.27",
        (),
        "official source temporarily unavailable",
    )
    run = capture_documentation_run(
        "docs-string-prefix-api",
        functional_pass=True,
        result=result,
    )

    grade = grade_documentation_eval("docs-string-prefix-api", run)

    assert grade.documentation_requested
    assert grade.documentation_status is DocumentationStatus.SOURCE_UNAVAILABLE
    assert not grade.documentation_retrieved
    assert not grade.correct_version_retrieved
    assert not grade.documentation_consumed
    assert not grade.documentation_evidence_pass
    assert not grade.verified_pass
    assert grade.category == "documentation-unavailable"
