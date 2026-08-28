from __future__ import annotations

from copy import deepcopy

from agent.state import (
    AcceptanceCriterion,
    EvidenceKind,
    EvidenceRef,
    TaskState,
    VerificationKind,
)

NOW = "2026-08-28T00:00:00Z"


def _state_with_observation() -> TaskState:
    state = TaskState.create(
        task_id="task-observation-codec",
        goal="Verify an observable Enterprise result",
        created_at=NOW,
        acceptance_criteria=(
            AcceptanceCriterion(
                "criterion-enterprise",
                1,
                "The calculated value equals the expected value.",
                VerificationKind.ENTERPRISE,
            ),
        ),
    )
    return state.add_evidence(
        EvidenceRef(
            evidence_id="acceptance:observation",
            kind=EvidenceKind.ACCEPTANCE,
            source="agent.verifier.enterprise",
            recorded_at=NOW,
            summary="internal backend diagnostic",
            criterion_id="criterion-enterprise",
            criterion_revision=1,
            verification_kind=VerificationKind.ENTERPRISE,
            authoritative=True,
            observation_summary=(
                "assertion[value] passed=True "
                "summary='field value equals expected' observed='3'"
            ),
        ),
        updated_at=NOW,
    )


def test_publishable_acceptance_observation_round_trips_durably() -> None:
    state = _state_with_observation()

    restored = TaskState.from_dict(state.to_dict())

    assert restored == state
    assert restored.evidence[0].observation_summary == state.evidence[0].observation_summary


def test_legacy_persisted_evidence_without_observation_summary_remains_readable() -> None:
    state = _state_with_observation()
    payload = deepcopy(state.to_dict())
    evidence = payload["evidence"]
    assert isinstance(evidence, list)
    item = evidence[0]
    assert isinstance(item, dict)
    item.pop("observation_summary")

    restored = TaskState.from_dict(payload)

    assert restored.evidence[0].observation_summary is None
    assert restored.evidence[0].summary == "internal backend diagnostic"
