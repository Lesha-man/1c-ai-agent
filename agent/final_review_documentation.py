from __future__ import annotations

import asyncio
from dataclasses import replace

from tools.model import ModelControls, ModelGateway
from tools.onec import (
    CapabilityName,
    MutationEffect,
    OneCTools,
    OperationControls,
)
from tools.onec_docs import DocumentationStatus
from tools.onec_standards import (
    OfficialStandardsProvider,
    StandardsBudget,
    StandardsSearchRequest,
    StandardsStatus,
)

from ._final_review_documentation import (
    FINAL_REVIEW_DOCUMENTATION_OUTPUT_SCHEMA,
    final_review_documentation_output_schema,
    MAX_ONE_REVIEW_FOLLOW_UP_CHARS,
    MAX_REVIEW_FOLLOW_UP_CALLS,
    MAX_REVIEW_FOLLOW_UP_CHARS,
    DocumentationSupplier,
    OperationControlsSupplier,
    append_documentation_evidence,
    context_chars,
    documentation_signature,
    parse_documentation_request,
    restore_documentation_evidence,
    review_segments,
)
from ._planner_documentation import (
    DocumentationDependencyError,
    DocumentationEvidenceError,
)
from ._planner_tools import execute_follow_up
from ._planner_types import PlannerValidationError
from .final_review import (
    MAX_FINAL_REVIEW_CONTEXT_CHARS,
    MAX_FINAL_REVIEW_EVIDENCE,
    FinalReviewCandidate,
    FinalReviewError,
    FinalReviewEvidence,
    FinalReviewEvidenceKind,
    FinalReviewResult,
    build_final_review_request,
    parse_final_review_output,
)
from .final_review_followup import (
    ReadOnlyFinalReviewer,
    _blocked,
    _material_repair_problem,
)
from .final_review_runtime import FinalReviewInvocation
from .knowledge_context import (
    KnowledgeBudget,
    KnowledgeKind,
    KnowledgeLookupMode,
    KnowledgeSelection,
    KnowledgeStage,
    KnowledgeTelemetry,
    select_knowledge,
)
from .knowledge_standards import standards_knowledge_candidates

_MAX_REVIEW_STANDARDS_CHARS = 4_096
_MAX_REVIEW_STANDARDS_ITEMS = 3
_MAX_REVIEW_STANDARD_ITEM_CHARS = 2_048

_READ_ONLY_REVIEW_TOOLS = frozenset(
    {
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
        CapabilityName.INSPECT_METADATA,
    }
)


def _default_operation_controls(controls: ModelControls) -> OperationControls:
    return OperationControls(
        timeout_seconds=controls.timeout_seconds,
        deadline=controls.deadline,
    )


