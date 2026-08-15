from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence

from tools.onec_docs import DocumentationResult, DocumentationSnippet


def _verified_sha256(snippet: DocumentationSnippet) -> str:
    """Verify #51 content provenance before deriving any benchmark identity."""

    computed = hashlib.sha256(snippet.text.encode("utf-8")).hexdigest()
    if snippet.content_sha256 != computed:
        raise ValueError(
            "documentation snippet content_sha256 does not match the exact captured text"
        )
    return computed


def documentation_evidence_id(snippet: DocumentationSnippet) -> str:
    """Derive a stable evidence identity only from integrity-checked #51 content."""

    return f"onec-docs:{_verified_sha256(snippet)[:24]}"


def capture_documentation_run(
    task_id: str,
    *,
    functional_pass: bool,
    result: DocumentationResult,
    consumed_by: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, object]:
    """Convert a normalized #51 result into the network-free Golden grader record."""

    consumption_map: Mapping[str, Sequence[str]] = {} if consumed_by is None else consumed_by
    evidence: list[dict[str, object]] = []
    for snippet in result.snippets:
        digest = _verified_sha256(snippet)
        evidence_id = f"onec-docs:{digest[:24]}"
        consumption = tuple(consumption_map.get(evidence_id, ()))
        evidence.append(
            {
                "evidence_id": evidence_id,
                "source": snippet.source.value,
                "requested_version": snippet.requested_version,
                "resolved_version": snippet.resolved_version,
                "canonical_locator": snippet.canonical_locator,
                "title": snippet.title,
                "section": snippet.section,
                "text": snippet.text,
                "retrieved_at": snippet.retrieved_at,
                "content_sha256": digest,
                "consumed_by": list(consumption),
            }
        )
    return {
        "task_id": task_id,
        "functional_pass": functional_pass,
        "documentation": {
            "requested": True,
            "requested_version": result.requested_version,
            "status": result.status.value,
            "message": result.message,
            "evidence": evidence,
        },
    }


__all__ = ["capture_documentation_run", "documentation_evidence_id"]
