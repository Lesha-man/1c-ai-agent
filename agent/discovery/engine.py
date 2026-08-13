from __future__ import annotations

from typing import Any

from tools.onec import (
    DEFAULT_CONTROLS,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationStatus,
)

from .ambiguity import ambiguity_questions, final_candidates
from .candidate import CandidateAccumulator, accumulate_search_hit, rank, read_and_expand
from .context import assemble_context
from .model import (
    DISCOVERY_SCHEMA_VERSION,
    DiscoveryBundle,
    DiscoveryRequest,
    DiscoverySourceKind,
)
from .resolution import match_sort_key


class DiscoveryEngine:
    """Build deterministic bounded context through semantic read-only 1C capabilities."""

    def __init__(
        self,
        tools: OneCTools,
        *,
        source_revision: str,
        source_origin: str,
    ) -> None:
        revision = source_revision.strip()
        origin = source_origin.strip()
        if not revision or not origin:
            raise ValueError("discovery source origin and revision must be explicit")
        self._tools = tools
        self._source_revision = revision
        self._source_origin = origin

    async def discover(
        self,
        request: DiscoveryRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> DiscoveryBundle:
        truncation: set[str] = set()
        unresolved: set[str] = set()
        accumulators: dict[str, CandidateAccumulator] = {}

        search_terms = request.search_terms[: request.budget.max_search_terms]
        if len(search_terms) < len(request.search_terms):
            truncation.add("search-term-budget")

        budget_hits: set[tuple[str, int, str]] = set()
        scored_hits: set[tuple[str, str, int, str]] = set()
        for term in search_terms:
            result = await self._tools.search_code(term, controls)
            if result.status is not OperationStatus.SUCCEEDED or result.value is None:
                unresolved.add(_operation_question("search", term, _failure_message(result)))
                continue
            for match in sorted(result.value, key=match_sort_key):
                hit_key = (match.path.value, match.line or 0, match.excerpt)
                if hit_key not in budget_hits:
                    if len(budget_hits) >= request.budget.max_search_hits:
                        truncation.add("search-hit-budget")
                        continue
                    budget_hits.add(hit_key)
                score_key = (term.casefold(), *hit_key)
                if score_key in scored_hits:
                    continue
                scored_hits.add(score_key)
                accumulate_search_hit(accumulators, term, match)

        reserve = _dependency_reserve(request)
        initial_limit = max(1, request.budget.max_candidates - reserve)
        pending = rank(accumulators.values())[:initial_limit]
        if len(accumulators) > initial_limit:
            truncation.add("candidate-budget")
        selected = {item.source_path.value: item for item in pending}

        snapshots, digests = await read_and_expand(
            self._tools,
            selected,
            pending,
            request.budget,
            controls,
            unresolved,
            truncation,
        )
        ranked = rank(selected.values())
        candidates = final_candidates(ranked)
        unresolved.update(ambiguity_questions(candidates))
        snippets, context_bytes, context_tokens = assemble_context(
            ranked,
            snapshots,
            digests,
            request.external_context,
            budget=request.budget,
            source_origin=self._source_origin,
            source_revision=self._source_revision,
            truncation=truncation,
        )
        selected_skills = tuple(
            sorted(
                {
                    item.context_id
                    for item in request.external_context
                    if item.kind is DiscoverySourceKind.SKILL
                }
            )
        )
        return DiscoveryBundle(
            schema_version=DISCOVERY_SCHEMA_VERSION,
            task_goal=request.task_goal,
            search_terms=request.search_terms,
            candidates=candidates,
            snippets=snippets,
            selected_skill_ids=selected_skills,
            unresolved_questions=tuple(sorted(unresolved)),
            context_bytes=context_bytes,
            estimated_context_tokens=context_tokens,
            truncated=bool(truncation),
            truncation_reasons=tuple(sorted(truncation)),
        )


def _dependency_reserve(request: DiscoveryRequest) -> int:
    if request.budget.max_dependency_depth <= 0 or request.budget.max_candidates <= 1:
        return 0
    return max(1, request.budget.max_candidates // 3)


def _operation_question(operation: str, subject: str, detail: str | None) -> str:
    suffix = f": {detail}" if detail else ""
    return f"{operation} unavailable for {subject}{suffix}"


def _failure_message(result: OperationResult[Any]) -> str | None:
    return result.failure.message if result.failure is not None else None
