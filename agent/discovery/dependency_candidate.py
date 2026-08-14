from __future__ import annotations

from tools.onec import ConfigurationTarget

from .ranking import CandidateAccumulator
from .resolution import canonical_common_module_path


def ensure_canonical_module(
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
        existing.matched_terms.add(name)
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
