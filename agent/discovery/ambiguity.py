from __future__ import annotations

from collections import defaultdict

from .candidate import CandidateAccumulator
from .model import DiscoveryCandidate

RootIdentity = tuple[str, str, str]


def final_candidates(
    ranked: list[CandidateAccumulator],
) -> tuple[DiscoveryCandidate, ...]:
    exact_names: dict[str, set[RootIdentity]] = defaultdict(set)
    term_targets: dict[str, set[RootIdentity]] = defaultdict(set)
    for item in ranked:
        identity = _root_identity(item)
        if identity is None or item.target is None:
            continue
        exact_names[item.target.name.casefold()].add(identity)
        for term in item.matched_terms:
            term_targets[term.casefold()].add(identity)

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
    identities: dict[str, set[RootIdentity]] = defaultdict(set)
    for candidate in candidates:
        if candidate.target is None:
            continue
        identity = _candidate_root_identity(candidate)
        root_reference = f"{candidate.target.object_type}.{candidate.target.name}"
        for term in candidate.matched_terms:
            key = term.casefold()
            identities[key].add(identity)
            grouped[key].add(f"{candidate.configuration_layer}:{root_reference}")
    return tuple(
        f"search term {term!r} matches multiple plausible resources: {', '.join(sorted(grouped[term]))}"
        for term in sorted(grouped)
        if len(identities[term]) > 1
    )


def _root_identity(item: CandidateAccumulator) -> RootIdentity | None:
    if item.target is None:
        return None
    return (
        item.configuration_layer,
        item.target.object_type.casefold(),
        item.target.name.casefold(),
    )


def _candidate_root_identity(candidate: DiscoveryCandidate) -> RootIdentity:
    assert candidate.target is not None
    return (
        candidate.configuration_layer,
        candidate.target.object_type.casefold(),
        candidate.target.name.casefold(),
    )


def _is_ambiguous(
    item: CandidateAccumulator,
    exact_names: dict[str, set[RootIdentity]],
    term_targets: dict[str, set[RootIdentity]],
) -> bool:
    if item.target is None:
        return False
    if len(exact_names[item.target.name.casefold()]) > 1:
        return True
    return any(len(term_targets[term.casefold()]) > 1 for term in item.matched_terms)
