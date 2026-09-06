from __future__ import annotations

from agent._final_review_documentation import DOCUMENTATION_POLICY, review_segments
from tools.model import ContextSegment, ContextSegmentKind


def test_documentation_final_review_uses_bounded_evidence_before_insufficiency_block() -> None:
    segment = ContextSegment(
        "final-review-policy",
        ContextSegmentKind.SYSTEM_POLICY,
        "base final-review policy",
    )

    updated = review_segments((segment,))

    assert len(updated) == 1
    assert updated[0].content == f"base final-review policy\n{DOCUMENTATION_POLICY}"
    assert (
        "Before returning decision=blocked solely because visible evidence is insufficient"
        in DOCUMENTATION_POLICY
    )
    assert "Do not stop early while a relevant bounded evidence request remains available" in (
        DOCUMENTATION_POLICY
    )
