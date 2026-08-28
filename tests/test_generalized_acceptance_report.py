from __future__ import annotations

from agent.report import build_final_report
from agent.state import EvidenceKind, EvidenceRef, VerificationKind
from tests.executor_test_support import NOW
from tests.test_acceptance_retry import _enterprise_state_and_plan
from tests.test_final_report import _diff, _model


def test_final_report_includes_bounded_acceptance_observations_and_evidence_refs() -> None:
    state, _ = _enterprise_state_and_plan()
    evidence = EvidenceRef(
        evidence_id="acceptance:structured-value",
        kind=EvidenceKind.ACCEPTANCE,
        source="agent.verifier.enterprise",
        recorded_at=NOW,
        summary=(
            "structured behavior passed | "
            "assertion[value] passed=True summary='field value equals expected' observed='3'"
        ),
        criterion_id="criterion-enterprise",
        criterion_revision=1,
        verification_kind=VerificationKind.ENTERPRISE,
        authoritative=True,
    )
    state = state.add_evidence(evidence, updated_at=NOW)

    payload = build_final_report(state, _diff(), _model()).to_dict()

    observations = payload["acceptance_observations"]
    assert isinstance(observations, list)
    assert observations == [
        {
            "evidence_id": evidence.evidence_id,
            "criterion_id": "criterion-enterprise",
            "criterion_revision": 1,
            "verification_kind": "enterprise",
            "summary": evidence.summary,
            "authoritative": True,
        }
    ]
    refs = payload["evidence_refs"]
    assert isinstance(refs, list)
    public_ref = next(item for item in refs if item["evidence_id"] == evidence.evidence_id)
    assert "summary" not in public_ref
    assert "artifact_ref" not in public_ref
