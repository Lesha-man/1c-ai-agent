from __future__ import annotations

import json
from dataclasses import replace

import pytest

from agent.final_review import (
    FinalReviewCandidate,
    FinalReviewDecision,
    FinalReviewError,
    FinalReviewEvidence,
    FinalReviewEvidenceKind,
    FinalReviewFinding,
    FinalReviewSeverity,
    build_final_review_request,
    parse_final_review_output,
)
from tools.model import ContextSegmentKind


def _evidence(
    evidence_id: str,
    kind: FinalReviewEvidenceKind,
    content: str,
) -> FinalReviewEvidence:
    return FinalReviewEvidence(
        evidence_id,
        kind,
        content,
        f"fixture:{evidence_id}",
    )


def _candidate(
    *,
    diff: str = "CommonModules/Calc/Ext/Module.bsl: +guard",
) -> FinalReviewCandidate:
    return FinalReviewCandidate(
        task_id="task-final-review",
        goal="Posting the fixture document must keep totals correct.",
        changed_resources=("CommonModules/Calc/Ext/Module.bsl",),
        mutation_target="disposable TEST infobase and task workspace",
        evidence=(
            _evidence(
                "plan-1",
                FinalReviewEvidenceKind.PLAN,
                (
                    "Plan changes only the discovered calculation module and "
                    "requires Enterprise acceptance."
                ),
            ),
            _evidence("diff-1", FinalReviewEvidenceKind.DIFF, diff),
            _evidence(
                "verify-1",
                FinalReviewEvidenceKind.VERIFICATION,
                ("criterion-total: passed; authoritative Enterprise scenario on current attempt"),
            ),
        ),
    )


def _payload(candidate: FinalReviewCandidate, **overrides: object) -> str:
    value: dict[str, object] = {
        "decision": "pass",
        "candidate_fingerprint": candidate.fingerprint,
        "reason": "No blocking correctness issue is supported by the supplied evidence.",
        "findings": [],
    }
    value.update(overrides)
    return json.dumps(value, ensure_ascii=False)


def test_candidate_fingerprint_changes_when_verified_diff_changes() -> None:
    first = _candidate(diff="before")
    second = _candidate(diff="after")

    assert first.fingerprint != second.fingerprint


def test_candidate_requires_plan_diff_and_verification_evidence() -> None:
    with pytest.raises(FinalReviewError, match="lacks required evidence kinds"):
        FinalReviewCandidate(
            task_id="task-final-review",
            goal="Review current candidate",
            changed_resources=("CommonModules/Calc/Ext/Module.bsl",),
            mutation_target="task workspace",
            evidence=(
                _evidence("diff-1", FinalReviewEvidenceKind.DIFF, "diff"),
                _evidence(
                    "verify-1",
                    FinalReviewEvidenceKind.VERIFICATION,
                    "verified",
                ),
            ),
        )


def test_request_is_bound_to_current_fingerprint_and_contains_no_mutating_tools() -> None:
    candidate = _candidate()

    request = build_final_review_request(candidate, round_number=1)

    assert request.tools == ()
    assert request.output_schema is not None
    state = next(item for item in request.segments if item.kind is ContextSegmentKind.TASK_STATE)
    payload = json.loads(state.content)
    assert payload["candidate_fingerprint"] == candidate.fingerprint
    assert payload["changed_resources"] == list(candidate.changed_resources)
    assert any("adversarial correctness reviewer" in item.content for item in request.segments)


def test_complete_candidate_model_schema_excludes_blocked_decision() -> None:
    candidate = _candidate()

    request = build_final_review_request(candidate, round_number=1)
    assert request.output_schema is not None
    schema = request.output_schema.to_json_schema()
    assert schema["properties"]["decision"]["enum"] == ["pass", "findings"]

    truncated = replace(
        candidate,
        truncated=True,
        truncation_reasons=("fixture-truncated",),
    )
    truncated_request = build_final_review_request(truncated, round_number=1)
    assert truncated_request.output_schema is not None
    truncated_schema = truncated_request.output_schema.to_json_schema()
    assert truncated_schema["properties"]["decision"]["enum"] == [
        "pass",
        "findings",
        "blocked",
    ]


def test_long_task_id_does_not_overflow_model_request_id() -> None:
    candidate = FinalReviewCandidate(
        task_id="t" * 128,
        goal="Review current verified candidate.",
        changed_resources=("CommonModules/Calc/Ext/Module.bsl",),
        mutation_target="task workspace",
        evidence=_candidate().evidence,
    )

    request = build_final_review_request(candidate, round_number=1234)

    assert len(request.request_id) < 128


def test_parse_pass_is_tied_to_exact_candidate() -> None:
    candidate = _candidate()

    result = parse_final_review_output(_payload(candidate), candidate)

    assert result.decision is FinalReviewDecision.PASS
    assert result.candidate_fingerprint == candidate.fingerprint
    assert result.findings == ()


def test_parse_rejects_stale_candidate_fingerprint() -> None:
    candidate = _candidate()

    with pytest.raises(FinalReviewError, match="stale or different candidate"):
        parse_final_review_output(
            _payload(candidate, candidate_fingerprint="0" * 64),
            candidate,
        )


