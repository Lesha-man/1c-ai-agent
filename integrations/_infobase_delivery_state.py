from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol, cast
from uuid import uuid4

from agent._planner_types import Plan
from agent.state import TaskState
from integrations.infobase_intake import InfobaseCredentials, SelectedInfobase
from tools.onec import OperationControls

SCHEMA_VERSION = 1
MAX_REASON_CHARS = 512
_CANDIDATE_FILE = "candidate.json"
_APPROVAL_FILE = "approval.json"
_REPORTS_DIR = "reports"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}")


class InfobaseDeliveryError(RuntimeError):
    """Delivery state is unavailable, stale, unsafe, or internally inconsistent."""


class DeliveryOutcome(StrEnum):
    APPLIED = "applied"
    BLOCKED = "blocked"
    FAILED = "failed"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


class DeliveryMutationState(StrEnum):
    NOT_MUTATED = "not-mutated"
    MUTATED = "mutated"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class DeliveryCandidate:
    task_id: str
    plan_id: str
    plan_revision: int
    plan_sha256: str
    candidate_fingerprint: str
    destination_identity: str
    baseline_fingerprint: str
    baseline_capture_fingerprint: str
    platform_build: str
    mutation_target: str
    extension_name: str | None
    source_fingerprint: str
    changed_resources: tuple[str, ...]
    diff_patch_sha256: str
    diff_stats_sha256: str
    acceptance_evidence_fingerprint: str
    authoritative_verification_fingerprint: str
    final_review_pass_id: str
    final_review_pass_fingerprint: str
    expected_post_capture_fingerprint: str
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError("unsupported delivery candidate schema")
        for label, value in (
            ("task_id", self.task_id),
            ("plan_id", self.plan_id),
            ("platform_build", self.platform_build),
            ("mutation_target", self.mutation_target),
            ("final_review_pass_id", self.final_review_pass_id),
        ):
            if not value.strip():
                raise ValueError(f"delivery candidate {label} must be non-empty")
        for label, value in (
            ("plan_sha256", self.plan_sha256),
            ("candidate_fingerprint", self.candidate_fingerprint),
            ("destination_identity", self.destination_identity),
            ("baseline_fingerprint", self.baseline_fingerprint),
            ("baseline_capture_fingerprint", self.baseline_capture_fingerprint),
            ("source_fingerprint", self.source_fingerprint),
            ("diff_patch_sha256", self.diff_patch_sha256),
            ("diff_stats_sha256", self.diff_stats_sha256),
            ("acceptance_evidence_fingerprint", self.acceptance_evidence_fingerprint),
            ("authoritative_verification_fingerprint", self.authoritative_verification_fingerprint),
            ("final_review_pass_fingerprint", self.final_review_pass_fingerprint),
            ("expected_post_capture_fingerprint", self.expected_post_capture_fingerprint),
        ):
            require_digest(value, label)
        if self.plan_revision < 1:
            raise ValueError("delivery candidate plan revision must be positive")
        if self.mutation_target not in {"base_configuration", "extension"}:
            raise ValueError("delivery candidate mutation target is unsupported")
        if self.mutation_target == "extension":
            if self.extension_name is None or not self.extension_name.strip():
                raise ValueError("extension delivery candidate requires extension_name")
        elif self.extension_name is not None:
            raise ValueError("base delivery candidate cannot carry extension_name")
        if not self.changed_resources:
            raise ValueError("delivery candidate requires a non-empty cumulative change set")
        if tuple(sorted(set(self.changed_resources))) != self.changed_resources:
            raise ValueError("delivery candidate changed resources must be unique and sorted")

    @property
    def fingerprint(self) -> str:
        return fingerprint_json(self.to_dict())

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "plan_id": self.plan_id,
            "plan_revision": self.plan_revision,
            "plan_sha256": self.plan_sha256,
            "candidate_fingerprint": self.candidate_fingerprint,
            "destination_identity": self.destination_identity,
            "baseline_fingerprint": self.baseline_fingerprint,
            "baseline_capture_fingerprint": self.baseline_capture_fingerprint,
            "platform_build": self.platform_build,
            "mutation_target": self.mutation_target,
            "extension_name": self.extension_name,
            "source_fingerprint": self.source_fingerprint,
            "changed_resources": list(self.changed_resources),
            "diff_patch_sha256": self.diff_patch_sha256,
            "diff_stats_sha256": self.diff_stats_sha256,
            "acceptance_evidence_fingerprint": self.acceptance_evidence_fingerprint,
            "authoritative_verification_fingerprint": self.authoritative_verification_fingerprint,
            "final_review_pass_id": self.final_review_pass_id,
            "final_review_pass_fingerprint": self.final_review_pass_fingerprint,
            "expected_post_capture_fingerprint": self.expected_post_capture_fingerprint,
        }

    @classmethod
    def from_dict(cls, value: object) -> DeliveryCandidate:
        raw = object_dict(value, "delivery candidate")
        if set(raw) != _candidate_keys():
            raise InfobaseDeliveryError("delivery candidate schema is invalid")
        changed = raw["changed_resources"]
        if not isinstance(changed, list) or any(not isinstance(item, str) for item in changed):
            raise InfobaseDeliveryError("delivery candidate changed resources are invalid")
        extension_name = raw["extension_name"]
        if extension_name is not None and not isinstance(extension_name, str):
            raise InfobaseDeliveryError("delivery candidate extension_name is invalid")
        try:
            return cls(
                task_id=text(raw, "task_id"),
                plan_id=text(raw, "plan_id"),
                plan_revision=integer(raw, "plan_revision"),
                plan_sha256=text(raw, "plan_sha256"),
                candidate_fingerprint=text(raw, "candidate_fingerprint"),
                destination_identity=text(raw, "destination_identity"),
                baseline_fingerprint=text(raw, "baseline_fingerprint"),
                baseline_capture_fingerprint=text(raw, "baseline_capture_fingerprint"),
                platform_build=text(raw, "platform_build"),
                mutation_target=text(raw, "mutation_target"),
                extension_name=extension_name,
                source_fingerprint=text(raw, "source_fingerprint"),
                changed_resources=tuple(changed),
                diff_patch_sha256=text(raw, "diff_patch_sha256"),
                diff_stats_sha256=text(raw, "diff_stats_sha256"),
                acceptance_evidence_fingerprint=text(raw, "acceptance_evidence_fingerprint"),
                authoritative_verification_fingerprint=text(
                    raw, "authoritative_verification_fingerprint"
                ),
                final_review_pass_id=text(raw, "final_review_pass_id"),
                final_review_pass_fingerprint=text(raw, "final_review_pass_fingerprint"),
                expected_post_capture_fingerprint=text(raw, "expected_post_capture_fingerprint"),
                schema_version=integer(raw, "schema_version"),
            )
        except (TypeError, ValueError) as exc:
            raise InfobaseDeliveryError(f"delivery candidate is invalid: {exc}") from exc


