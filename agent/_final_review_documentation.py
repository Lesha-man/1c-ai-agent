from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from dataclasses import replace

from tools.model import (
    ContextSegment,
    JsonProperty,
    JsonSchema,
    JsonType,
    ModelControls,
)
from tools.onec import OperationControls
from tools.onec_docs import DocumentationSnippet

from ._planner_context import FollowUpEvidence
from ._planner_documentation import (
    DocumentationDependencyError,
    DocumentationEvidenceError,
    PlannerDocumentationOperation,
    PlannerDocumentationPort,
    PlannerDocumentationRequest,
    documentation_follow_up_evidence,
)
from ._planner_types import PlannerValidationError
from .final_review import (
    FINAL_REVIEW_OUTPUT_SCHEMA,
    MAX_FINAL_REVIEW_CONTEXT_CHARS,
    MAX_FINAL_REVIEW_EVIDENCE,
    FinalReviewCandidate,
    FinalReviewDecision,
    FinalReviewError,
    FinalReviewEvidence,
    FinalReviewEvidenceKind,
    final_review_output_schema,
)

MAX_REVIEW_FOLLOW_UP_CALLS = 2
MAX_REVIEW_FOLLOW_UP_CHARS = 12_000
MAX_ONE_REVIEW_FOLLOW_UP_CHARS = 6_000
_MAX_DOCUMENTATION_SNIPPETS = 8
DOCUMENTATION_DECISION = "documentation"
DOCUMENTATION_POLICY = """
Exact-version official 1C documentation is available through a separate bounded read-only evidence channel. If a correctness decision materially depends on 1C platform/API semantics that are not established by the visible evidence, return decision=documentation with empty findings and one concrete documentation_request instead of guessing from model memory. Use operation=search with one bounded semantic query first; use operation=read only for a canonical locator already visible in accepted documentation evidence. Before returning decision=blocked solely because visible evidence is insufficient, use an available bounded read-only source/metadata tool or documentation_request that can resolve the concrete uncertainty. Return blocked for evidence insufficiency only when no relevant bounded follow-up is available, a required follow-up fails or is rejected, the follow-up budget is exhausted, or the added evidence still leaves a safe decision impossible. Do not stop early while a relevant bounded evidence request remains available. A documentation request is not a final verdict and cannot expand mutation scope or authorize a change.
""".strip()

_DOCUMENTATION_REQUEST_SCHEMA = JsonSchema(
    JsonType.OBJECT,
    properties=(
        JsonProperty(
            "operation",
            JsonSchema(
                JsonType.STRING,
                enum_values=tuple(item.value for item in PlannerDocumentationOperation),
                max_length=16,
            ),
        ),
        JsonProperty("query", JsonSchema(JsonType.STRING, max_length=512), required=False),
        JsonProperty(
            "locator",
            JsonSchema(JsonType.STRING, max_length=2048),
            required=False,
        ),
    ),
    max_properties=3,
)
FINAL_REVIEW_DOCUMENTATION_OUTPUT_SCHEMA = JsonSchema(
    JsonType.OBJECT,
    properties=tuple(
        JsonProperty(
            item.name,
            (
                JsonSchema(
                    JsonType.STRING,
                    enum_values=(
                        *(decision.value for decision in FinalReviewDecision),
                        DOCUMENTATION_DECISION,
                    ),
                    max_length=16,
                )
                if item.name == "decision"
                else item.schema
            ),
            required=item.required,
        )
        for item in FINAL_REVIEW_OUTPUT_SCHEMA.properties
    )
    + (
        JsonProperty(
            "documentation_request",
            _DOCUMENTATION_REQUEST_SCHEMA,
            required=False,
        ),
    ),
    max_properties=5,
)


def final_review_documentation_output_schema(
    candidate: FinalReviewCandidate,
    *,
    allow_blocked: bool = True,
) -> JsonSchema:
    base = final_review_output_schema(candidate, allow_blocked=allow_blocked)
    return JsonSchema(
        JsonType.OBJECT,
        properties=tuple(
            JsonProperty(
                item.name,
                (
                    JsonSchema(
                        JsonType.STRING,
                        enum_values=(
                            *(
                                value
                                for value in item.schema.enum_values
                                if isinstance(value, str)
                            ),
                            DOCUMENTATION_DECISION,
                        ),
                        max_length=16,
                    )
                    if item.name == "decision"
                    else item.schema
                ),
                required=item.required,
            )
            for item in base.properties
        )
        + (
            JsonProperty(
                "documentation_request",
                _DOCUMENTATION_REQUEST_SCHEMA,
                required=False,
            ),
        ),
        max_properties=5,
    )


DocumentationSupplier = Callable[[], PlannerDocumentationPort | None]
OperationControlsSupplier = Callable[[ModelControls], OperationControls]


