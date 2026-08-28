from __future__ import annotations

from dataclasses import dataclass

from ._state_common import (
    MAX_EVIDENCE_SUMMARY_CHARS,
    CriterionResult,
    EvidenceKind,
    TaskStateError,
    VerificationKind,
    _require_text,
    _require_unique,
    _validate_timestamp,
)


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    evidence_id: str
    kind: EvidenceKind
    source: str
    recorded_at: str
    summary: str
    artifact_ref: str | None = None
    criterion_id: str | None = None
    criterion_revision: int | None = None
    verification_kind: VerificationKind | None = None
    attempt_id: str | None = None
    operation_id: str | None = None
    authoritative: bool = False
    observation_summary: str | None = None

    def __post_init__(self) -> None:
        _require_text(self.evidence_id, "evidence_id")
        _require_text(self.source, "evidence source")
        _require_text(self.summary, "evidence summary", MAX_EVIDENCE_SUMMARY_CHARS)
        _validate_timestamp(self.recorded_at, "evidence recorded_at")
        if self.artifact_ref is not None:
            _require_text(self.artifact_ref, "evidence artifact_ref")
        if self.observation_summary is not None:
            _require_text(
                self.observation_summary,
                "evidence observation_summary",
                MAX_EVIDENCE_SUMMARY_CHARS,
            )
            if self.kind is not EvidenceKind.ACCEPTANCE:
                raise TaskStateError(
                    "only acceptance evidence can carry a publishable observation summary"
                )
        if (self.attempt_id is None) != (self.operation_id is None):
            raise TaskStateError(
                "operation evidence provenance requires both attempt_id and operation_id"
            )
        if self.attempt_id is not None:
            _require_text(self.attempt_id, "evidence attempt_id")
            _require_text(self.operation_id or "", "evidence operation_id")
        if self.kind is EvidenceKind.ACCEPTANCE:
            if (
                self.criterion_id is None
                or self.criterion_revision is None
                or self.verification_kind is None
            ):
                raise TaskStateError(
                    "acceptance evidence must identify criterion ID, revision, and verification kind"
                )
            _require_text(self.criterion_id, "criterion_id")
            if self.criterion_revision < 1:
                raise TaskStateError("acceptance evidence criterion_revision must be positive")
            if self.attempt_id is not None or self.operation_id is not None:
                raise TaskStateError("acceptance evidence cannot claim tool-operation provenance")
        else:
            if (
                self.criterion_id is not None
                or self.criterion_revision is not None
                or self.verification_kind is not None
            ):
                raise TaskStateError(
                    "implementation evidence cannot be attached to a criterion revision"
                )
        if self.authoritative and self.kind is not EvidenceKind.ACCEPTANCE:
            raise TaskStateError("only acceptance evidence can be authoritative")


@dataclass(frozen=True, slots=True)
class AcceptanceCriterion:
    criterion_id: str
    revision: int
    requirement: str
    verification_kind: VerificationKind
    required: bool = True
    result: CriterionResult = CriterionResult.UNKNOWN
    evidence_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.criterion_id, "criterion_id")
        if self.revision < 1:
            raise TaskStateError("criterion revision must be positive")
        _require_text(self.requirement, "criterion requirement")
        _require_unique(self.evidence_ids, "criterion evidence_ids")
        if self.result is CriterionResult.UNKNOWN and self.evidence_ids:
            raise TaskStateError("unknown criteria cannot claim result evidence")
        if self.result is not CriterionResult.UNKNOWN and not self.evidence_ids:
            raise TaskStateError("verified criterion results require evidence")


@dataclass(frozen=True, slots=True)
class CriterionVerification:
    criterion_id: str
    criterion_revision: int
    result: CriterionResult
    evidence_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        _require_text(self.criterion_id, "verification criterion_id")
        if self.criterion_revision < 1:
            raise TaskStateError("verification criterion_revision must be positive")
        if self.result is CriterionResult.UNKNOWN:
            raise TaskStateError("a recorded verification must have a concrete result")
        _require_unique(self.evidence_ids, "verification evidence_ids")
        if not self.evidence_ids:
            raise TaskStateError("a recorded verification requires evidence")


@dataclass(frozen=True, slots=True)
class PlanRevision:
    revision: int
    plan_id: str
    created_at: str
    summary: str
    evidence_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.revision < 1:
            raise TaskStateError("plan revision must be positive")
        _require_text(self.plan_id, "plan_id")
        _validate_timestamp(self.created_at, "plan created_at")
        _require_text(self.summary, "plan summary")
        _require_unique(self.evidence_ids, "plan evidence_ids")
