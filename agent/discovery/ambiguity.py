from __future__ import annotations

from collections import defaultdict

from .candidate import CandidateAccumulator
from .model import DiscoveryCandidate


def final_candidates(
    ranked: list[CandidateAccumulator],
) -> tuple[DiscoveryCandidate, ...]:
    exact_names: dict[str, set[tuple[str, str]]] = defaultdict(set)
    term_targets: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for item in ranked:
        if item.target is None:
            continue
        target_key = (item.configuration_layer, item.target.reference)
        exact_names[item.target.name.casefold()].add(target_key)
        for term in item.matched_terms:
            term_targets[term.casefold()].add(target_key)

    return tuple(
        DiscoveryCandidate(
            source_path=item.source_path,
            configuration_layer=item.configuration_layer,
            target=item.target,
            score=item.score,
            reasons=tuple(sorted(item.reasons)),
            matched_terms=tuple(sorted(item.matched_terms, key=str.casefold)),
            dependency_depth=item.dependency_depth,
            ambiguous=_is_ambiguous(item, exact_names, term_targets),
        )
        for item in ranked
    )


def ambiguity_questions(
    candidates: tuple[DiscoveryCandidate, ...],
) -> tuple[str, ...]:
    grouped: dict[str, set[str]] = defaultdict(set)
    for candidate in candidates:
        if candidate.target is None:
            continue
        for term in candidate.matched_terms:
            grouped[term.casefold()].add(
                f"{candidate.configuration_layer}:{candidate.target.reference}"
            )
    return tuple(
        f"search term {term!r} matches multiple plausible resources: "
        f"{', '.join(sorted(resources))}"
        for term, resources in sorted(grouped.items())
        if len(resources) > 1
    )


def _is_ambiguous(
    item: CandidateAccumulator,
    exact_names: dict[str, set[tuple[str, str]]],
    term_targets: dict[str, set[tuple[str, str]]],
) -> bool:
    if item.target is None:
        return False
    if len(exact_names[item.target.name.casefold()]) > 1:
        return True
    return any(len(term_targets[term.casefold()]) > 1 for term in item.matched_terms)