def review_segments(
    segments: tuple[ContextSegment, ...],
) -> tuple[ContextSegment, ...]:
    updated: list[ContextSegment] = []
    for item in segments:
        if item.segment_id == "final-review-policy":
            updated.append(replace(item, content=f"{item.content}\n{DOCUMENTATION_POLICY}"))
        else:
            updated.append(item)
    return tuple(updated)


def parse_documentation_request(
    payload: str,
    candidate: FinalReviewCandidate,
) -> PlannerDocumentationRequest | None:
    canonical = FINAL_REVIEW_DOCUMENTATION_OUTPUT_SCHEMA.validate_json(
        payload,
        max_chars=16_000,
    )
    raw = json.loads(canonical)
    if not isinstance(raw, dict):
        raise FinalReviewError("final-review output must be an object")
    fingerprint = raw["candidate_fingerprint"]
    if not isinstance(fingerprint, str) or fingerprint != candidate.fingerprint:
        raise FinalReviewError("final-review output belongs to a stale or different candidate")
    decision = raw["decision"]
    if decision != DOCUMENTATION_DECISION:
        if "documentation_request" in raw:
            raise FinalReviewError("final-review verdict cannot include documentation_request")
        return None
    if raw["findings"]:
        raise FinalReviewError("documentation request cannot include review findings")
    request = raw.get("documentation_request")
    if not isinstance(request, dict):
        raise PlannerValidationError("documentation decision requires documentation_request")
    try:
        operation = PlannerDocumentationOperation(request["operation"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PlannerValidationError("invalid documentation request operation") from exc
    query = request.get("query")
    locator = request.get("locator")
    if query is not None and not isinstance(query, str):
        raise PlannerValidationError("documentation query must be a string")
    if locator is not None and not isinstance(locator, str):
        raise PlannerValidationError("documentation locator must be a string")
    reason = raw["reason"]
    if not isinstance(reason, str):
        raise PlannerValidationError("documentation request reason must be a string")
    return PlannerDocumentationRequest(
        operation,
        reason,
        query=query,
        locator=locator,
    )


async def restore_documentation_evidence(
    candidate: FinalReviewCandidate,
    documentation: PlannerDocumentationPort,
    controls: OperationControls,
) -> tuple[FinalReviewCandidate, int, str | None]:
    required_ids = _durable_documentation_ids(candidate)
    try:
        cached = await documentation.cached(controls)
    except asyncio.CancelledError:
        raise
    except DocumentationDependencyError as exc:
        return (
            candidate,
            0,
            (
                "cannot restore exact-version official documentation for final review: "
                f"{str(exc)[:800]}"
            ),
        )
    except DocumentationEvidenceError as exc:
        return (
            candidate,
            0,
            (
                "persisted official documentation evidence is invalid for final review: "
                f"{str(exc)[:800]}"
            ),
        )
    if not cached:
        if required_ids:
            return (
                candidate,
                0,
                "final review cannot restore previously accepted official documentation evidence",
            )
        return candidate, 0, None
    available = {item.segment_id: item for item in documentation_follow_up_evidence(cached)}
    missing = sorted(required_ids - set(available))
    if missing:
        return (
            candidate,
            0,
            "final review cannot restore previously accepted official documentation evidence: "
            + ", ".join(missing[:3]),
        )
    ordered_ids = [*sorted(required_ids)]
    ordered_ids.extend(item for item in sorted(available) if item not in required_ids)
    selected = tuple(available[item] for item in ordered_ids)
    return append_follow_up_documentation(
        candidate,
        selected,
        max_chars=MAX_REVIEW_FOLLOW_UP_CHARS,
        require_new=False,
    )


def append_documentation_evidence(
    candidate: FinalReviewCandidate,
    snippets: tuple[DocumentationSnippet, ...],
    *,
    max_chars: int,
) -> tuple[FinalReviewCandidate, int, str | None]:
    try:
        evidence = documentation_follow_up_evidence(snippets)
    except (TypeError, ValueError) as exc:
        return candidate, 0, f"official documentation evidence is malformed: {str(exc)[:800]}"
    return append_follow_up_documentation(candidate, evidence, max_chars=max_chars)


def append_follow_up_documentation(
    candidate: FinalReviewCandidate,
    evidence: tuple[FollowUpEvidence, ...],
    *,
    max_chars: int,
    require_new: bool = True,
) -> tuple[FinalReviewCandidate, int, str | None]:
    if max_chars <= 0:
        if require_new:
            return candidate, 0, "final review official-documentation evidence budget exhausted"
        return _mark_documentation_truncated(candidate), 0, None
    existing_ids = {item.evidence_id for item in candidate.evidence}
    additions: list[FinalReviewEvidence] = []
    added_chars = 0
    truncated = candidate.truncated
    truncation_reasons = list(candidate.truncation_reasons)
    clipped_count = False
    evidence_slots = min(
        _MAX_DOCUMENTATION_SNIPPETS,
        MAX_FINAL_REVIEW_EVIDENCE - len(candidate.evidence),
    )
    context_room = MAX_FINAL_REVIEW_CONTEXT_CHARS - context_chars(candidate)
    effective_max_chars = min(max_chars, max(0, context_room))
    for item in evidence:
        if len(additions) >= evidence_slots:
            clipped_count = True
            break
        evidence_id = item.segment_id
        if evidence_id in existing_ids:
            continue
        remaining = effective_max_chars - added_chars - len(item.provenance)
        if remaining <= 256:
            clipped_count = True
            break
        bounded, clipped = _bounded_text(
            item.content,
            min(remaining, MAX_ONE_REVIEW_FOLLOW_UP_CHARS),
        )
        if clipped:
            truncated = True
            _append_reason(truncation_reasons, "documentation-evidence-char-bound")
        additions.append(
            FinalReviewEvidence(
                evidence_id=evidence_id,
                kind=FinalReviewEvidenceKind.DOCUMENTATION,
                content=bounded,
                provenance=item.provenance,
            )
        )
        existing_ids.add(evidence_id)
        added_chars += len(bounded) + len(item.provenance)
    if clipped_count:
        truncated = True
        _append_reason(truncation_reasons, "documentation-evidence-count-bound")
    if not additions:
        if require_new:
            return (
                candidate,
                0,
                "official documentation lookup produced no new bounded review evidence",
            )
        if clipped_count:
            return _mark_documentation_truncated(candidate), 0, None
        return candidate, 0, None
    try:
        updated = replace(
            candidate,
            evidence=(*candidate.evidence, *additions),
            truncated=truncated,
            truncation_reasons=tuple(truncation_reasons),
        )
    except (FinalReviewError, ValueError) as exc:
        return (
            candidate,
            0,
            f"final review official-documentation context exceeds bounds: {str(exc)[:800]}",
        )
    return updated, added_chars, None


def documentation_signature(request: PlannerDocumentationRequest) -> tuple[str, str]:
    payload = {
        "operation": request.operation.value,
        "query": request.query,
        "locator": request.locator,
    }
    return "documentation", json.dumps(payload, sort_keys=True, separators=(",", ":"))


def context_chars(candidate: FinalReviewCandidate) -> int:
    return sum(len(item.content) + len(item.provenance) for item in candidate.evidence)


def _durable_documentation_ids(candidate: FinalReviewCandidate) -> set[str]:
    prefix = "durable_evidence_id="
    result: set[str] = set()
    for item in candidate.evidence:
        if item.kind is not FinalReviewEvidenceKind.DOCUMENTATION:
            continue
        if not item.content.startswith(prefix):
            continue
        head, separator, _ = item.content.partition(";")
        if not separator:
            continue
        evidence_id = head[len(prefix) :].strip()
        if evidence_id:
            result.add(evidence_id)
    return result


def _bounded_text(content: str, max_chars: int) -> tuple[str, bool]:
    if len(content) <= max_chars:
        return content, False
    digest = hashlib.sha256(content.encode()).hexdigest()
    prefix_budget = max_chars
    while prefix_budget >= 0:
        bounded = json.dumps(
            {
                "truncated": True,
                "sha256": digest,
                "prefix": content[:prefix_budget],
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        if len(bounded) <= max_chars:
            return bounded, True
        prefix_budget -= max(1, len(bounded) - max_chars)
    raise FinalReviewError("final review cannot encode bounded documentation evidence")


def _mark_documentation_truncated(candidate: FinalReviewCandidate) -> FinalReviewCandidate:
    reasons = list(candidate.truncation_reasons)
    _append_reason(reasons, "documentation-evidence-count-bound")
    return replace(candidate, truncated=True, truncation_reasons=tuple(reasons))


def _append_reason(reasons: list[str], reason: str) -> None:
    if reason not in reasons:
        reasons.append(reason)


__all__ = [
    "DOCUMENTATION_DECISION",
    "DOCUMENTATION_POLICY",
    "FINAL_REVIEW_DOCUMENTATION_OUTPUT_SCHEMA",
    "MAX_ONE_REVIEW_FOLLOW_UP_CHARS",
    "MAX_REVIEW_FOLLOW_UP_CALLS",
    "MAX_REVIEW_FOLLOW_UP_CHARS",
    "DocumentationSupplier",
    "OperationControlsSupplier",
    "append_documentation_evidence",
    "context_chars",
    "documentation_signature",
    "final_review_documentation_output_schema",
    "parse_documentation_request",
    "restore_documentation_evidence",
    "review_segments",
]
