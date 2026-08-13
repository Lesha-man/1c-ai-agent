from __future__ import annotations

from collections import defaultdict

from .candidate import CandidateAccumulator
from .model import DiscoveryCandidate


def _identity(item: CandidateAccumulator) -> tuple[str, str, str] | None:
    if item.target is None:
        return None
    return (
        item.configuration_layer,
        item.target.object_type.casefold(),
        item.target.name.casefold(),
    )


def final_candidates(ranked: list[CandidateAccumulator]) -> tuple[DiscoveryCandidate, ...]:
    targets: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    for item in ranked:
        identity = _identity(item)
        if identity is not None:
            for term in item.matched_terms:
                targets[term.casefold()].add(identity)
    return tuple(
        DiscoveryCandidate(
            item.source_path,
            item.configuration_layer,
            item.target,
            item.score,
            tuple(sorted(item.reasons)),
            tuple(sorted(item.matched_terms, key=str.casefold)),
            item.dependency_depth,
            any(len(targets[term.casefold()]) > 1 for term in item.matched_terms),
        )
        for item in ranked
    )


def ambiguity_questions(candidates: tuple[DiscoveryCandidate, ...]) -> tuple[str, ...]:
    grouped: dict[str, set[str]] = defaultdict(set)
    identities: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    for candidate in candidates:
        target = candidate.target
        if target is None:
            continue
        identity = (
            candidate.configuration_layer,
            target.object_type.casefold(),
            target.name.casefold(),
        )
        reference = f"{target.object_type}.{target.name}"
        for term in candidate.matched_terms:
            key = term.casefold()
            identities[key].add(identity)
            grouped[key].add(f"{candidate.configuration_layer}:{reference}")
    return tuple(
        f"search term {term!r} matches multiple plausible resources: {', '.join(sorted(grouped[term]))}"
        for term in sorted(grouped)
        if len(identities[term]) > 1
    )