@dataclass(frozen=True, slots=True)
class DeliveryApproval:
    approval_id: str
    approved_at: str
    task_id: str
    candidate_identity: str
    candidate_fingerprint: str
    destination_identity: str
    baseline_fingerprint: str
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError("unsupported delivery approval schema")
        if _SAFE_ID.fullmatch(self.approval_id) is None:
            raise ValueError("delivery approval_id is invalid")
        if not self.approved_at.strip() or not self.task_id.strip():
            raise ValueError("delivery approval requires approved_at and task_id")
        for label, value in (
            ("candidate_identity", self.candidate_identity),
            ("candidate_fingerprint", self.candidate_fingerprint),
            ("destination_identity", self.destination_identity),
            ("baseline_fingerprint", self.baseline_fingerprint),
        ):
            require_digest(value, label)

    def assert_matches(self, candidate: DeliveryCandidate) -> None:
        expected = (
            candidate.task_id,
            candidate.fingerprint,
            candidate.candidate_fingerprint,
            candidate.destination_identity,
            candidate.baseline_fingerprint,
        )
        actual = (
            self.task_id,
            self.candidate_identity,
            self.candidate_fingerprint,
            self.destination_identity,
            self.baseline_fingerprint,
        )
        if actual != expected:
            raise InfobaseDeliveryError(
                "delivery approval does not bind the exact current candidate/destination/baseline"
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "approval_id": self.approval_id,
            "approved_at": self.approved_at,
            "task_id": self.task_id,
            "candidate_identity": self.candidate_identity,
            "candidate_fingerprint": self.candidate_fingerprint,
            "destination_identity": self.destination_identity,
            "baseline_fingerprint": self.baseline_fingerprint,
        }

    @classmethod
    def for_candidate(
        cls,
        candidate: DeliveryCandidate,
        *,
        approval_id: str,
        approved_at: str,
    ) -> DeliveryApproval:
        return cls(
            approval_id=approval_id,
            approved_at=approved_at,
            task_id=candidate.task_id,
            candidate_identity=candidate.fingerprint,
            candidate_fingerprint=candidate.candidate_fingerprint,
            destination_identity=candidate.destination_identity,
            baseline_fingerprint=candidate.baseline_fingerprint,
        )

    @classmethod
    def from_dict(cls, value: object) -> DeliveryApproval:
        raw = object_dict(value, "delivery approval")
        if set(raw) != {
            "schema_version",
            "approval_id",
            "approved_at",
            "task_id",
            "candidate_identity",
            "candidate_fingerprint",
            "destination_identity",
            "baseline_fingerprint",
        }:
            raise InfobaseDeliveryError("delivery approval schema is invalid")
        try:
            return cls(
                approval_id=text(raw, "approval_id"),
                approved_at=text(raw, "approved_at"),
                task_id=text(raw, "task_id"),
                candidate_identity=text(raw, "candidate_identity"),
                candidate_fingerprint=text(raw, "candidate_fingerprint"),
                destination_identity=text(raw, "destination_identity"),
                baseline_fingerprint=text(raw, "baseline_fingerprint"),
                schema_version=integer(raw, "schema_version"),
            )
        except (TypeError, ValueError) as exc:
            raise InfobaseDeliveryError(f"delivery approval is invalid: {exc}") from exc


