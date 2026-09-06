from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace

from tools.model import ModelControls, ModelGateway
from tools.onec import (
    CapabilityName,
    MutationEffect,
    OneCTools,
    OperationStatus,
    SourcePath,
)

from ._final_review_documentation import DocumentationSupplier, OperationControlsSupplier
from .final_review import (
    FinalReviewCandidate,
    FinalReviewDecision,
    FinalReviewError,
    FinalReviewEvidence,
    FinalReviewEvidenceKind,
)
from .final_review_documentation import DocumentationFinalReviewer
from .final_review_runtime import FinalReviewInvocation

_MAX_AUTO_READ_EVIDENCE_CHARS = 7_000
_DIFF_TRUNCATION_REASONS = frozenset({"diff-context-bound", "workspace-diff-hard-bound"})
_INFRA_BLOCK_PREFIXES = (
    "final review request construction failed",
    "final review model invocation failed",
    "final review model did not return usable structured output",
    "final review model mixed read-only tool calls",
    "final review requested unavailable read-only evidence",
    "final review read-only",
    "final review follow-up",
    "final review model returned neither",
    "invalid final review output",
    "final review documentation seam",
    "final review operation controls",
    "required exact-version official documentation",
    "final re-review",
)


class EvidenceRetryFinalReviewer(DocumentationFinalReviewer):
    """Give one truncated verified candidate an exact read-only evidence retry.

    A model-originated ``blocked`` verdict has no finding/evidence references. When the
    only changed resource is hidden behind a bounded diff, perform one repository-owned
    ``read_text`` and re-review the evidence-enriched candidate. Infrastructure blocks,
    prior follow-ups, non-truncated candidates, failed reads and repeated model blocks
    remain fail-closed.
    """

    def __init__(
        self,
        model: ModelGateway,
        tools: OneCTools,
        *,
        documentation_supplier: DocumentationSupplier,
        operation_controls_supplier: OperationControlsSupplier,
    ) -> None:
        super().__init__(
            model,
            tools,
            documentation_supplier=documentation_supplier,
            operation_controls_supplier=operation_controls_supplier,
        )

    async def review(
        self,
        candidate: FinalReviewCandidate,
        *,
        round_number: int,
        controls: ModelControls,
    ) -> FinalReviewInvocation:
        first = await super().review(
            candidate,
            round_number=round_number,
            controls=controls,
        )
        if not self._should_auto_read(candidate, first):
            return first

        try:
            operation_controls = self._operation_controls_supplier(controls)
            path = SourcePath(candidate.changed_resources[0])
        except (TypeError, ValueError):
            return first

        try:
            read_result = await self._tools.read_text(path, operation_controls)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            return first
        if read_result.status is OperationStatus.CANCELLED:
            raise asyncio.CancelledError
        if not read_result.succeeded or read_result.value is None:
            return first
        snapshot = read_result.value
        if snapshot.path != path:
            return first

        try:
            evidence = _read_evidence(snapshot.path, snapshot.content, snapshot.sha256)
            enriched = replace(candidate, evidence=(*candidate.evidence, evidence))
        except (FinalReviewError, TypeError, ValueError):
            return first

        second = await super().review(
            enriched,
            round_number=round_number,
            controls=controls,
        )
        return FinalReviewInvocation(
            second.result,
            first.model_turn_consumed or second.model_turn_consumed,
        )

    def _should_auto_read(
        self,
        candidate: FinalReviewCandidate,
        invocation: FinalReviewInvocation,
    ) -> bool:
        result = invocation.result
        if (
            result.decision is not FinalReviewDecision.BLOCKED
            or not invocation.model_turn_consumed
            or result.candidate_fingerprint != candidate.fingerprint
            or len(candidate.changed_resources) != 1
            or not candidate.truncated
            or not _DIFF_TRUNCATION_REASONS.intersection(candidate.truncation_reasons)
        ):
            return False
        reason = result.reason.strip().casefold()
        if any(reason.startswith(prefix) for prefix in _INFRA_BLOCK_PREFIXES):
            return False
        capability = self._tools.capabilities().get(CapabilityName.READ_TEXT)
        return (
            capability is not None
            and capability.available
            and capability.mutation_effect is MutationEffect.READ_ONLY
        )


def _read_evidence(path: SourcePath, content: str, sha256: str | None) -> FinalReviewEvidence:
    digest = sha256 or hashlib.sha256(content.encode("utf-8")).hexdigest()
    payload: dict[str, object] = {
        "path": path.value,
        "sha256": digest,
        "content": content,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(encoded) > _MAX_AUTO_READ_EVIDENCE_CHARS:
        excerpt_chars = 2_500
        payload = {
            "path": path.value,
            "sha256": digest,
            "content_truncated": True,
            "content_head": content[:excerpt_chars],
            "content_tail": content[-excerpt_chars:],
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(encoded) > _MAX_AUTO_READ_EVIDENCE_CHARS:
        raise FinalReviewError("automatic final-review read evidence exceeds its bound")
    evidence_id = (
        "final-review-auto-read-"
        + hashlib.sha256(f"{path.value}\0{digest}".encode()).hexdigest()[:20]
    )
    return FinalReviewEvidence(
        evidence_id,
        FinalReviewEvidenceKind.DISCOVERY,
        encoded,
        f"OneCTools.read_text:{path.value}:post-block-evidence",
    )


__all__ = ["EvidenceRetryFinalReviewer"]
