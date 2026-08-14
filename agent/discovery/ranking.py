from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from tools.onec import ConfigurationTarget, SearchMatch, SourcePath

from .resolution import resolve_source_resource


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