@dataclass(frozen=True, slots=True)
class PostApplyVerification:
    passed: bool
    evidence_fingerprint: str
    summary: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.passed, bool):
            raise TypeError("post-apply verification passed must be boolean")
        require_digest(self.evidence_fingerprint, "post-apply evidence_fingerprint")
        if len(self.summary) > MAX_REASON_CHARS:
            raise ValueError("post-apply verification summary exceeds bound")


@dataclass(frozen=True, slots=True)
class DeliveryReport:
    attempt_number: int
    candidate_identity: str
    candidate_fingerprint: str
    destination_identity: str
    approval_id: str
    expected_baseline_fingerprint: str
    expected_baseline_capture_fingerprint: str
    pre_apply_capture_fingerprint: str | None
    expected_post_capture_fingerprint: str
    post_apply_capture_fingerprint: str | None
    outcome: DeliveryOutcome
    mutation_state: DeliveryMutationState
    applied_resources: tuple[str, ...]
    phase_evidence: tuple[str, ...]
    post_acceptance_fingerprint: str | None
    reason: str | None
    recovery_action: str | None
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError("unsupported delivery report schema")
        if self.attempt_number < 1:
            raise ValueError("delivery attempt number must be positive")
        for label, required_value in (
            ("candidate_identity", self.candidate_identity),
            ("candidate_fingerprint", self.candidate_fingerprint),
            ("destination_identity", self.destination_identity),
            ("expected_baseline_fingerprint", self.expected_baseline_fingerprint),
            ("expected_baseline_capture_fingerprint", self.expected_baseline_capture_fingerprint),
            ("expected_post_capture_fingerprint", self.expected_post_capture_fingerprint),
        ):
            require_digest(required_value, label)
        for label, optional_value in (
            ("pre_apply_capture_fingerprint", self.pre_apply_capture_fingerprint),
            ("post_apply_capture_fingerprint", self.post_apply_capture_fingerprint),
            ("post_acceptance_fingerprint", self.post_acceptance_fingerprint),
        ):
            if optional_value is not None:
                require_digest(optional_value, label)
        if _SAFE_ID.fullmatch(self.approval_id) is None:
            raise ValueError("delivery report approval_id is invalid")
        if self.reason is not None and len(self.reason) > MAX_REASON_CHARS:
            raise ValueError("delivery report reason exceeds bound")
        if self.recovery_action is not None and len(self.recovery_action) > MAX_REASON_CHARS:
            raise ValueError("delivery report recovery action exceeds bound")

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "attempt_number": self.attempt_number,
            "candidate_identity": self.candidate_identity,
            "candidate_fingerprint": self.candidate_fingerprint,
            "destination_identity": self.destination_identity,
            "approval_id": self.approval_id,
            "expected_baseline_fingerprint": self.expected_baseline_fingerprint,
            "expected_baseline_capture_fingerprint": self.expected_baseline_capture_fingerprint,
            "pre_apply_capture_fingerprint": self.pre_apply_capture_fingerprint,
            "expected_post_capture_fingerprint": self.expected_post_capture_fingerprint,
            "post_apply_capture_fingerprint": self.post_apply_capture_fingerprint,
            "outcome": self.outcome.value,
            "mutation_state": self.mutation_state.value,
            "applied_resources": list(self.applied_resources),
            "phase_evidence": list(self.phase_evidence),
            "post_acceptance_fingerprint": self.post_acceptance_fingerprint,
            "reason": self.reason,
            "recovery_action": self.recovery_action,
        }

    @classmethod
    def from_dict(cls, value: object) -> DeliveryReport:
        raw = object_dict(value, "delivery report")
        if set(raw) != _report_keys():
            raise InfobaseDeliveryError("delivery report schema is invalid")
        resources = raw["applied_resources"]
        evidence = raw["phase_evidence"]
        if (
            not isinstance(resources, list)
            or any(not isinstance(item, str) for item in resources)
            or not isinstance(evidence, list)
            or any(not isinstance(item, str) for item in evidence)
        ):
            raise InfobaseDeliveryError("delivery report arrays are invalid")
        try:
            return cls(
                attempt_number=integer(raw, "attempt_number"),
                candidate_identity=text(raw, "candidate_identity"),
                candidate_fingerprint=text(raw, "candidate_fingerprint"),
                destination_identity=text(raw, "destination_identity"),
                approval_id=text(raw, "approval_id"),
                expected_baseline_fingerprint=text(raw, "expected_baseline_fingerprint"),
                expected_baseline_capture_fingerprint=text(
                    raw, "expected_baseline_capture_fingerprint"
                ),
                pre_apply_capture_fingerprint=optional_text(raw, "pre_apply_capture_fingerprint"),
                expected_post_capture_fingerprint=text(raw, "expected_post_capture_fingerprint"),
                post_apply_capture_fingerprint=optional_text(raw, "post_apply_capture_fingerprint"),
                outcome=DeliveryOutcome(text(raw, "outcome")),
                mutation_state=DeliveryMutationState(text(raw, "mutation_state")),
                applied_resources=tuple(resources),
                phase_evidence=tuple(evidence),
                post_acceptance_fingerprint=optional_text(raw, "post_acceptance_fingerprint"),
                reason=optional_text(raw, "reason"),
                recovery_action=optional_text(raw, "recovery_action"),
                schema_version=integer(raw, "schema_version"),
            )
        except (TypeError, ValueError) as exc:
            raise InfobaseDeliveryError(f"delivery report is invalid: {exc}") from exc