class DocumentationFinalReviewer(ReadOnlyFinalReviewer):
    """Final reviewer with source/metadata and exact-version documentation follow-ups."""

    def __init__(
        self,
        model: ModelGateway,
        tools: OneCTools,
        *,
        documentation_supplier: DocumentationSupplier,
        standards_provider: OfficialStandardsProvider | None = None,
        knowledge_telemetry: KnowledgeTelemetry | None = None,
        operation_controls_supplier: OperationControlsSupplier = _default_operation_controls,
    ) -> None:
        super().__init__(model, tools)
        self._documentation_supplier = documentation_supplier
        self._standards_provider = standards_provider
        self._knowledge_telemetry = knowledge_telemetry
        self._operation_controls_supplier = operation_controls_supplier

    async def review(
        self,
        candidate: FinalReviewCandidate,
        *,
        round_number: int,
        controls: ModelControls,
    ) -> FinalReviewInvocation:
        candidate = await _with_review_standards(
            candidate,
            self._standards_provider,
            self._knowledge_telemetry,
        )
        try:
            documentation = self._documentation_supplier()
        except Exception as exc:  # noqa: BLE001
            return FinalReviewInvocation(
                _blocked(
                    candidate,
                    f"final review documentation seam failed: {type(exc).__name__}",
                ),
                False,
            )
        if documentation is None:
            invocation = await super().review(
                candidate,
                round_number=round_number,
                controls=controls,
            )
            _record_review_citations(
                self._knowledge_telemetry,
                invocation.result,
            )
            return invocation
        if not callable(getattr(documentation, "cached", None)) or not callable(
            getattr(documentation, "lookup", None)
        ):
            return FinalReviewInvocation(
                _blocked(candidate, "final review documentation seam is invalid"),
                False,
            )

        repair_problem = _material_repair_problem(candidate, round_number)
        if repair_problem is not None:
            return FinalReviewInvocation(
                _blocked(candidate, repair_problem),
                False,
            )
        try:
            operation_controls = self._operation_controls_supplier(controls)
        except (TypeError, ValueError) as exc:
            return FinalReviewInvocation(
                _blocked(
                    candidate,
                    f"final review operation controls are invalid: {str(exc)[:800]}",
                ),
                False,
            )

        current, follow_up_chars, restore_problem = await restore_documentation_evidence(
            candidate,
            documentation,
            operation_controls,
        )
        if restore_problem is not None:
            return FinalReviewInvocation(
                _blocked(current, restore_problem),
                False,
            )

        follow_up_calls = 0
        seen_calls: set[tuple[str, str]] = set()
        model_turn_consumed = False
        schemas = tuple(
            item
            for item in self._schemas
            if item.name in _READ_ONLY_REVIEW_TOOLS
            and item.mutation_effect is MutationEffect.READ_ONLY
        )

        while True:
            try:
                base_request = build_final_review_request(
                    current,
                    round_number=round_number,
                )
                request = replace(
                    base_request,
                    segments=review_segments(base_request.segments),
                    tools=schemas,
                    output_schema=final_review_documentation_output_schema(
                        current,
                        allow_blocked=current.truncated or follow_up_calls > 0,
                    ),
                    budget=replace(
                        base_request.budget,
                        max_total_chars=65_536,
                        max_tools=3,
                        max_tool_schema_chars=8_192,
                        max_tool_calls=MAX_REVIEW_FOLLOW_UP_CALLS,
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
                if not schemas:
                    return FinalReviewInvocation(
                        _blocked(current, "final review requested unavailable read-only evidence"),
                        True,
                    )
                if follow_up_calls + len(turn.tool_calls) > MAX_REVIEW_FOLLOW_UP_CALLS:
                    return FinalReviewInvocation(
                        _blocked(current, "final review read-only follow-up budget exhausted"),
                        True,
                    )

                for call in turn.tool_calls:
                    signature = (call.name.value, call.arguments_json)
                    if signature in seen_calls:
                        return FinalReviewInvocation(
                            _blocked(current, "final review repeated the same read-only follow-up"),
                            True,
                        )
                    seen_calls.add(signature)
                    remaining = MAX_REVIEW_FOLLOW_UP_CHARS - follow_up_chars
                    if remaining <= 0:
                        return FinalReviewInvocation(
                            _blocked(current, "final review read-only evidence budget exhausted"),
                            True,
                        )
                    try:
                        follow_up = await execute_follow_up(
                            self._tools,
                            call,
                            operation_controls,
                            max_chars=min(remaining, MAX_ONE_REVIEW_FOLLOW_UP_CHARS),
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
                    if context_chars(current) > MAX_FINAL_REVIEW_CONTEXT_CHARS:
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
                documentation_request = parse_documentation_request(payload, current)
            except (
                PlannerValidationError,
                FinalReviewError,
                TypeError,
                ValueError,
                KeyError,
            ) as exc:
                return FinalReviewInvocation(
                    _blocked(current, f"invalid final review output: {str(exc)[:800]}"),
                    True,
                )
            if documentation_request is not None:
                if follow_up_calls >= MAX_REVIEW_FOLLOW_UP_CALLS:
                    return FinalReviewInvocation(
                        _blocked(current, "final review read-only follow-up budget exhausted"),
                        True,
                    )
                signature = documentation_signature(documentation_request)
                if signature in seen_calls:
                    return FinalReviewInvocation(
                        _blocked(current, "final review repeated the same documentation follow-up"),
                        True,
                    )
                seen_calls.add(signature)
                remaining = MAX_REVIEW_FOLLOW_UP_CHARS - follow_up_chars
                if remaining <= 0:
                    return FinalReviewInvocation(
                        _blocked(current, "final review read-only evidence budget exhausted"),
                        True,
                    )
                try:
                    result = await documentation.lookup(
                        documentation_request,
                        operation_controls,
                    )
                except asyncio.CancelledError:
                    raise
                except DocumentationDependencyError as exc:
                    return FinalReviewInvocation(
                        _blocked(
                            current,
                            "required exact-version official documentation dependency is unavailable: "
                            f"{str(exc)[:800]}",
                        ),
                        True,
                    )
                except DocumentationEvidenceError as exc:
                    return FinalReviewInvocation(
                        _blocked(
                            current,
                            f"required exact-version official documentation is invalid: {str(exc)[:800]}",
                        ),
                        True,
                    )
                follow_up_calls += 1
                if result.status is not DocumentationStatus.SUCCEEDED:
                    detail = result.message or result.status.value
                    return FinalReviewInvocation(
                        _blocked(
                            current,
                            "required exact-version official documentation lookup failed: "
                            f"{result.status.value}: {detail[:800]}",
                        ),
                        True,
                    )
                current, added_chars, append_problem = append_documentation_evidence(
                    current,
                    result.snippets,
                    max_chars=remaining,
                )
                if append_problem is not None:
                    return FinalReviewInvocation(
                        _blocked(current, append_problem),
                        True,
                    )
                follow_up_chars += added_chars
                continue

            try:
                parsed = parse_final_review_output(payload, current)
            except (TypeError, ValueError, KeyError) as exc:
                return FinalReviewInvocation(
                    _blocked(current, f"invalid final review output: {str(exc)[:800]}"),
                    True,
                )
            _record_review_citations(self._knowledge_telemetry, parsed)
            return FinalReviewInvocation(parsed, model_turn_consumed)


def _record_review_citations(
    telemetry: KnowledgeTelemetry | None,
    result: FinalReviewResult,
) -> None:
    if telemetry is None:
        return
    cited = tuple(
        dict.fromkeys(
            evidence_id for finding in result.findings for evidence_id in finding.evidence_ids
        )
    )
    if cited:
        telemetry.record_citations(cited)


async def _with_review_standards(
    candidate: FinalReviewCandidate,
    provider: OfficialStandardsProvider | None,
    telemetry: KnowledgeTelemetry | None,
) -> FinalReviewCandidate:
    if provider is None:
        return candidate
    remaining_items = MAX_FINAL_REVIEW_EVIDENCE - len(candidate.evidence)
    remaining_chars = MAX_FINAL_REVIEW_CONTEXT_CHARS - context_chars(candidate)
    max_chars = min(_MAX_REVIEW_STANDARDS_CHARS, remaining_chars)
    if remaining_items <= 0 or max_chars < 256:
        return candidate

    try:
        result = await provider.search(
            StandardsSearchRequest(
                _review_standards_query(candidate),
                StandardsBudget(
                    result_limit=min(_MAX_REVIEW_STANDARDS_ITEMS, remaining_items),
                    max_context_bytes=max_chars,
                ),
            )
        )
    except asyncio.CancelledError:
        raise
    except (RuntimeError, TypeError, ValueError):
        if telemetry is not None:
            telemetry.record_selection(
                stage=KnowledgeStage.REVIEW,
                lookup_mode=KnowledgeLookupMode.AUTOMATIC,
                outcome="error",
                searched={KnowledgeKind.OFFICIAL_STANDARD: 0},
                selection=_empty_review_selection(),
            )
        return candidate
    if result.status is not StandardsStatus.SUCCEEDED or not result.snippets:
        if telemetry is not None:
            telemetry.record_selection(
                stage=KnowledgeStage.REVIEW,
                lookup_mode=KnowledgeLookupMode.AUTOMATIC,
                outcome=result.status.value,
                searched={KnowledgeKind.OFFICIAL_STANDARD: len(result.snippets)},
                selection=_empty_review_selection(),
            )
        return candidate

    review_query = _review_standards_query(candidate)
    selection = select_knowledge(
        standards_knowledge_candidates(
            result.snippets,
            relevance_terms=tuple(review_query.replace("|", " ").split()[:24]),
        ),
        stage=KnowledgeStage.REVIEW,
        budget=KnowledgeBudget(
            max_chars=max_chars,
            max_estimated_tokens=max(1, max_chars // 4),
            max_items=min(_MAX_REVIEW_STANDARDS_ITEMS, remaining_items),
            max_item_chars=min(_MAX_REVIEW_STANDARD_ITEM_CHARS, max_chars),
        ),
        already_visible_evidence_ids=frozenset(item.evidence_id for item in candidate.evidence),
    )
    evidence = tuple(
        FinalReviewEvidence(
            item.evidence_id,
            FinalReviewEvidenceKind.STANDARDS,
            item.context_content,
            (f"official-v8std:{item.source}#{item.section};sha256={item.content_sha256}"),
        )
        for item in selection.evidence
    )
    if not evidence:
        if telemetry is not None:
            telemetry.record_selection(
                stage=KnowledgeStage.REVIEW,
                lookup_mode=KnowledgeLookupMode.AUTOMATIC,
                outcome=result.status.value,
                searched={KnowledgeKind.OFFICIAL_STANDARD: len(result.snippets)},
                selection=selection,
            )
        return candidate
    try:
        augmented = replace(candidate, evidence=(*candidate.evidence, *evidence))
    except (FinalReviewError, ValueError):
        if telemetry is not None:
            telemetry.record_selection(
                stage=KnowledgeStage.REVIEW,
                lookup_mode=KnowledgeLookupMode.AUTOMATIC,
                outcome="candidate-budget-rejected",
                searched={KnowledgeKind.OFFICIAL_STANDARD: len(result.snippets)},
                selection=_empty_review_selection(),
            )
        return candidate
    if context_chars(augmented) > MAX_FINAL_REVIEW_CONTEXT_CHARS:
        if telemetry is not None:
            telemetry.record_selection(
                stage=KnowledgeStage.REVIEW,
                lookup_mode=KnowledgeLookupMode.AUTOMATIC,
                outcome="candidate-budget-rejected",
                searched={KnowledgeKind.OFFICIAL_STANDARD: len(result.snippets)},
                selection=_empty_review_selection(),
            )
        return candidate
    if telemetry is not None:
        telemetry.record_selection(
            stage=KnowledgeStage.REVIEW,
            lookup_mode=KnowledgeLookupMode.AUTOMATIC,
            outcome=result.status.value,
            searched={KnowledgeKind.OFFICIAL_STANDARD: len(result.snippets)},
            selection=selection,
        )
    return augmented


def _review_standards_query(candidate: FinalReviewCandidate) -> str:
    diff = next(
        (item.content for item in candidate.evidence if item.kind is FinalReviewEvidenceKind.DIFF),
        "",
    )
    pieces = (
        "1C development standards adversarial final review",
        candidate.goal,
        " ".join(candidate.changed_resources[:8]),
        diff[:256],
    )
    return " | ".join(" ".join(item.split()) for item in pieces if item)[:512]


def _empty_review_selection() -> KnowledgeSelection:
    return KnowledgeSelection((), 0, 0, 0, 0, (), False)


__all__ = ["DocumentationFinalReviewer"]
