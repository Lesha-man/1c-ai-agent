from __future__ import annotations

from tools.onec import CapabilityName

from ._planner_decode_legacy import decode_plan as _decode_plan
from ._planner_evidence import EvidenceRefs
from ._planner_types import Plan
from .discovery import DiscoveryBundle
from .state import TaskState


def decode_plan(
    value: dict[str, object],
    *,
    state: TaskState,
    discovery: DiscoveryBundle,
    available_capabilities: frozenset[CapabilityName],
    follow_up_evidence: EvidenceRefs | None = None,
    follow_up_evidence_ids: frozenset[str] | None = None,
) -> Plan:
    if follow_up_evidence is not None and follow_up_evidence_ids is not None:
        raise TypeError("supply only one follow-up evidence form")
    ids = (
        frozenset(follow_up_evidence)
        if follow_up_evidence is not None
        else (follow_up_evidence_ids or frozenset())
    )
    return _decode_plan(
        value,
        state=state,
        discovery=discovery,
        available_capabilities=available_capabilities,
        follow_up_evidence_ids=ids,
    )


__all__ = ["EvidenceRefs", "decode_plan"]