class DeliveryCandidateGate(Protocol):
    def authorize_authoritative_verification(
        self,
        state: TaskState,
        plan: Plan,
    ) -> tuple[str | None, str | None]: ...


class DestinationRecapturer(Protocol):
    async def capture_fingerprint(
        self,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        controls: OperationControls,
        *,
        phase: str,
    ) -> str: ...


class DestinationPostVerifier(Protocol):
    async def verify(
        self,
        candidate: DeliveryCandidate,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        controls: OperationControls,
    ) -> PostApplyVerification: ...


class PlatformBuildResolver(Protocol):
    async def __call__(
        self,
        executable: Path,
        controls: OperationControls,
    ) -> str: ...


class InfobaseDeliveryStore:
    """Crash-conservative task-owned delivery identity/approval/attempt store."""

    def __init__(self, task_dir: Path) -> None:
        self.root = Path(task_dir).resolve(strict=False) / "delivery"

    def persist_candidate(self, candidate: DeliveryCandidate) -> Path:
        if not real_directory(self.root.parent):
            raise InfobaseDeliveryError("task directory is unavailable for delivery state")
        if not self.root.exists():
            self.root.mkdir()
        elif not real_directory(self.root):
            raise InfobaseDeliveryError("delivery state root is unsafe")
        path = self.root / _CANDIDATE_FILE
        if os.path.lexists(path):
            current = self.load_candidate()
            if current != candidate:
                raise InfobaseDeliveryError(
                    "an immutable delivery candidate is already persisted for this task"
                )
            return path
        self._write_new_json(path, candidate.to_dict())
        return path

    def load_candidate(self) -> DeliveryCandidate:
        return DeliveryCandidate.from_dict(self._read_json(self.root / _CANDIDATE_FILE))

    def persist_approval(self, approval: DeliveryApproval) -> Path:
        candidate = self.load_candidate()
        approval.assert_matches(candidate)
        path = self.root / _APPROVAL_FILE
        if os.path.lexists(path):
            current = self.load_approval()
            if current != approval:
                raise InfobaseDeliveryError(
                    "an immutable delivery approval is already persisted for this candidate"
                )
            return path
        self._write_new_json(path, approval.to_dict())
        return path

    def load_approval(self) -> DeliveryApproval:
        approval = DeliveryApproval.from_dict(self._read_json(self.root / _APPROVAL_FILE))
        approval.assert_matches(self.load_candidate())
        return approval

    def reports(self) -> tuple[DeliveryReport, ...]:
        if os.path.lexists(self.root) and not real_directory(self.root):
            raise InfobaseDeliveryError("delivery state root is unsafe")
        root = self.root / _REPORTS_DIR
        if not root.exists():
            return ()
        if not real_directory(root):
            raise InfobaseDeliveryError("delivery reports directory is unsafe")
        reports: list[DeliveryReport] = []
        for path in sorted(root.iterdir()):
            if re.fullmatch(r"attempt-\d{4}\.json", path.name) is None:
                raise InfobaseDeliveryError("delivery reports directory contains unknown state")
            reports.append(DeliveryReport.from_dict(self._read_json(path)))
        for index, report in enumerate(reports, start=1):
            if report.attempt_number != index:
                raise InfobaseDeliveryError("delivery attempt history is not contiguous")
        return tuple(reports)

    def persist_report(self, report: DeliveryReport) -> Path:
        reports = self.reports()
        if report.attempt_number != len(reports) + 1:
            raise InfobaseDeliveryError("delivery report attempt number is stale")
        root = self.root / _REPORTS_DIR
        if not root.exists():
            root.mkdir()
        path = root / f"attempt-{report.attempt_number:04d}.json"
        self._write_new_json(path, report.to_dict())
        return path

    def begin_attempt(
        self,
        attempt_number: int,
        candidate: DeliveryCandidate,
        approval: DeliveryApproval,
    ) -> None:
        """Reserve before external work; an unreported reservation is never replayable."""

        if self.assert_retry_permitted() != attempt_number:
            raise InfobaseDeliveryError("delivery attempt reservation is stale")
        if not real_directory(self.root):
            raise InfobaseDeliveryError("delivery state root is unsafe")
        root = self.root / f"attempt-{attempt_number:04d}"
        try:
            root.mkdir()
        except OSError as exc:
            raise InfobaseDeliveryError(
                "delivery attempt is already reserved or cannot be persisted"
            ) from exc
        # A crash even before intent.json is written leaves the exclusive directory.
        # Keep that directory on every error: absence of a report means UNKNOWN.
        self._write_new_json(
            root / "intent.json",
            {
                "schema_version": SCHEMA_VERSION,
                "attempt_number": attempt_number,
                "candidate_identity": candidate.fingerprint,
                "approval_id": approval.approval_id,
            },
        )

    def assert_retry_permitted(self) -> int:
        reports = self.reports()
        attempt = len(reports) + 1
        if os.path.lexists(self.root / f"attempt-{attempt:04d}"):
            raise InfobaseDeliveryError(
                "delivery has an unfinished non-replayable attempt; reconcile destination state"
            )
        if not reports:
            return attempt
        last = reports[-1]
        if not (
            last.outcome is DeliveryOutcome.FAILED
            and last.mutation_state is DeliveryMutationState.NOT_MUTATED
        ):
            raise InfobaseDeliveryError(
                "delivery already reached a non-replayable terminal/ambiguous mutation state"
            )
        return last.attempt_number + 1

    @staticmethod
    def _read_json(path: Path) -> object:
        if not real_directory(path.parent):
            raise InfobaseDeliveryError("delivery state parent is unavailable or unsafe")
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or _link_like(info):
                raise InfobaseDeliveryError("delivery state file is unsafe")
            return json.loads(path.read_text(encoding="utf-8"))
        except InfobaseDeliveryError:
            raise
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise InfobaseDeliveryError("delivery state file is unavailable or corrupt") from exc

    @staticmethod
    def _write_new_json(path: Path, payload: object) -> None:
        if os.path.lexists(path):
            raise InfobaseDeliveryError("refusing to overwrite immutable delivery state")
        if not real_directory(path.parent):
            raise InfobaseDeliveryError("delivery state parent is unavailable or unsafe")
        temp = path.parent / f".{path.name}.{uuid4().hex}.tmp"
        data = (
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        try:
            with temp.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temp, path, follow_symlinks=False)
        except OSError as exc:
            raise InfobaseDeliveryError("cannot persist delivery state") from exc
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


