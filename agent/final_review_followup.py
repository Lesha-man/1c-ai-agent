from __future__ import annotations

import asyncio
import json
from dataclasses import replace

from tools.model import (
    ModelControls,
    ModelGateway,
    semantic_tool_schemas,
)
from tools.onec import (
    CapabilityName,
    MutationEffect,
    OneCTools,
    OperationControls,
)

from ._planner_tools import execute_follow_up
from ._planner_types import PlannerValidationError
from .final_review import (
    MAX_FINAL_REVIEW_CONTEXT_CHARS,
    FinalReviewCandidate,
    FinalReviewDecision,
    FinalReviewError,
    FinalReviewEvidence,
    FinalReviewEvidenceKind,
    FinalReviewResult,
    build_final_review_request,
    parse_final_review_output,
)
from .final_review_runtime import FinalReviewInvocation, FinalReviewer

_MAX_FOLLOW_UP_CALLS = 2
_MAX_FOLLOW_UP_CHARS = 12_000
_MAX_ONE_FOLLOW_UP_CHARS = 6_000
_READ_ONLY_REVIEW_TOOLS = frozenset(
    {
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
        CapabilityName.INSPECT_METADATA,
    }
)
_FINDING_REPAIR_MARKER = (
    "final_review=final adversarial review found blocking correctness defects"
)


class ReadOnlyFinalReviewer(FinalReviewer):
    """Final reviewer with a tiny repository-owned read-only evidence loop."""

    def __init__(self, model: ModelGateway, tools: OneCTools) -> None:
        super().__init__(model)
        self._tools = tools
        schemas = semantic_tool_schemas(tools.capabilities())
        self._schemas = tuple(
            item
            for item in schemas
            if item.name in _READ_ONLY_REVIEW_TOOLS
            and item.mutation_effect is MutationEffect.READ_ONLY
        )

    async def review(
        self,
        candidate: FinalReviewCandidate,
        *,
        round_number: int,
        controls: ModelControls,
    ) -> FinalReviewInvocation:
        repair_problem = _material_repair_problem(candidate, round_number)
        if repair_problem is not None:
            return FinalReviewInvocation(
                _blocked(candidate, repair_problem),
                False,
            )

        current = candidate
        follow_up_calls = 0
        follow_up_chars = 0
        seen_calls: set[tuple[CapabilityName, str]] = set()
        model_turn_consumed = False

        while True:
            try:
                base_request = build_final_review_request(
                    current,
                    round_number=round_number,
                )
                request = replace(
                    base_request,
                    tools=self._schemas,
                    budget=replace(
                        base_request.budget,
                        max_total_chars=65_536,
                        max_tools=3,
                        max_tool_schema_chars=8_192,
                        max_tool_calls=_MAX_FOLLOW_UP_CALLS,
                    ),
                )
            except (TypeError, ValueError) as exc:
                return FinalReviewInvocation(
                    _blocked(
                        current,
                        f"final review request construction failed: {str(exc)[:800]}",
                    ),
                    model_turn_consumed,
                )

            try:
                turn = await self._model.invoke(request, controls)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                return FinalReviewInvocation(
                    _blocked(
                        current,
                        f"final review model invocation failed: {type(exc).__name__}",
                    ),
                    True,
                )
            model_turn_consumed = True

            if not turn.succeeded:
                detail = "final review model did not return usable structured output"
                if turn.failure is not None:
                    detail += f": {turn.failure.kind.value}: {turn.failure.message}"
                return FinalReviewInvocation(_blocked(current, detail), True)

            if turn.tool_calls:
                if turn.structured_output_json is not None:
                    return FinalReviewInvocation(
                        _blocked(
                            current,
                            "final review model mixed read-only tool calls with a final result",
                        ),
                        True,
                    )
                if not self._schemas:
                    return FinalReviewInvocation(
                        _blocked(current, "final review requested unavailable read-only evidence"),
                        True,
                    )
                if follow_up_calls + len(turn.tool_calls) > _MAX_FOLLOW_UP_CALLS:
                    return FinalReviewInvocation(
                        _blocked(current, "final review read-only follow-up budget exhausted"),
                        True,
                    )

                for call in turn.tool_calls:
                    signature = (call.name, call.arguments_json)
                    if signature in seen_calls:
                        return FinalReviewInvocation(
                            _blocked(current, "final review repeated the same read-only follow-up"),
                            True,
                        )
                    seen_calls.add(signature)
                    remaining = _MAX_FOLLOW_UP_CHARS - follow_up_chars
                    if remaining <= 0:
                        return FinalReviewInvocation(
                            _blocked(current, "final review read-only evidence budget exhausted"),
                            True,
                        )
                    operation_controls = OperationControls(
                        timeout_seconds=controls.timeout_seconds,
                        deadline=controls.deadline,
                    )
                    try:
                        follow_up = await execute_follow_up(
                            self._tools,
                            call,
                            operation_controls,
                            max_chars=min(remaining, _MAX_ONE_FOLLOW_UP_CHARS),
                        )
                    except asyncio.CancelledError:
                        raise
                    except (PlannerValidationError, TypeError, ValueError) as exc:
                        return FinalReviewInvocation(
                            _blocked(
                                current,
                                f"final review read-only follow-up was rejected: {str(exc)[:800]}",
                            ),
                            True,
                        )
                    if follow_up.cancelled:
                        raise asyncio.CancelledError
                    follow_up_calls += 1
                    follow_up_chars += follow_up.chars
                    evidence = FinalReviewEvidence(
                        evidence_id=f"final-review-{follow_up.evidence.segment_id}",
                        kind=(
                            FinalReviewEvidenceKind.METADATA
                            if call.name is CapabilityName.INSPECT_METADATA
                            else FinalReviewEvidenceKind.DISCOVERY
                        ),
                        content=follow_up.evidence.content,
                        provenance=follow_up.evidence.provenance,
                    )
                    try:
                        current = replace(
                            current,
                            evidence=(*current.evidence, evidence),
                        )
                    except (FinalReviewError, ValueError) as exc:
                        return FinalReviewInvocation(
                            _blocked(
                                current,
                                f"final review follow-up exceeded context bounds: {str(exc)[:800]}",
                            ),
                            True,
                        )
                    context_chars = sum(
                        len(item.content) + len(item.provenance)
                        for item in current.evidence
                    )
                    if context_chars > MAX_FINAL_REVIEW_CONTEXT_CHARS:
                        return FinalReviewInvocation(
                            _blocked(current, "final review follow-up exceeded context bounds"),
                            True,
                        )
                continue

            payload = turn.structured_output_json
            if payload is None:
                return FinalReviewInvocation(
                    _blocked(
                        current,
                        "final review model returned neither a final result nor read-only follow-up",
                    ),
                    True,
                )
            try:
                parsed = parse_final_review_output(payload, current)
            except (TypeError, ValueError, KeyError) as exc:
                return FinalReviewInvocation(
                    _blocked(current, f"invalid final review output: {str(exc)[:800]}"),
                    True,
                )
            return FinalReviewInvocation(parsed, model_turn_consumed)


