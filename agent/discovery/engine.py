from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from tools.onec import DEFAULT_CONTROLS, OneCTools, OperationControls, OperationStatus, SourcePath

from .ambiguity import ambiguity_questions, final_candidates
from .candidate import CandidateAccumulator, accumulate_search_hit, rank, read_and_expand
from .context import assemble_context
from .failures import failure_question, record_operation_failure
from .model import (
    DISCOVERY_SCHEMA_VERSION,
    DiscoveryBundle,
    DiscoveryFailure,
    DiscoveryRequest,
    DiscoverySourceKind,
)
from .resolution import match_sort_key

SourceProvenanceResolver = Callable[[SourcePath], tuple[str, str]]


class DiscoveryEngine:
    def __init__(
        self,
        tools: OneCTools,
        *,
        source_revision: str,
        source_origin: str,
        source_provenance: SourceProvenanceResolver | None = None,
    ) -> None:
        revision = source_revision.strip()
        origin = source_origin.strip()
        if not revision or not origin:
            raise ValueError("discovery source origin and revision must be explicit")
        self._tools = tools
        self._source_revision = revision
        self._source_origin = origin
        self._source_provenance = source_provenance

    async def discover(
        self,
        request: DiscoveryRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> DiscoveryBundle:
        truncation: set[str] = set()
        unresolved: set[str] = set()
        failures: list[DiscoveryFailure] = []
        accumulators: dict[str, CandidateAccumulator] = {}

        search_terms = request.search_terms[: request.budget.max_search_terms]
        if len(search_terms) < len(request.search_terms):
            truncation.add("search-term-budget")

        budget_hits: set[tuple[str, int, str]] = set()
        cancelled = False
        for term in search_terms:
            result = await self._tools.search_code(term, controls)
            if result.status is not OperationStatus.SUCCEEDED or result.value is None:
                failure_item, cancelled = record_operation_failure(
                    failures,
                    truncation,
                    request.budget,
                    term,
                    result,
                )
                unresolved.add(failure_question("search", term, failure_item))
                if cancelled:
                    break
                continue

            for match in sorted(result.value, key=match_sort_key):
                hit_key = (match.path.value, match.line or 0, match.excerpt)
                if hit_key not in budget_hits:
                    if len(budget_hits) >= request.budget.max_search_hits:
                        truncation.add("search-hit-budget")
                        continue
                    budget_hits.add(hit_key)
                accumulate_search_hit(accumulators, term, match)

        direct_ranked = rank(accumulators.values())
        reserve = _dependency_reserve(request)
        initial_limit = max(1, request.budget.max_candidates - reserve)
        pending = direct_ranked[:initial_limit]
        selected = {candidate.source_path.value: candidate for candidate in pending}

        snapshots: dict[str, str] = {}
        digests: dict[str, str] = {}
        if not cancelled:
            snapshots, digests, cancelled = await read_and_expand(
                self._tools,
                selected,
                pending,
                request.budget,
                controls,
                failures,
                unresolved,
                truncation,
            )

        omitted = [
            candidate
            for candidate in direct_ranked[initial_limit:]
            if candidate.source_path.value not in selected
        ]
        if not cancelled and omitted and len(selected) < request.budget.max_candidates:
            capacity = request.budget.max_candidates - len(selected)
            backfill = omitted[:capacity]
            for candidate in backfill:
                selected[candidate.source_path.value] = candidate

            no_expand = replace(
                request.budget,
                max_dependency_depth=0,
                max_dependency_queries=0,
            )
            extra_snapshots, extra_digests, cancelled = await read_and_expand(
                self._tools,
                selected,
                list(backfill),
                no_expand,
                controls,
                failures,
                unresolved,
                truncation,
            )
            snapshots.update(extra_snapshots)
            digests.update(extra_digests)
            omitted = omitted[len(backfill) :]

        if omitted:
            truncation.add("candidate-budget")
        if cancelled:
            unresolved.add("discovery stopped after cancellation")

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
            source_provenance=self._source_provenance,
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
            DISCOVERY_SCHEMA_VERSION,
            request.task_goal,
            request.search_terms,
            candidates,
            snippets,
            selected_skills,
            tuple(failures),
            tuple(sorted(unresolved)),
            context_bytes,
            context_tokens,
            bool(truncation),
            tuple(sorted(truncation)),
        )


def _dependency_reserve(request: DiscoveryRequest) -> int:
    if request.budget.max_dependency_depth <= 0 or request.budget.max_candidates <= 1:
        return 0
    return max(1, request.budget.max_candidates // 3)