def fingerprint_json(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def require_digest(value: str, label: str) -> None:
    if _SHA256.fullmatch(value) is None:
        raise ValueError(f"{label} must be a lowercase SHA-256")


def real_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not _link_like(info)


def _link_like(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    )


def object_dict(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise InfobaseDeliveryError(f"{label} must be an object")
    return cast(dict[str, object], value)


def text(value: dict[str, object], key: str) -> str:
    raw = value.get(key)
    if not isinstance(raw, str) or not raw:
        raise InfobaseDeliveryError(f"{key} must be non-empty text")
    return raw


def optional_text(value: dict[str, object], key: str) -> str | None:
    raw = value.get(key)
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise InfobaseDeliveryError(f"{key} must be text or null")
    return raw


def integer(value: dict[str, object], key: str) -> int:
    raw = value.get(key)
    if not isinstance(raw, int) or isinstance(raw, bool):
        raise InfobaseDeliveryError(f"{key} must be an integer")
    return raw


def bounded(value: str | None) -> str | None:
    if value is None:
        return None
    compact = " ".join(value.split())
    return compact[:MAX_REASON_CHARS] if compact else None


def _candidate_keys() -> set[str]:
    return {
        "schema_version",
        "task_id",
        "plan_id",
        "plan_revision",
        "plan_sha256",
        "candidate_fingerprint",
        "destination_identity",
        "baseline_fingerprint",
        "baseline_capture_fingerprint",
        "platform_build",
        "mutation_target",
        "extension_name",
        "source_fingerprint",
        "changed_resources",
        "diff_patch_sha256",
        "diff_stats_sha256",
        "acceptance_evidence_fingerprint",
        "authoritative_verification_fingerprint",
        "final_review_pass_id",
        "final_review_pass_fingerprint",
        "expected_post_capture_fingerprint",
    }


def _report_keys() -> set[str]:
    return {
        "schema_version",
        "attempt_number",
        "candidate_identity",
        "candidate_fingerprint",
        "destination_identity",
        "approval_id",
        "expected_baseline_fingerprint",
        "expected_baseline_capture_fingerprint",
        "pre_apply_capture_fingerprint",
        "expected_post_capture_fingerprint",
        "post_apply_capture_fingerprint",
        "outcome",
        "mutation_state",
        "applied_resources",
        "phase_evidence",
        "post_acceptance_fingerprint",
        "reason",
        "recovery_action",
    }