def _material_repair_problem(
    candidate: FinalReviewCandidate,
    round_number: int,
) -> str | None:
    if round_number <= 1:
        return None
    attempt_evidence = next(
        (
            item
            for item in candidate.evidence
            if item.kind is FinalReviewEvidenceKind.ATTEMPT
            and item.evidence_id == "final-review-attempts"
        ),
        None,
    )
    if attempt_evidence is None:
        return "final re-review requires durable attempt history proving a real repair"
    try:
        payload = json.loads(attempt_evidence.content)
        attempts = payload["attempts"]
    except (KeyError, TypeError, json.JSONDecodeError):
        return "final re-review attempt history is malformed"
    if not isinstance(attempts, list) or len(attempts) < 2:
        return "final re-review requires a new attempt after the prior review finding"
    previous = attempts[:-1]
    latest = attempts[-1]
    if not isinstance(latest, dict) or any(not isinstance(item, dict) for item in previous):
        return "final re-review attempt history is malformed"
    if not any(
        _FINDING_REPAIR_MARKER in str(item.get("failure_diagnosis") or "")
        for item in previous
    ):
        return "final re-review is allowed only after an actionable finding caused repair"
    if _FINDING_REPAIR_MARKER in str(latest.get("failure_diagnosis") or ""):
        return "final re-review cannot reuse the same attempt as the prior review finding"
    changed_resources = latest.get("changed_resources")
    if not isinstance(changed_resources, list | tuple) or not changed_resources:
        return "final re-review requires a material repair with changed resources"
    return None


def _blocked(candidate: FinalReviewCandidate, reason: str) -> FinalReviewResult:
    return FinalReviewResult(
        FinalReviewDecision.BLOCKED,
        candidate.fingerprint,
        reason[:2048],
    )


__all__ = ["ReadOnlyFinalReviewer"]
