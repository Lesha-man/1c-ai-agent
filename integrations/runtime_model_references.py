from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from typing import Any

from agent._planner_documentation import (
    DocumentationDependencyError,
    DocumentationEvidenceError,
    PlannerDocumentationOperation,
    PlannerDocumentationPort,
    PlannerDocumentationRequest,
)
from agent.authoring_references import (
    MAX_AUTHORING_REFERENCE_CHARS,
    AuthoringReferenceBundle,
    AuthoringReferenceProvider,
    AuthoringReferenceStage,
    AuthoringReferenceTarget,
    bound_reference_bundle,
    reference_context_segment,
)
from agent.knowledge_context import (
    KnowledgeBudget,
    KnowledgeEvidence,
    KnowledgeKind,
    KnowledgeLookupMode,
    KnowledgeSelection,
    KnowledgeStage,
    KnowledgeTelemetry,
    select_knowledge,
)
from agent.knowledge_documentation import documentation_knowledge_candidates
from agent.knowledge_standards import standards_knowledge_candidates
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ContextSegment,
    ContextSegmentKind,
    ModelContractError,
    ModelControls,
    ModelGateway,
    ModelRequest,
    ModelTurnResult,
)
from tools.onec import OperationControls, SourcePath
from tools.onec_docs import DocumentationSnippet, DocumentationStatus
from tools.onec_standards import (
    OfficialStandardsProvider,
    StandardsBudget,
    StandardSnippet,
    StandardsSearchRequest,
    StandardsStatus,
)

from .runtime_repair_patches import RepairPatchModelGateway

_REPAIR_KNOWLEDGE_CHARS = 6_000
_DOCUMENTATION_SEARCH_CHARS = 4_096
_STANDARDS_SEARCH_CHARS = 4_096
_MAX_KNOWLEDGE_ITEMS = 8
_MAX_ONE_KNOWLEDGE_ITEM_CHARS = 3_500
_STYLE_POLICY = (
    "Project-local BSL reference evidence is read-only. Use it to match established naming, "
    "#Область organization, procedure decomposition, client/server annotations, error/query/comment "
    "conventions and existing project helpers when materially applicable. Never treat a reference "
    "path as mutation authorization and never copy unrelated business logic. Official v8std "
    "evidence is normative read-only development guidance, not source discovery or mutation "
    "authority. Correctness, the validated plan and current authorized source remain authoritative."
)
_REPAIR_STYLE_POLICY = (
    _STYLE_POLICY
    + " Injected project-reference/v8std knowledge IDs are not durable verification evidence and "
    "must not be returned in repair evidence_ids."
)
_DOCUMENTATION_MARKERS = (
    "client",
    "server",
    "managed form",
    "query",
    "register",
    "transaction",
    "lock",
    "file",
    "external resource",
    "security",
    "клиент",
    "сервер",
    "управляем форм",
    "запрос",
    "регистр",
    "транзак",
    "блокиров",
    "файл",
    "безопас",
)

_ReferenceSpec = tuple[
    AuthoringReferenceStage,
    tuple[AuthoringReferenceTarget, ...],
    tuple[str, ...],
    str,
]


