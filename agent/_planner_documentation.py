from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, cast

from tools.onec import OperationControls
from tools.onec_docs import DocumentationResult, DocumentationSnippet

from ._planner_context import FollowUpEvidence
from ._planner_schema import planner_output_schema
from ._planner_types import PlannerValidationError
from .discovery import documentation_external_context
from .discovery.context_assembly import snippet_id
from .state import EvidenceKind, EvidenceRef

_MAX_QUERY_CHARS = 512
_MAX_LOCATOR_CHARS = 2048
_DOCUMENTATION_DECISION = "documentation"


class DocumentationEvidenceError(RuntimeError):
    pass


class DocumentationDependencyError(DocumentationEvidenceError):
    """Required documentation cannot proceed because runtime/external provenance is unavailable."""


class PlannerDocumentationOperation(StrEnum):
    SEARCH = "search"
    READ = "read"


@dataclass(frozen=True, slots=True)
class PlannerDocumentationRequest:
    operation: PlannerDocumentationOperation
    reason: str
    query: str | None = None
    locator: str | None = None

    def __post_init__(self) -> None:
        reason = self.reason.strip()
        if not reason:
            raise PlannerValidationError("documentation request requires a reason")
        object.__setattr__(self, "reason", reason)
        if self.operation is PlannerDocumentationOperation.SEARCH:
            query = (self.query or "").strip()
            if not query or len(query) > _MAX_QUERY_CHARS:
                raise PlannerValidationError(
                    "documentation search requires one concrete bounded query"
                )
            if self.locator is not None:
                raise PlannerValidationError("documentation search cannot include a locator")
            object.__setattr__(self, "query", query)
            return
        if self.operation is PlannerDocumentationOperation.READ:
            locator = (self.locator or "").strip()
            if not locator or len(locator) > _MAX_LOCATOR_CHARS:
                raise PlannerValidationError(
                    "documentation read requires one bounded previously discovered locator"
                )
            if self.query is not None:
                raise PlannerValidationError("documentation read cannot include a query")
            object.__setattr__(self, "locator", locator)
            return
        raise PlannerValidationError("unsupported documentation operation")


class PlannerDocumentationPort(Protocol):
    async def cached(
        self,
        controls: OperationControls,
    ) -> tuple[DocumentationSnippet, ...]: ...

    async def lookup(
        self,
        request: PlannerDocumentationRequest,
        controls: OperationControls,
    ) -> DocumentationResult: ...


def parse_documentation_request(payload: str) -> PlannerDocumentationRequest | None:
    canonical = planner_output_schema().validate_json(payload, max_chars=262_144)
    root = cast(dict[str, Any], json.loads(canonical))
    if root["decision"] != _DOCUMENTATION_DECISION:
        return None
    if root.get("plan") is not None:
        raise PlannerValidationError("documentation decision cannot include a plan")
    raw = root.get("documentation_request")
    if not isinstance(raw, dict):
        raise PlannerValidationError("documentation decision requires documentation_request")
    try:
        operation = PlannerDocumentationOperation(raw["operation"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PlannerValidationError("invalid documentation request operation") from exc
    query = raw.get("query")
    locator = raw.get("locator")
    if query is not None and not isinstance(query, str):
        raise PlannerValidationError("documentation query must be a string")
    if locator is not None and not isinstance(locator, str):
        raise PlannerValidationError("documentation locator must be a string")
    return PlannerDocumentationRequest(
        operation,
        cast(str, root["reason"]),
        query=query,
        locator=locator,
    )


def documentation_follow_up_evidence(
    snippets: tuple[DocumentationSnippet, ...],
) -> tuple[FollowUpEvidence, ...]:
    result: list[FollowUpEvidence] = []
    seen: set[str] = set()
    for item in snippets:
        external = documentation_external_context(
            item,
            reason="planner-requested exact-version official 1C platform evidence",
        )
        evidence_id = snippet_id(external.provenance, external.text)
        if evidence_id in seen:
            continue
        seen.add(evidence_id)
        content = json.dumps(
            {
                "evidence_id": evidence_id,
                "kind": "official-1c-documentation",
                "source": item.source.value,
                "requested_version": item.requested_version,
                "resolved_version": item.resolved_version,
                "canonical_locator": item.canonical_locator,
                "section": item.section,
                "retrieved_at": item.retrieved_at,
                "content_sha256": item.content_sha256,
                "text": item.text,
                "truncated": item.truncated,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        provenance = (
            f"{external.provenance.origin}@{external.provenance.revision}:"
            f"{external.provenance.path}"
        )
        result.append(
            FollowUpEvidence(
                segment_id=evidence_id,
                content=content,
                provenance=provenance,
                resource_refs=(),
            )
        )
    return tuple(result)


def documentation_state_evidence(
    snippets: tuple[DocumentationSnippet, ...],
    *,
    recorded_at: str,
) -> tuple[EvidenceRef, ...]:
    result: list[EvidenceRef] = []
    seen: set[str] = set()
    for item in snippets:
        external = documentation_external_context(
            item,
            reason="planner-requested exact-version official 1C platform evidence",
        )
        evidence_id = snippet_id(external.provenance, external.text)
        if evidence_id in seen:
            continue
        seen.add(evidence_id)
        summary = json.dumps(
            {
                "source": item.source.value,
                "requested_version": item.requested_version,
                "resolved_version": item.resolved_version,
                "section": item.section,
                "retrieved_at": item.retrieved_at,
                "content_sha256": item.content_sha256,
                "truncated": item.truncated,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        result.append(
            EvidenceRef(
                evidence_id=evidence_id,
                kind=EvidenceKind.IMPLEMENTATION,
                source=f"official-docs:{item.source.value}",
                recorded_at=recorded_at,
                summary=summary,
                artifact_ref=f"{item.canonical_locator}#{item.section}",
            )
        )
    return tuple(result)


__all__ = [
    "DocumentationDependencyError",
    "DocumentationEvidenceError",
    "PlannerDocumentationOperation",
    "PlannerDocumentationPort",
    "PlannerDocumentationRequest",
    "documentation_follow_up_evidence",
    "documentation_state_evidence",
    "parse_documentation_request",
]
