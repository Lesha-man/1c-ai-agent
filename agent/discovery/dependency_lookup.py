from __future__ import annotations

from tools.onec import ConfigurationTarget, OneCTools, OperationControls, OperationStatus

from .dependency_candidate import ensure_canonical_module
from .failures import failure_question, record_operation_failure
from .model import DiscoveryBudget, DiscoveryFailure
from .ranking import CandidateAccumulator
from .resolution import dependency_references, matching_common_modules, member_definition_lines

DependencyCache = dict[str, tuple[tuple[str, ConfigurationTarget], ...] | None]


async def expand_content_dependencies(
    tools: OneCTools,
    candidate: CandidateAccumulator,
    content: str,
    selected: dict[str, CandidateAccumulator],
    pending: list[CandidateAccumulator],
    snapshots: dict[str, str],
    dependency_cache: DependencyCache,
    dependency_queries: int,
    budget: DiscoveryBudget,
    controls: OperationControls,
    failures: list[DiscoveryFailure],
    unresolved: set[str],
    truncation: set[str],
) -> tuple[int, bool]:
    for reference in dependency_references(content):
        identifier = reference.receiver
        cache_key = identifier.casefold()
        if cache_key not in dependency_cache:
            if dependency_queries >= budget.max_dependency_queries:
                truncation.add("dependency-query-budget")
                unresolved.add(
                    f"dependency {identifier} was not verified across layers: "
                    "dependency query budget exhausted"
                )
                dependency_cache[cache_key] = None
                continue

            dependency_queries += 1
            result = await tools.search_code(identifier, controls)
            if result.status is not OperationStatus.SUCCEEDED or result.value is None:
                failure, cancelled = record_operation_failure(
                    failures,
                    truncation,
                    budget,
                    identifier,
                    result,
                )
                unresolved.add(failure_question("dependency search", identifier, failure))
                dependency_cache[cache_key] = None
                if cancelled:
                    return dependency_queries, True
                continue

            dependency_cache[cache_key] = matching_common_modules(
                result.value,
                identifier,
            )

        resolved = dependency_cache[cache_key]
        if not resolved:
            continue
        if len(resolved) > 1:
            layers = ", ".join(layer for layer, _ in resolved)
            unresolved.add(
                f"dependency {identifier} is ambiguous across configuration layers: {layers}"
            )

        for layer, target in resolved:
            dependency = ensure_canonical_module(
                selected,
                pending,
                layer,
                target.name,
                reference.member,
                candidate,
                f"direct-reference:{candidate.source_path.value}",
                budget.max_candidates,
                truncation,
            )
            if dependency is None:
                continue
            dependency_content = snapshots.get(dependency.source_path.value)
            if dependency_content is not None:
                dependency.lines.update(
                    member_definition_lines(
                        dependency_content,
                        dependency.dependency_members,
                    )
                )
    return dependency_queries, False