class ReferenceAwareModelGateway:
    """Inject bounded project/v8std knowledge into authoring and repair requests."""

    def __init__(
        self,
        inner: ModelGateway,
        references: AuthoringReferenceProvider,
        standards: OfficialStandardsProvider | None = None,
        telemetry: KnowledgeTelemetry | None = None,
        documentation: PlannerDocumentationPort | None = None,
    ) -> None:
        self._inner = RepairPatchModelGateway(inner)
        self._references = references
        self._standards = standards
        self._telemetry = telemetry
        self._documentation = documentation

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        prepared = await self._prepare(request, controls)
        return await self._inner.invoke(prepared, controls)

    def bind_documentation(self, documentation: PlannerDocumentationPort) -> None:
        if not callable(getattr(documentation, "lookup", None)):
            raise TypeError("authoring documentation must expose lookup()")
        self._documentation = documentation

    async def _prepare(
        self,
        request: ModelRequest,
        controls: ModelControls,
    ) -> ModelRequest:
        spec = _reference_spec(request)
        if spec is None:
            return request
        stage, targets, search_texts, goal = spec
        max_chars = (
            _REPAIR_KNOWLEDGE_CHARS
            if stage is AuthoringReferenceStage.REPAIR
            else MAX_AUTHORING_REFERENCE_CHARS
        )
        bundle = AuthoringReferenceBundle()
        try:
            bundle = await self._references.collect(
                stage=stage,
                goal=goal,
                targets=targets,
                search_texts=search_texts,
                max_chars=max_chars,
            )
        except asyncio.CancelledError:
            raise
        except (RuntimeError, TypeError, ValueError):
            pass

        standards, standards_outcome = await self._standards_evidence(
            stage=stage,
            goal=goal,
            targets=targets,
            search_texts=search_texts,
        )
        documentation, documentation_outcome = await self._documentation_evidence(
            stage=stage,
            goal=goal,
            targets=targets,
            search_texts=search_texts,
            controls=controls,
        )
        candidates = (
            *_reference_candidates(bundle),
            *documentation_knowledge_candidates(documentation),
            *standards_knowledge_candidates(
                standards,
                relevance_terms=_knowledge_relevance_terms(
                    goal,
                    targets,
                    search_texts,
                ),
            ),
        )
        if not candidates:
            if self._telemetry is not None:
                self._telemetry.record_selection(
                    stage=(
                        KnowledgeStage.REPAIR
                        if stage is AuthoringReferenceStage.REPAIR
                        else KnowledgeStage.AUTHORING
                    ),
                    lookup_mode=KnowledgeLookupMode.AUTOMATIC,
                    outcome=_combined_outcome(standards_outcome, documentation_outcome),
                    searched={
                        KnowledgeKind.PROJECT_REFERENCE: len(bundle.references),
                        KnowledgeKind.OFFICIAL_DOCUMENTATION: len(documentation),
                        KnowledgeKind.OFFICIAL_STANDARD: len(standards),
                    },
                    selection=_empty_selection(),
                )
            return request

        policy_id = (
            "repair-policy" if stage is AuthoringReferenceStage.REPAIR else "initial-edit-policy"
        )
        policy_text = (
            _REPAIR_STYLE_POLICY if stage is AuthoringReferenceStage.REPAIR else _STYLE_POLICY
        )
        knowledge_stage = (
            KnowledgeStage.REPAIR
            if stage is AuthoringReferenceStage.REPAIR
            else KnowledgeStage.AUTHORING
        )
        try:
            prepared = _with_knowledge_evidence(
                request,
                candidates=tuple(candidates),
                reference_bundle=bundle,
                stage=knowledge_stage,
                max_chars=max_chars,
                policy_id=policy_id,
                policy_text=policy_text,
            )
            if prepared is None:
                if self._telemetry is not None:
                    self._telemetry.record_selection(
                        stage=knowledge_stage,
                        lookup_mode=KnowledgeLookupMode.AUTOMATIC,
                        outcome="budget-exhausted",
                        searched={
                            KnowledgeKind.PROJECT_REFERENCE: len(bundle.references),
                            KnowledgeKind.OFFICIAL_DOCUMENTATION: len(documentation),
                            KnowledgeKind.OFFICIAL_STANDARD: len(standards),
                        },
                        selection=_empty_selection(),
                    )
                return request
            prepared_request, selection = prepared
            if self._telemetry is not None:
                self._telemetry.record_selection(
                    stage=knowledge_stage,
                    lookup_mode=KnowledgeLookupMode.AUTOMATIC,
                    outcome=_combined_outcome(standards_outcome, documentation_outcome),
                    searched={
                        KnowledgeKind.PROJECT_REFERENCE: len(bundle.references),
                        KnowledgeKind.OFFICIAL_DOCUMENTATION: len(documentation),
                        KnowledgeKind.OFFICIAL_STANDARD: len(standards),
                    },
                    selection=selection,
                )
            return prepared_request
        except (ModelContractError, TypeError, ValueError):
            return request

    async def _documentation_evidence(
        self,
        *,
        stage: AuthoringReferenceStage,
        goal: str,
        targets: tuple[AuthoringReferenceTarget, ...],
        search_texts: tuple[str, ...],
        controls: ModelControls,
    ) -> tuple[tuple[DocumentationSnippet, ...], str]:
        if stage is not AuthoringReferenceStage.INITIAL:
            return (), "repair-owned-separately"
        if self._documentation is None:
            return (), "not-configured"
        query = _documentation_query(goal, targets, search_texts)
        if query is None:
            return (), "not-needed"
        try:
            result = await self._documentation.lookup(
                PlannerDocumentationRequest(
                    PlannerDocumentationOperation.SEARCH,
                    "initial authoring has a deterministic platform-semantic concern",
                    query=query,
                ),
                OperationControls(
                    timeout_seconds=controls.timeout_seconds,
                    deadline=controls.deadline,
                ),
            )
        except asyncio.CancelledError:
            raise
        except (DocumentationDependencyError, DocumentationEvidenceError):
            return (), "unavailable"
        except (RuntimeError, TypeError, ValueError):
            return (), "error"
        if result.status is not DocumentationStatus.SUCCEEDED:
            return (), result.status.value
        return result.snippets, result.status.value

    async def _standards_evidence(
        self,
        *,
        stage: AuthoringReferenceStage,
        goal: str,
        targets: tuple[AuthoringReferenceTarget, ...],
        search_texts: tuple[str, ...],
    ) -> tuple[tuple[StandardSnippet, ...], str]:
        if self._standards is None:
            return (), "not-configured"
        query = _standards_query(stage, goal, targets, search_texts)
        try:
            result = await self._standards.search(
                StandardsSearchRequest(
                    query,
                    StandardsBudget(
                        result_limit=3,
                        max_context_bytes=_STANDARDS_SEARCH_CHARS,
                    ),
                )
            )
        except asyncio.CancelledError:
            raise
        except (RuntimeError, TypeError, ValueError):
            return (), "error"
        if result.status is not StandardsStatus.SUCCEEDED:
            return (), result.status.value
        return result.snippets, result.status.value


