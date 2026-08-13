from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from tools.onec import (
    ConfigurationTarget,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationStatus,
    SearchMatch,
    SourcePath,
)

from .model import DiscoveryBudget
from .resolution import (
    canonical_common_module_path,
    dependency_identifiers,
    matching_common_modules,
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
    acc.score += 10
    lowered = term.casefold()
    if lowered in match.path.value.casefold():
        acc.score += 8
        acc.reasons.add(f"path-match:{term}")
    if target is not None and target.name.casefold() == lowered:
        acc.score += 20
        acc.reasons.add(f"exact-object-name:{term}")
    if lowered in match.excerpt.casefold():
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
    unresolved: set[str],
    truncation: set[str],
) -> tuple[dict[str, str], dict[str, str]]:
    snapshots: dict[str, str] = {}
    digests: dict[str, str] = {}
    processed: set[str] = set()
    dependency_queries = 0

    while pending:
        pending.sort(key=_processing_sort_key)
        candidate = pending.pop(0)
        key = candidate.source_path.value
        if key in processed:
            continue
        processed.add(key)

        read = await tools.read_text(candidate.source_path, controls)
        if read.status is not OperationStatus.SUCCEEDED or read.value is None:
            unresolved.add(
                _operation_question(
                    "read",
                    candidate.source_path.value,
                    _failure_message(read),
                )
            )
            continue

        content = read.value.content
        snapshots[key] = content
        digests[key] = read.value.sha256 or hashlib.sha256(
            content.encode("utf-8")
        ).hexdigest()

        if (
            candidate.dependency_depth >= budget.max_dependency_depth
            or not candidate.source_path.value.endswith(".bsl")
        ):
            continue

        for identifier in dependency_identifiers(content):
            reason = f"direct-reference:{candidate.source_path.value}"
            existing = _common_module_matches(selected.values(), identifier)
            if len(existing) > 1:
                layers = ", ".join(sorted(item.configuration_layer for item in existing))
                unresolved.add(
                    f"dependency {identifier} is ambiguous across configuration layers: {layers}"
                )
                continue
            if len(existing) == 1:
                _ensure_canonical_module(
                    selected,
                    pending,
                    existing[0].configuration_layer,
                    identifier,
                    candidate,
                    reason,
                    budget.max_candidates,
                    truncation,
                )
                continue

            if dependency_queries >= budget.max_dependency_queries:
                truncation.add("dependency-query-budget")
                break
            dependency_queries += 1
            result = await tools.search_code(identifier, controls)
            if result.status is not OperationStatus.SUCCEEDED or result.value is None:
                unresolved.add(
                    _operation_question(
                        "dependency search",
                        identifier,
                        _failure_message(result),
                    )
                )
                continue

            resolved = matching_common_modules(result.value, identifier)
            if len(resolved) > 1:
                layers = ", ".join(layer for layer, _ in resolved)
                unresolved.add(
                    f"dependency {identifier} is ambiguous across configuration layers: {layers}"
                )
                continue
            if not resolved:
                continue
            layer, target = resolved[0]
            _ensure_canonical_module(
                selected,
                pending,
                layer,
                target.name,
                candidate,
                reason,
                budget.max_candidates,
                truncation,
            )
    return snapshots, digests


def _ensure_canonical_module(
    selected: dict[str, CandidateAccumulator],
    pending: list[CandidateAccumulator],
    layer: str,
    name: str,
    parent: CandidateAccumulator,
    reason: str,
    max_candidates: int,
    truncation: set[str],
) -> None:
    module_path = canonical_common_module_path(layer, name)
    existing = selected.get(module_path.value)
    if existing is not None:
        existing.reasons.add(reason)
        existing.dependency_depth = min(
            existing.dependency_depth,
            parent.dependency_depth + 1,
        )
        return
    if len(selected) >= max_candidates:
        truncation.add("candidate-budget")
        return
    created = CandidateAccumulator(
        source_path=module_path,
        configuration_layer=layer,
        target=ConfigurationTarget("CommonModule", name, ("Module",)),
        score=max(1, parent.score - 1),
        reasons={reason},
        matched_terms={name},
        dependency_depth=parent.dependency_depth + 1,
    )
    selected[module_path.value] = created
    pending.append(created)


def _common_module_matches(
    candidates: Iterable[CandidateAccumulator],
    identifier: str,
) -> tuple[CandidateAccumulator, ...]:
    matches: list[CandidateAccumulator] = []
    seen_layers: set[str] = set()
    for candidate in candidates:
        target = candidate.target
        if (
            target is not None
            and target.object_type == "CommonModule"
            and target.name.casefold() == identifier.casefold()
            and candidate.configuration_layer not in seen_layers
        ):
            seen_layers.add(candidate.configuration_layer)
            matches.append(candidate)
    return tuple(matches)


def _processing_sort_key(candidate: CandidateAccumulator) -> tuple[int, int, str]:
    return (
        candidate.dependency_depth,
        -candidate.score,
        candidate.source_path.value.casefold(),
    )


def _operation_question(operation: str, subject: str, detail: str | None) -> str:
    suffix = f": {detail}" if detail else ""
    return f"{operation} unavailable for {subject}{suffix}"


def _failure_message(result: OperationResult[Any]) -> str | None:
    return result.failure.message if result.failure is not None else None
