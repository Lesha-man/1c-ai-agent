from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence

from tools.onec_docs import DocumentationResult, DocumentationSnippet


def _captured_sha256(snippet: DocumentationSnippet) -> str:
    """Bind benchmark provenance to the exact captured text instead of a claimed digest."""

    return hashlib.sha256(snippet.text.encode("utf-8")).hexdigest()


def documentation_evidence_id(snippet: DocumentationSnippet) -> str:
    """Use the same stable content identity while independently binding it to captured text."""

    return f"onec-docs:{_captured_sha256(snippet)[:24]}"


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
        digest = _captured_sha256(snippet)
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
            "evidence": evidence,
        },
    }


__all__ = ["capture_documentation_run", "documentation_evidence_id"]
