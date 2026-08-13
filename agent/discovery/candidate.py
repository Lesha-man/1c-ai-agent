from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass, field

from tools.onec import (
    ConfigurationTarget,
    OneCTools,
    OperationControls,
    OperationStatus,
    SearchMatch,
    SourcePath,
)

from .failures import failure_question, record_operation_failure
from .model import DiscoveryBudget, DiscoveryFailure
from .resolution import (
    canonical_common_module_path,
    dependency_references,
    matching_common_modules,
    member_definition_lines,
    resolve_source_resource,
)


@dataclass(slots=True)
class CandidateAccumulator:
    source_path: SourcePath
    configuration_layer: str
    target: ConfigurationTarget | None
    score: int = 0
    reasons: set[str] = field(default_factory=set)
    matched_terms: set[str] = field(default_factory=set)
    lines: set[int] = field(default_factory=set)
    dependency_depth: int = 0
    scored_terms: set[str] = field(default_factory=set)
    excerpt_scored_terms: set[str] = field(default_factory=set)
    dependency_members: set[str] = field(default_factory=set)


def accumulate_search_hit(
    accumulators: dict[str, CandidateAccumulator],
    term: str,
    match: SearchMatch,
) -> None:
    layer, target = resolve_source_resource(match.path)
    acc = accumulators.get(match.path.value)
    if acc is None:
        acc = CandidateAccumulator(match.path, layer, target)
        accumulators[match.path.value] = acc

    acc.matched_terms.add(term)
    acc.reasons.add(f"search:{term}")
    lowered = term.casefold()
    if lowered not in acc.scored_terms:
        acc.scored_terms.add(lowered)
        acc.score += 10
        if lowered in match.path.value.casefold():
            acc.score += 8
            acc.reasons.add(f"path-match:{term}")
        if target is not None and target.name.casefold() == lowered:
            acc.score += 20
            acc.reasons.add(f"exact-object-name:{term}")
    if lowered in match.excerpt.casefold() and lowered not in acc.excerpt_scored_terms:
        acc.excerpt_scored_terms.add(lowered)
        acc.score += 4
    if match.line is not None:
        acc.lines.add(match.line)


def rank(candidates: Iterable[CandidateAccumulator]) -> list[CandidateAccumulator]:
    return sorted(
        candidates,
        key=lambda item: (
            -item.score,
            item.dependency_depth,
            item.source_path.value.casefold(),
        ),
    )


async def read_and_expand(
    tools: OneCTools,
    selected: dict[str, CandidateAccumulator],
    pending: list[CandidateAccumulator],
    budget: DiscoveryBudget,
    controls: OperationControls,
    failures: list[DiscoveryFailure],
    unresolved: set[str],
    truncation: set[str],
) -> tuple[dict[str, str], dict[str, str], bool]:
    snapshots: dict[str, str] = {}
    digests: dict[str, str] = {}
    processed: set[str] = set()
    dependency_queries = 0
    dependency_cache: dict[
        str,
        tuple[tuple[str, ConfigurationTarget], ...] | None,
    ] = {}

    while pending:
        pending.sort(key=_processing_sort_key)
        candidate = pending.pop(0)
        key = candidate.source_path.value
        if key in processed:
            continue
        processed.add(key)

        read = await tools.read_text(candidate.source_path, controls)
        if read.status is not OperationStatus.SUCCEEDED or read.value is None:
            item, cancelled = record_operation_failure(
                failures,
                truncation,
                budget,
                candidate.source_path.value,
                read,
            )
            unresolved.add(failure_question("read", candidate.source_path.value, item))
            if cancelled:
                return snapshots, digests, True
            continue

        content = read.value.content
        snapshots[key] = content
        digests[key] = read.value.sha256 or hashlib.sha256(
            content.encode("utf-8")
        ).hexdigest()
        if candidate.dependency_members:
            candidate.lines.update(
                member_definition_lines(content, candidate.dependency_members)
            )

        if (
            candidate.dependency_depth >= budget.max_dependency_depth
            or not candidate.source_path.value.endswith(".bsl")
        ):
            continue

        for reference in dependency_references(content):
            identifier = reference.receiver
            member = reference.member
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
                    item, cancelled = record_operation_failure(
                        failures,
                        truncation,
                        budget,
                        identifier,
                        result,
                    )
                    unresolved.add(
                        failure_question("dependency search", identifier, item)
                    )
                    dependency_cache[cache_key] = None
                    if cancelled:
                        return snapshots, digests, True
                    continue

                dependency_cache[cache_key] = matching_common_modules(
                    result.value,
                    identifier,
                )

            resolved = dependency_cache[cache_key]
            if not resolved:
                continue

            reason = f"direct-reference:{candidate.source_path.value}"
            if len(resolved) > 1:
                layers = ", ".join(layer for layer, _ in resolved)
                unresolved.add(
                    f"dependency {identifier} is ambiguous across "
                    f"configuration layers: {layers}"
                )

            for layer, target in resolved:
                dependency = _ensure_canonical_module(
                    selected,
                    pending,
                    layer,
                    target.name,
                    member,
                    candidate,
                    reason,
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

    return snapshots, digests, False


def _ensure_canonical_module(
    selected: dict[str, CandidateAccumulator],
    pending: list[CandidateAccumulator],
    layer: str,
    name: str,
    member: str,
    parent: CandidateAccumulator,
    reason: str,
    max_candidates: int,
    truncation: set[str],
) -> CandidateAccumulator | None:
    module_path = canonical_common_module_path(layer, name)
    existing = selected.get(module_path.value)
    if existing is not None:
        existing.reasons.update((reason, f"referenced-member:{member}"))
        existing.dependency_members.add(member)
        existing.dependency_depth = min(
            existing.dependency_depth,
            parent.dependency_depth + 1,
        )
        return existing

    if len(selected) >= max_candidates:
        truncation.add("candidate-budget")
        return None

    created = CandidateAccumulator(
        source_path=module_path,
        configuration_layer=layer,
        target=ConfigurationTarget("CommonModule", name),
        score=max(1, parent.score - 1),
        reasons={reason, f"referenced-member:{member}"},
        matched_terms={name},
        dependency_depth=parent.dependency_depth + 1,
        dependency_members={member},
    )
    selected[module_path.value] = created
    pending.append(created)
    return created


def _processing_sort_key(candidate: CandidateAccumulator) -> tuple[int, int, str]:
    return (
        candidate.dependency_depth,
        -candidate.score,
        candidate.source_path.value.casefold(),
    )