def test_parse_accepts_evidence_backed_blocking_finding() -> None:
    candidate = _candidate()
    findings = [
        {
            "finding_id": "p2-missing-dimension",
            "severity": "p2",
            "resources": ["CommonModules/Calc/Ext/Module.bsl"],
            "invariant": "Price lookup must include every register key dimension.",
            "failure_scenario": (
                "Two records share Nomenclature but differ by PriceType, so a lookup "
                "by Nomenclature alone can select the wrong price."
            ),
            "evidence_ids": ["plan-1", "diff-1"],
            "suggested_verification": (
                "Add a regression with two PriceType values and assert the intended "
                "record is selected."
            ),
        }
    ]

    result = parse_final_review_output(
        _payload(
            candidate,
            decision="findings",
            reason="The current diff omits one structural key.",
            findings=findings,
        ),
        candidate,
    )

    assert result.decision is FinalReviewDecision.FINDINGS
    assert result.findings[0].severity is FinalReviewSeverity.P2
    assert len(result.findings[0].signature) == 64


def test_parse_rejects_finding_that_cites_unseen_evidence() -> None:
    candidate = _candidate()
    finding = {
        "finding_id": "p2-unknown-evidence",
        "severity": "p2",
        "resources": ["CommonModules/Calc/Ext/Module.bsl"],
        "invariant": "The calculation must preserve register-key semantics.",
        "failure_scenario": "A key collision can return the wrong record.",
        "evidence_ids": ["not-visible"],
        "suggested_verification": "Exercise colliding keys.",
    }

    with pytest.raises(FinalReviewError, match="outside visible context"):
        parse_final_review_output(
            _payload(candidate, decision="findings", findings=[finding]),
            candidate,
        )


def test_duplicate_defect_signatures_are_rejected_even_with_different_ids() -> None:
    candidate = _candidate()
    finding = {
        "severity": "p2",
        "resources": ["CommonModules/Calc/Ext/Module.bsl"],
        "invariant": "Every register key dimension must constrain the lookup.",
        "failure_scenario": "Colliding records can return the wrong price.",
        "evidence_ids": ["diff-1"],
        "suggested_verification": "Exercise colliding records.",
    }
    first = {"finding_id": "first", **finding}
    second = {"finding_id": "second", **finding}

    with pytest.raises(FinalReviewError, match="duplicate one defect signature"):
        parse_final_review_output(
            _payload(
                candidate,
                decision="findings",
                findings=[first, second],
            ),
            candidate,
        )


def test_style_only_blocker_without_resources_or_evidence_is_rejected() -> None:
    with pytest.raises(FinalReviewError, match="requires affected resources"):
        FinalReviewFinding(
            "style-preference",
            FinalReviewSeverity.P2,
            (),
            "Naming should be cleaner.",
            "Prefer a shorter local variable name.",
            (),
            "Rename it.",
        )


def test_blocked_review_cannot_smuggle_actionable_findings() -> None:
    candidate = _candidate()
    finding = {
        "finding_id": "p1-hidden",
        "severity": "p1",
        "resources": ["CommonModules/Calc/Ext/Module.bsl"],
        "invariant": "Authoritative state must be available.",
        "failure_scenario": "The evidence is truncated.",
        "evidence_ids": ["verify-1"],
        "suggested_verification": "Rebuild complete evidence.",
    }

    with pytest.raises(FinalReviewError, match="pass/blocked.*cannot carry findings"):
        parse_final_review_output(
            _payload(candidate, decision="blocked", findings=[finding]),
            candidate,
        )


def test_complete_candidate_rejects_model_authored_blocked_verdict() -> None:
    candidate = _candidate()

    with pytest.raises(
        FinalReviewError,
        match="complete final-review candidate requires pass or actionable findings",
    ):
        parse_final_review_output(
            _payload(
                candidate,
                decision="blocked",
                reason="Model declined a complete candidate.",
            ),
            candidate,
        )


def test_truncated_candidate_accepts_model_authored_blocked_verdict() -> None:
    candidate = replace(
        _candidate(),
        truncated=True,
        truncation_reasons=("fixture-truncated",),
    )

    result = parse_final_review_output(
        _payload(
            candidate,
            decision="blocked",
            reason="Bounded context is incomplete.",
        ),
        candidate,
    )

    assert result.decision is FinalReviewDecision.BLOCKED


def test_final_review_accepts_long_external_evidence_identity_without_widening_finding_id() -> None:
    long_evidence_id = "v8std:" + "a" * 240
    base = _candidate()
    candidate = FinalReviewCandidate(
        task_id=base.task_id,
        goal=base.goal,
        changed_resources=base.changed_resources,
        mutation_target=base.mutation_target,
        evidence=(
            *base.evidence,
            _evidence(
                long_evidence_id,
                FinalReviewEvidenceKind.STANDARDS,
                "bounded standard evidence",
            ),
        ),
    )
    finding = {
        "finding_id": "long-evidence-citation",
        "severity": "p2",
        "resources": ["CommonModules/Calc/Ext/Module.bsl"],
        "invariant": "The changed path must preserve the cited standard.",
        "failure_scenario": "The current implementation can violate that standard.",
        "evidence_ids": [long_evidence_id],
        "suggested_verification": "Exercise the cited boundary.",
    }

    result = parse_final_review_output(
        _payload(
            candidate,
            decision="findings",
            findings=[finding],
        ),
        candidate,
    )

    assert result.findings[0].evidence_ids == (long_evidence_id,)