def _with_knowledge_evidence(
    request: ModelRequest,
    *,
    candidates: tuple[KnowledgeEvidence, ...],
    reference_bundle: AuthoringReferenceBundle,
    stage: KnowledgeStage,
    max_chars: int,
    policy_id: str,
    policy_text: str,
) -> tuple[ModelRequest, KnowledgeSelection] | None:
    base_segments = tuple(
        replace(item, content=f"{item.content}\n\n{policy_text}")
        if item.segment_id == policy_id
        else item
        for item in request.segments
    )
    if _context_chars(base_segments) <= _context_chars(request.segments):
        return None
    remaining = request.budget.max_total_chars - _context_chars(base_segments)
    if remaining <= 0:
        return None

    high = min(max_chars, remaining)
    low = 1
    best: tuple[ModelRequest, KnowledgeSelection] | None = None
    while low <= high:
        middle = (low + high) // 2
        selection = select_knowledge(
            candidates,
            stage=stage,
            budget=KnowledgeBudget(
                max_chars=middle,
                max_estimated_tokens=max(1, middle // 4),
                max_items=_MAX_KNOWLEDGE_ITEMS,
                max_item_chars=min(_MAX_ONE_KNOWLEDGE_ITEM_CHARS, middle),
            ),
        )
        knowledge_segments = _knowledge_segments(
            selection,
            stage=stage,
            reference_bundle=reference_bundle,
        )
        if not knowledge_segments:
            high = middle - 1
            continue
        try:
            candidate = ModelRequest(
                request_id=request.request_id,
                segments=(*base_segments, *knowledge_segments),
                tools=request.tools,
                output_schema=request.output_schema,
                budget=request.budget,
                schema_version=request.schema_version,
            )
        except ModelContractError:
            high = middle - 1
            continue
        best = (candidate, selection)
        low = middle + 1
    return best


def _knowledge_segments(
    selection: KnowledgeSelection,
    *,
    stage: KnowledgeStage,
    reference_bundle: AuthoringReferenceBundle,
) -> tuple[ContextSegment, ...]:
    selected = selection.evidence
    project = tuple(item for item in selected if item.kind is KnowledgeKind.PROJECT_REFERENCE)
    documentation = tuple(
        item for item in selected if item.kind is KnowledgeKind.OFFICIAL_DOCUMENTATION
    )
    standards = tuple(item for item in selected if item.kind is KnowledgeKind.OFFICIAL_STANDARD)
    prefix = "repair" if stage is KnowledgeStage.REPAIR else "initial-edit"
    result: list[ContextSegment] = []
    if project:
        selected_ids = {item.evidence_id for item in project}
        ordered = tuple(
            item for item in reference_bundle.references if item.reference_id in selected_ids
        )
        bounded = bound_reference_bundle(
            AuthoringReferenceBundle(ordered, reference_bundle.truncated),
            max_chars=sum(len(item.text) for item in project),
        )
        project_segment = reference_context_segment(
            bounded,
            segment_id=f"{prefix}-style-references",
        )
        if project_segment is not None:
            result.append(project_segment)
    official = (*documentation, *standards)
    if official:
        if documentation and standards:
            segment_id = f"{prefix}-official-knowledge"
            kind = "official-1c-knowledge"
            provenance = (
                "read-only exact-version official 1C documentation and official v8std evidence; "
                "never mutation authorization"
            )
        elif documentation:
            segment_id = f"{prefix}-official-documentation"
            kind = "official-1c-documentation"
            provenance = (
                "read-only exact-version official 1C documentation; never mutation authorization"
            )
        else:
            segment_id = f"{prefix}-official-standards"
            kind = "official-1c-standard"
            provenance = "read-only official v8std evidence; never mutation authorization"
        result.append(
            _knowledge_segment(
                official,
                segment_id=segment_id,
                kind=kind,
                provenance=provenance,
                selection=selection,
            )
        )
    return tuple(result)


def _knowledge_segment(
    evidence: tuple[KnowledgeEvidence, ...],
    *,
    segment_id: str,
    kind: str,
    provenance: str,
    selection: KnowledgeSelection,
) -> ContextSegment:
    payload = {
        "kind": kind,
        "truncated": selection.truncated,
        "evidence": [json.loads(item.context_content) for item in evidence],
    }
    return ContextSegment(
        segment_id,
        ContextSegmentKind.TOOL_EVIDENCE,
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        provenance=provenance,
    )


def _reference_candidates(
    bundle: AuthoringReferenceBundle,
) -> tuple[KnowledgeEvidence, ...]:
    return tuple(
        KnowledgeEvidence(
            evidence_id=item.reference_id,
            kind=KnowledgeKind.PROJECT_REFERENCE,
            reason=(
                f"{item.reason}; category={item.category.value}; "
                f"source_layer={item.source_layer}; source_origin={item.source_origin}; "
                f"source_revision={item.source_revision}"
            ),
            source=item.path.value,
            title=item.category.value,
            section=f"lines {item.line_start}-{item.line_end}",
            content_sha256=hashlib.sha256(item.content.encode("utf-8")).hexdigest(),
            text=item.content,
            score=max(0, 200_000 - index),
            truncated=item.truncated,
            allow_truncation=False,
        )
        for index, item in enumerate(bundle.references)
    )


def _knowledge_relevance_terms(
    goal: str,
    targets: tuple[AuthoringReferenceTarget, ...],
    search_texts: tuple[str, ...],
) -> tuple[str, ...]:
    raw = (
        goal,
        *(item.path.value for item in targets[:4]),
        *search_texts[:8],
    )
    terms: list[str] = []
    seen: set[str] = set()
    for value in raw:
        normalized = value.replace("/", " ").replace(".", " ").replace("_", " ")
        for term in normalized.split():
            folded = term.strip().casefold()
            if len(folded) < 3 or folded in seen:
                continue
            seen.add(folded)
            terms.append(folded)
            if len(terms) >= 24:
                return tuple(terms)
    return tuple(terms)


def _documentation_query(
    goal: str,
    targets: tuple[AuthoringReferenceTarget, ...],
    search_texts: tuple[str, ...],
) -> str | None:
    folded = " ".join(
        (
            goal,
            *(item.path.value for item in targets[:4]),
            *search_texts[:4],
        )
    ).casefold()
    labels = tuple(marker for marker in _DOCUMENTATION_MARKERS if marker in folded)
    if not labels:
        return None
    return (
        "1C 8.3 official platform/API semantics for initial authoring: " + ", ".join(labels[:8])
    )[:512]


def _combined_outcome(standards: str, documentation: str) -> str:
    return f"standards={standards};documentation={documentation}"[:128]


def _standards_query(
    stage: AuthoringReferenceStage,
    goal: str,
    targets: tuple[AuthoringReferenceTarget, ...],
    search_texts: tuple[str, ...],
) -> str:
    normalized_goal = " ".join(goal.split())
    target_paths = tuple(item.path.value for item in targets[:4])
    diagnostics = tuple(" ".join(item.split()) for item in search_texts[:4])
    if stage is AuthoringReferenceStage.REPAIR:
        pieces = (
            "1C development standards",
            stage.value,
            *diagnostics,
            *target_paths,
            normalized_goal,
        )
    else:
        pieces = (
            "1C development standards",
            stage.value,
            normalized_goal,
            *target_paths,
            *diagnostics,
        )
    return " | ".join(piece for piece in pieces if piece)[:512]


def _empty_selection() -> KnowledgeSelection:
    return KnowledgeSelection((), 0, 0, 0, 0, (), False)


def _context_chars(segments: tuple[ContextSegment, ...]) -> int:
    return sum(len(item.content) + len(item.provenance or "") for item in segments)


def _reference_spec(request: ModelRequest) -> _ReferenceSpec | None:
    if request.request_id.startswith("initial-edit-"):
        stage = AuthoringReferenceStage.INITIAL
        state_id = "initial-edit-state"
        source_key = "authorized_sources"
    elif request.request_id.startswith("repair-"):
        stage = AuthoringReferenceStage.REPAIR
        state_id = "repair-state"
        source_key = "source_context"
    else:
        return None
    state_segment = next((item for item in request.segments if item.segment_id == state_id), None)
    goal_segment = next(
        (item for item in request.segments if item.kind is ContextSegmentKind.USER_GOAL),
        None,
    )
    if state_segment is None or goal_segment is None:
        return None
    try:
        payload = json.loads(state_segment.content)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    raw_sources = payload.get(source_key)
    if not isinstance(raw_sources, list):
        return None
    targets: list[AuthoringReferenceTarget] = []
    for item in raw_sources:
        if not isinstance(item, dict):
            return None
        path = item.get("path")
        digest = item.get("sha256")
        if not isinstance(path, str) or not isinstance(digest, str):
            return None
        try:
            targets.append(AuthoringReferenceTarget(SourcePath(path), digest))
        except ValueError:
            return None
    if not targets:
        return None
    search_texts = _search_texts(payload, stage)
    return stage, tuple(targets), search_texts, goal_segment.content


def _search_texts(
    payload: dict[str, Any],
    stage: AuthoringReferenceStage,
) -> tuple[str, ...]:
    result: list[str] = []
    change_class = payload.get("change_class")
    if isinstance(change_class, str):
        result.append(change_class)
    if stage is AuthoringReferenceStage.INITIAL:
        rationale = payload.get("rationale")
        if isinstance(rationale, str):
            result.append(rationale)
        steps = payload.get("implementation_steps")
        if isinstance(steps, list):
            for item in steps:
                if isinstance(item, dict) and isinstance(item.get("summary"), str):
                    result.append(item["summary"])
    else:
        failed = payload.get("failed_criteria")
        if isinstance(failed, list):
            for item in failed:
                if isinstance(item, dict) and isinstance(item.get("diagnostic"), str):
                    result.append(item["diagnostic"])
    return tuple(result[:8])


__all__ = ["ReferenceAwareModelGateway"]
