from __future__ import annotations

import hashlib
import json
import locale
import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol, cast
from uuid import uuid4

from agent._planner_identity import canonical_plan_digest
from agent._planner_types import Plan
from agent.change_policy import MutationTarget
from agent.state import CriterionResult, EvidenceKind, EvidenceRef, TaskState, TaskStatus, VerificationKind
from integrations.effective_configuration import EffectiveConfigurationError, source_tree_fingerprint
from integrations.infobase_extension_state import create_product_infobase_intake
from integrations.infobase_intake import (
    InfobaseCredentials,
    InfobaseIntakeError,
    InfobaseIntakeSettings,
    InfobasePurpose,
    SelectedInfobase,
)
from integrations.infobase_runtime import PreparedInfobaseRuntimeInput
from integrations.onec_cli.process import (
    AsyncOwnedProcessRunner,
    ProcessRequest,
    ProcessRunner,
    ProcessStartupError,
)
from integrations.runtime_platform_version import (
    PlatformVersionAttestationError,
    attest_onec_platform_build,
)
from tools.onec import DEFAULT_CONTROLS, OperationControls
from tools.workspace import Workspace

_SCHEMA_VERSION = 1
_CANDIDATE_FILE = "candidate.json"
_APPROVAL_FILE = "approval.json"
_REPORTS_DIR = "reports"
_REVIEW_DECISION_SOURCE = "agent.final-review.decision"
_AUTHORITATIVE_INVOCATION_SOURCE = "agent.authoritative-verification.invocation"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}")
_MAX_REASON_CHARS = 512
_MAX_PATCH_CHARS = 2_000_000
_POST_RUNTIME_KINDS = frozenset({VerificationKind.ENTERPRISE, VerificationKind.CUSTOM})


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
    schema_version: int = _SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != _SCHEMA_VERSION:
            raise ValueError("unsupported delivery candidate schema")
        for label, value in (
            ("task_id", self.task_id),
            ("plan_id", self.plan_id),
            ("platform_build", self.platform_build),
            ("mutation_target", self.mutation_target),
            ("final_review_pass_id", self.final_review_pass_id),
        ):
            if not isinstance(value, str) or not value.strip():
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
            _require_digest(value, label)
        if self.plan_revision < 1:
            raise ValueError("delivery candidate plan revision must be positive")
        if self.mutation_target not in {
            MutationTarget.BASE_CONFIGURATION.value,
            MutationTarget.EXTENSION.value,
        }:
            raise ValueError("delivery candidate mutation target is unsupported")
        if self.mutation_target == MutationTarget.EXTENSION.value:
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
        return _fingerprint_json(self.to_dict())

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
        raw = _object(value, "delivery candidate")
        if set(raw) != set(_candidate_keys()):
            raise InfobaseDeliveryError("delivery candidate schema is invalid")
        changed = raw["changed_resources"]
        if not isinstance(changed, list) or any(not isinstance(item, str) for item in changed):
            raise InfobaseDeliveryError("delivery candidate changed resources are invalid")
        extension_name = raw["extension_name"]
        if extension_name is not None and not isinstance(extension_name, str):
            raise InfobaseDeliveryError("delivery candidate extension_name is invalid")
        try:
            return cls(
                task_id=_text(raw, "task_id"),
                plan_id=_text(raw, "plan_id"),
                plan_revision=_integer(raw, "plan_revision"),
                plan_sha256=_text(raw, "plan_sha256"),
                candidate_fingerprint=_text(raw, "candidate_fingerprint"),
                destination_identity=_text(raw, "destination_identity"),
                baseline_fingerprint=_text(raw, "baseline_fingerprint"),
                baseline_capture_fingerprint=_text(raw, "baseline_capture_fingerprint"),
                platform_build=_text(raw, "platform_build"),
                mutation_target=_text(raw, "mutation_target"),
                extension_name=extension_name,
                source_fingerprint=_text(raw, "source_fingerprint"),
                changed_resources=tuple(changed),
                diff_patch_sha256=_text(raw, "diff_patch_sha256"),
                diff_stats_sha256=_text(raw, "diff_stats_sha256"),
                acceptance_evidence_fingerprint=_text(raw, "acceptance_evidence_fingerprint"),
                authoritative_verification_fingerprint=_text(
                    raw, "authoritative_verification_fingerprint"
                ),
                final_review_pass_id=_text(raw, "final_review_pass_id"),
                final_review_pass_fingerprint=_text(raw, "final_review_pass_fingerprint"),
                expected_post_capture_fingerprint=_text(raw, "expected_post_capture_fingerprint"),
                schema_version=_integer(raw, "schema_version"),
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
    schema_version: int = _SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != _SCHEMA_VERSION:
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
            _require_digest(value, label)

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
        raw = _object(value, "delivery approval")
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
                approval_id=_text(raw, "approval_id"),
                approved_at=_text(raw, "approved_at"),
                task_id=_text(raw, "task_id"),
                candidate_identity=_text(raw, "candidate_identity"),
                candidate_fingerprint=_text(raw, "candidate_fingerprint"),
                destination_identity=_text(raw, "destination_identity"),
                baseline_fingerprint=_text(raw, "baseline_fingerprint"),
                schema_version=_integer(raw, "schema_version"),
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
        _require_digest(self.evidence_fingerprint, "post-apply evidence_fingerprint")
        if len(self.summary) > _MAX_REASON_CHARS:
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
    schema_version: int = _SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != _SCHEMA_VERSION:
            raise ValueError("unsupported delivery report schema")
        if self.attempt_number < 1:
            raise ValueError("delivery attempt number must be positive")
        for label, value in (
            ("candidate_identity", self.candidate_identity),
            ("candidate_fingerprint", self.candidate_fingerprint),
            ("destination_identity", self.destination_identity),
            ("expected_baseline_fingerprint", self.expected_baseline_fingerprint),
            ("expected_baseline_capture_fingerprint", self.expected_baseline_capture_fingerprint),
            ("expected_post_capture_fingerprint", self.expected_post_capture_fingerprint),
        ):
            _require_digest(value, label)
        for label, value in (
            ("pre_apply_capture_fingerprint", self.pre_apply_capture_fingerprint),
            ("post_apply_capture_fingerprint", self.post_apply_capture_fingerprint),
            ("post_acceptance_fingerprint", self.post_acceptance_fingerprint),
        ):
            if value is not None:
                _require_digest(value, label)
        if _SAFE_ID.fullmatch(self.approval_id) is None:
            raise ValueError("delivery report approval_id is invalid")
        if self.reason is not None and len(self.reason) > _MAX_REASON_CHARS:
            raise ValueError("delivery report reason exceeds bound")
        if self.recovery_action is not None and len(self.recovery_action) > _MAX_REASON_CHARS:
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
        raw = _object(value, "delivery report")
        expected = {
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
        if set(raw) != expected:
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
                attempt_number=_integer(raw, "attempt_number"),
                candidate_identity=_text(raw, "candidate_identity"),
                candidate_fingerprint=_text(raw, "candidate_fingerprint"),
                destination_identity=_text(raw, "destination_identity"),
                approval_id=_text(raw, "approval_id"),
                expected_baseline_fingerprint=_text(raw, "expected_baseline_fingerprint"),
                expected_baseline_capture_fingerprint=_text(
                    raw, "expected_baseline_capture_fingerprint"
                ),
                pre_apply_capture_fingerprint=_optional_text(
                    raw, "pre_apply_capture_fingerprint"
                ),
                expected_post_capture_fingerprint=_text(
                    raw, "expected_post_capture_fingerprint"
                ),
                post_apply_capture_fingerprint=_optional_text(
                    raw, "post_apply_capture_fingerprint"
                ),
                outcome=DeliveryOutcome(_text(raw, "outcome")),
                mutation_state=DeliveryMutationState(_text(raw, "mutation_state")),
                applied_resources=tuple(resources),
                phase_evidence=tuple(evidence),
                post_acceptance_fingerprint=_optional_text(
                    raw, "post_acceptance_fingerprint"
                ),
                reason=_optional_text(raw, "reason"),
                recovery_action=_optional_text(raw, "recovery_action"),
                schema_version=_integer(raw, "schema_version"),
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
        if not _real_directory(self.root.parent):
            raise InfobaseDeliveryError("task directory is unavailable for delivery state")
        if not self.root.exists():
            self.root.mkdir()
        elif not _real_directory(self.root):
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
        root = self.root / _REPORTS_DIR
        if not root.exists():
            return ()
        if not _real_directory(root):
            raise InfobaseDeliveryError("delivery reports directory is unsafe")
        items: list[DeliveryReport] = []
        for path in sorted(root.iterdir()):
            if not re.fullmatch(r"attempt-\d{4}\.json", path.name):
                raise InfobaseDeliveryError("delivery reports directory contains unknown state")
            items.append(DeliveryReport.from_dict(self._read_json(path)))
        for index, report in enumerate(items, start=1):
            if report.attempt_number != index:
                raise InfobaseDeliveryError("delivery attempt history is not contiguous")
        return tuple(items)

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

    def assert_retry_permitted(self) -> int:
        reports = self.reports()
        if not reports:
            return 1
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
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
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
        if not _real_directory(path.parent):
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
            os.replace(temp, path)
        except OSError as exc:
            raise InfobaseDeliveryError("cannot persist delivery state") from exc
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


class ProductDestinationRecapturer:
    """Recapture the same selected DEV/TEST through the #97 product intake path."""

    def __init__(
        self,
        onec_executable: Path,
        work_root: Path,
        evidence_root: Path,
        *,
        runner: ProcessRunner | None = None,
    ) -> None:
        self._onec_executable = Path(onec_executable)
        self._work_root = Path(work_root)
        self._evidence_root = Path(evidence_root)
        self._runner = runner or AsyncOwnedProcessRunner()

    async def capture_fingerprint(
        self,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        controls: OperationControls,
        *,
        phase: str,
    ) -> str:
        token = uuid4().hex
        self._work_root.mkdir(parents=True, exist_ok=True)
        self._evidence_root.mkdir(parents=True, exist_ok=True)
        settings = InfobaseIntakeSettings(
            self._onec_executable,
            self._work_root / f"{phase}-{token}",
            self._evidence_root / f"{phase}-{token}",
        )
        intake = create_product_infobase_intake(settings, runner=self._runner)
        try:
            capture = await intake.prepare(selected, credentials, controls)
            fingerprint = capture.capture_fingerprint
        except BaseException as exc:
            try:
                intake.cleanup()
            except (InfobaseIntakeError, OSError) as cleanup_exc:
                exc.add_note(f"delivery recapture cleanup also failed: {type(cleanup_exc).__name__}")
            raise
        intake.cleanup()
        return fingerprint


@dataclass(frozen=True, slots=True)
class _PhaseResult:
    succeeded: bool
    mutated: bool
    unknown: bool
    evidence_fingerprint: str
    reason: str | None = None


class InfobaseDeliveryService:
    """Deterministic, model-free explicit apply back to one bound selected DEV/TEST."""

    def __init__(
        self,
        *,
        state: TaskState,
        plan: Plan,
        gate: DeliveryCandidateGate,
        workspace: Workspace,
        prepared: PreparedInfobaseRuntimeInput,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        mutation_target: MutationTarget,
        extension_name: str,
        onec_executable: Path,
        store: InfobaseDeliveryStore,
        evidence_root: Path,
        runner: ProcessRunner | None = None,
        recapturer: DestinationRecapturer | None = None,
        post_verifier: DestinationPostVerifier | None = None,
        platform_build_resolver: PlatformBuildResolver = attest_onec_platform_build,
    ) -> None:
        self._state = state
        self._plan = plan
        self._gate = gate
        self._workspace = workspace
        self._prepared = prepared
        self._selected = selected
        self._credentials = credentials
        self._mutation_target = mutation_target
        self._extension_name = extension_name
        self._onec_executable = Path(onec_executable)
        self._store = store
        self._evidence_root = Path(evidence_root)
        self._runner = runner or AsyncOwnedProcessRunner()
        self._recapturer = recapturer or ProductDestinationRecapturer(
            self._onec_executable,
            store.root / "recapture",
            self._evidence_root / "recapture",
            runner=self._runner,
        )
        self._post_verifier = post_verifier
        self._platform_build_resolver = platform_build_resolver

    def prepare_candidate(self) -> DeliveryCandidate:
        candidate = build_delivery_candidate(
            self._state,
            self._plan,
            self._gate,
            self._workspace,
            self._prepared,
            self._selected,
            mutation_target=self._mutation_target,
            extension_name=self._extension_name,
        )
        self._store.persist_candidate(candidate)
        return candidate

    def record_approval(self, approval: DeliveryApproval) -> None:
        self._store.persist_approval(approval)

    async def apply(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> DeliveryReport:
        attempt = self._store.assert_retry_permitted()
        candidate = self._store.load_candidate()
        approval = self._store.load_approval()
        approval.assert_matches(candidate)

        current = build_delivery_candidate(
            self._state,
            self._plan,
            self._gate,
            self._workspace,
            self._prepared,
            self._selected,
            mutation_target=self._mutation_target,
            extension_name=self._extension_name,
        )
        if current.fingerprint != candidate.fingerprint:
            return self._persist_report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.BLOCKED,
                DeliveryMutationState.NOT_MUTATED,
                reason="verified candidate changed after approval",
                recovery="Prepare and explicitly approve a new delivery candidate.",
            )

        try:
            build = await self._platform_build_resolver(self._onec_executable, controls)
        except (PlatformVersionAttestationError, OSError, ValueError) as exc:
            return self._persist_report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.FAILED,
                DeliveryMutationState.NOT_MUTATED,
                reason=f"cannot attest delivery 1C platform build: {type(exc).__name__}",
                recovery="Correct the 1C environment and explicitly retry the same approval.",
            )
        if build != candidate.platform_build:
            return self._persist_report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.BLOCKED,
                DeliveryMutationState.NOT_MUTATED,
                reason="1C platform build changed since candidate verification",
                recovery="Start a new task against the current selected DEV/TEST environment.",
            )

        try:
            pre = await self._recapturer.capture_fingerprint(
                self._selected,
                self._credentials,
                controls,
                phase=f"attempt-{attempt}-pre",
            )
        except (InfobaseIntakeError, OSError, ValueError) as exc:
            return self._persist_report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.FAILED,
                DeliveryMutationState.NOT_MUTATED,
                reason=f"pre-apply destination recapture failed: {type(exc).__name__}",
                recovery="Correct the connection/environment and explicitly retry the same approval.",
            )
        if pre != candidate.baseline_capture_fingerprint:
            return self._persist_report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.BLOCKED,
                DeliveryMutationState.NOT_MUTATED,
                pre=pre,
                reason="selected DEV/TEST destination changed since task baseline capture",
                recovery="Start a new task against the current destination state.",
            )

        source_root = _selected_source_root(self._workspace, self._mutation_target)
        phase_evidence: list[str] = []
        load = await self._designer_phase("load", source_root, attempt, controls, mutating=True)
        phase_evidence.append(load.evidence_fingerprint)
        if not load.succeeded:
            if load.unknown:
                outcome = DeliveryOutcome.UNKNOWN
                mutation = DeliveryMutationState.UNKNOWN
                recovery = "Reconcile the destination before any new Apply."
            elif load.mutated:
                outcome = DeliveryOutcome.PARTIAL
                mutation = DeliveryMutationState.MUTATED
                recovery = "Reconcile the destination before any new Apply."
            else:
                outcome = DeliveryOutcome.FAILED
                mutation = DeliveryMutationState.NOT_MUTATED
                recovery = "Correct the 1C environment and explicitly retry the same approval."
            return self._persist_report(
                candidate,
                approval,
                attempt,
                outcome,
                mutation,
                pre=pre,
                phase_evidence=phase_evidence,
                reason=load.reason,
                recovery=recovery,
            )

        check = await self._designer_phase("check", source_root, attempt, controls, mutating=False)
        phase_evidence.append(check.evidence_fingerprint)
        if not check.succeeded:
            return self._persist_report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.PARTIAL,
                DeliveryMutationState.MUTATED,
                pre=pre,
                phase_evidence=phase_evidence,
                reason=check.reason or "post-load CheckConfig failed",
                recovery="Reconcile the selected DEV/TEST destination before another Apply.",
            )

        update = await self._designer_phase("update", source_root, attempt, controls, mutating=True)
        phase_evidence.append(update.evidence_fingerprint)
        if not update.succeeded:
            return self._persist_report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.UNKNOWN if update.unknown else DeliveryOutcome.PARTIAL,
                (
                    DeliveryMutationState.UNKNOWN
                    if update.unknown
                    else DeliveryMutationState.MUTATED
                ),
                pre=pre,
                phase_evidence=phase_evidence,
                reason=update.reason,
                recovery="Reconcile the selected DEV/TEST destination before another Apply.",
            )

        final_check = await self._designer_phase(
            "post-check", source_root, attempt, controls, mutating=False
        )
        phase_evidence.append(final_check.evidence_fingerprint)
        if not final_check.succeeded:
            return self._persist_report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.PARTIAL,
                DeliveryMutationState.MUTATED,
                pre=pre,
                phase_evidence=phase_evidence,
                reason=final_check.reason or "post-update CheckConfig failed",
                recovery="Inspect post-apply evidence and reconcile before another Apply.",
            )

        try:
            post = await self._recapturer.capture_fingerprint(
                self._selected,
                self._credentials,
                controls,
                phase=f"attempt-{attempt}-post",
            )
        except (InfobaseIntakeError, OSError, ValueError) as exc:
            return self._persist_report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.PARTIAL,
                DeliveryMutationState.MUTATED,
                pre=pre,
                phase_evidence=phase_evidence,
                reason=f"post-apply destination recapture failed: {type(exc).__name__}",
                recovery="Reconcile destination state before any further Apply.",
            )
        if post != candidate.expected_post_capture_fingerprint:
            return self._persist_report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.PARTIAL,
                DeliveryMutationState.MUTATED,
                pre=pre,
                post=post,
                phase_evidence=phase_evidence,
                reason="post-apply destination fingerprint does not match exact verified candidate",
                recovery="Reconcile destination state; do not replay Apply blindly.",
            )

        post_acceptance: str | None = None
        if _requires_post_runtime_acceptance(self._state):
            if self._post_verifier is None:
                return self._persist_report(
                    candidate,
                    approval,
                    attempt,
                    DeliveryOutcome.PARTIAL,
                    DeliveryMutationState.MUTATED,
                    pre=pre,
                    post=post,
                    phase_evidence=phase_evidence,
                    reason="required Enterprise/custom post-apply acceptance is unavailable",
                    recovery="Run the required destination acceptance before reporting delivery PASS.",
                )
            try:
                verification = await self._post_verifier.verify(
                    candidate,
                    self._selected,
                    self._credentials,
                    controls,
                )
            except (OSError, ValueError, RuntimeError) as exc:
                return self._persist_report(
                    candidate,
                    approval,
                    attempt,
                    DeliveryOutcome.PARTIAL,
                    DeliveryMutationState.MUTATED,
                    pre=pre,
                    post=post,
                    phase_evidence=phase_evidence,
                    reason=f"post-apply acceptance failed to execute: {type(exc).__name__}",
                    recovery="Review retained evidence and reconcile before another Apply.",
                )
            post_acceptance = verification.evidence_fingerprint
            if not verification.passed:
                return self._persist_report(
                    candidate,
                    approval,
                    attempt,
                    DeliveryOutcome.PARTIAL,
                    DeliveryMutationState.MUTATED,
                    pre=pre,
                    post=post,
                    phase_evidence=phase_evidence,
                    post_acceptance=post_acceptance,
                    reason=verification.summary or "required post-apply acceptance failed",
                    recovery="Review destination behavior and retained evidence; do not replay blindly.",
                )

        return self._persist_report(
            candidate,
            approval,
            attempt,
            DeliveryOutcome.APPLIED,
            DeliveryMutationState.MUTATED,
            pre=pre,
            post=post,
            phase_evidence=phase_evidence,
            post_acceptance=post_acceptance,
        )

    async def _designer_phase(
        self,
        phase: str,
        source_root: Path,
        attempt: int,
        controls: OperationControls,
        *,
        mutating: bool,
    ) -> _PhaseResult:
        run_root = self._evidence_root / f"attempt-{attempt}" / phase
        try:
            run_root.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            return _PhaseResult(
                False,
                False,
                False,
                _fingerprint_json({"phase": phase, "startup": type(exc).__name__}),
                "cannot create delivery evidence directory",
            )
        log_path = run_root / "onec.log"
        result_path = run_root / "onec.result"
        semantic = _designer_semantic_arguments(
            phase,
            self._selected,
            self._credentials,
            source_root,
            self._mutation_target,
            self._extension_name,
            log_path,
            result_path,
        )
        try:
            command_file = _stage_designer_command(semantic)
        except InfobaseDeliveryError:
            return _PhaseResult(
                False,
                False,
                False,
                _phase_evidence_fingerprint(phase, log_path, result_path, "command-stage-failed"),
                "cannot stage transient 1C Designer delivery command",
            )
        outcome = None
        cleanup_failed = False
        try:
            try:
                outcome = await self._runner.run(
                    ProcessRequest(
                        self._onec_executable,
                        ("/@", str(command_file)),
                        cwd=source_root,
                    ),
                    controls,
                )
            except ProcessStartupError:
                return _PhaseResult(
                    False,
                    False,
                    False,
                    _phase_evidence_fingerprint(phase, log_path, result_path, "startup-failed"),
                    "1C Designer process could not start",
                )
        finally:
            try:
                _cleanup_transient(command_file)
            except InfobaseDeliveryError:
                cleanup_failed = True

        assert outcome is not None
        evidence = _phase_evidence_fingerprint(
            phase,
            log_path,
            result_path,
            (
                f"started={outcome.started};exit={outcome.exit_code};"
                f"timeout={outcome.timed_out};cancelled={outcome.cancelled};"
                f"termination={outcome.termination_confirmed};cleanup_failed={cleanup_failed}"
            ),
        )
        if outcome.cancelled or outcome.timed_out or not outcome.termination_confirmed:
            unknown = mutating and outcome.started
            return _PhaseResult(
                False,
                False,
                unknown,
                evidence,
                "1C Designer delivery phase did not terminate with an authoritative result",
            )
        native = _native_result(result_path)
        succeeded = outcome.started and outcome.exit_code == 0 and native == 0
        if succeeded and not cleanup_failed:
            return _PhaseResult(True, mutating, False, evidence)
        if succeeded and cleanup_failed:
            return _PhaseResult(
                False,
                mutating,
                False,
                evidence,
                "delivery phase succeeded but transient command cleanup failed",
            )
        unknown = mutating and outcome.started
        return _PhaseResult(
            False,
            False,
            unknown,
            evidence,
            "1C Designer delivery phase failed without an authoritative successful result",
        )

    def _persist_report(
        self,
        candidate: DeliveryCandidate,
        approval: DeliveryApproval,
        attempt: int,
        outcome: DeliveryOutcome,
        mutation: DeliveryMutationState,
        *,
        pre: str | None = None,
        post: str | None = None,
        phase_evidence: list[str] | tuple[str, ...] = (),
        post_acceptance: str | None = None,
        reason: str | None = None,
        recovery: str | None = None,
    ) -> DeliveryReport:
        report = DeliveryReport(
            attempt_number=attempt,
            candidate_identity=candidate.fingerprint,
            candidate_fingerprint=candidate.candidate_fingerprint,
            destination_identity=candidate.destination_identity,
            approval_id=approval.approval_id,
            expected_baseline_fingerprint=candidate.baseline_fingerprint,
            expected_baseline_capture_fingerprint=candidate.baseline_capture_fingerprint,
            pre_apply_capture_fingerprint=pre,
            expected_post_capture_fingerprint=candidate.expected_post_capture_fingerprint,
            post_apply_capture_fingerprint=post,
            outcome=outcome,
            mutation_state=mutation,
            applied_resources=(
                candidate.changed_resources
                if mutation is DeliveryMutationState.MUTATED
                else ()
            ),
            phase_evidence=tuple(phase_evidence),
            post_acceptance_fingerprint=post_acceptance,
            reason=_bounded(reason),
            recovery_action=_bounded(recovery),
        )
        self._store.persist_report(report)
        return report


def build_delivery_candidate(
    state: TaskState,
    plan: Plan,
    gate: DeliveryCandidateGate,
    workspace: Workspace,
    prepared: PreparedInfobaseRuntimeInput,
    selected: SelectedInfobase,
    *,
    mutation_target: MutationTarget,
    extension_name: str,
) -> DeliveryCandidate:
    """Build the immutable candidate only from the fully verified current task state."""

    if state.status is not TaskStatus.COMPLETED:
        raise InfobaseDeliveryError("Apply is unavailable until the task is fully VERIFIED")
    if selected.purpose is not InfobasePurpose.DEV_TEST:
        raise InfobaseDeliveryError("Alpha delivery accepts only the selected DEV/TEST infobase")
    if selected.destination_identity != prepared.capture.destination_identity:
        raise InfobaseDeliveryError("delivery destination differs from the task-start selection")
    if Path(os.path.realpath(workspace.root)) != prepared.workspace_root:
        raise InfobaseDeliveryError("delivery workspace differs from the #97 prepared runtime input")
    if state.task_id != plan.task_id:
        raise InfobaseDeliveryError("delivery plan belongs to a different task")
    if not state.plan_revisions:
        raise InfobaseDeliveryError("verified task has no durable plan provenance")
    latest_plan = state.plan_revisions[-1]
    if latest_plan.plan_id != plan.plan_id or latest_plan.revision != plan.revision:
        raise InfobaseDeliveryError("delivery plan is not the latest durable plan revision")
    required = tuple(item for item in state.acceptance_criteria if item.required)
    if any(item.result is not CriterionResult.PASSED for item in required):
        raise InfobaseDeliveryError("Apply requires all mandatory acceptance criteria to pass")

    binding, reason = gate.authorize_authoritative_verification(state, plan)
    if binding is None:
        raise InfobaseDeliveryError(
            "Apply requires the current exact-candidate review binding: " + (reason or "unavailable")
        )
    _require_digest(binding, "current candidate binding")

    review_pass = next(
        (
            item
            for item in reversed(state.evidence)
            if item.source == _REVIEW_DECISION_SOURCE and item.evidence_id.endswith(":pass")
        ),
        None,
    )
    if review_pass is None:
        raise InfobaseDeliveryError("Apply requires a durable final-review PASS identity")

    authoritative = tuple(
        item
        for item in state.evidence
        if item.source == _AUTHORITATIVE_INVOCATION_SOURCE
        and item.artifact_ref is not None
        and item.artifact_ref.startswith(
            f"authoritative-verification:sha256:{binding}:invocation:"
        )
    )
    if not authoritative:
        raise InfobaseDeliveryError(
            "Apply requires authoritative verification evidence for the exact current candidate"
        )

    acceptance = _required_acceptance_evidence(state)
    task_diff = workspace.diff(
        workspace.create_task_baseline(),
        max_patch_chars=_MAX_PATCH_CHARS,
    )
    if not task_diff.stats:
        raise InfobaseDeliveryError("delivery candidate has no cumulative task changes")
    changed = tuple(sorted(item.path.value for item in task_diff.stats))
    source_root = _selected_source_root(workspace, mutation_target)
    try:
        source_fingerprint = source_tree_fingerprint(source_root)
    except EffectiveConfigurationError as exc:
        raise InfobaseDeliveryError("verified delivery source is unavailable or unsafe") from exc

    expected_post = _expected_post_capture_fingerprint(
        prepared,
        mutation_target,
        source_fingerprint,
        extension_name,
    )
    stats_payload = [
        {
            "path": item.path.value,
            "kind": item.kind.value,
            "added_lines": item.added_lines,
            "removed_lines": item.removed_lines,
            "before_size": item.before_size,
            "after_size": item.after_size,
        }
        for item in task_diff.stats
    ]
    return DeliveryCandidate(
        task_id=state.task_id,
        plan_id=plan.plan_id,
        plan_revision=plan.revision,
        plan_sha256=canonical_plan_digest(plan),
        candidate_fingerprint=binding,
        destination_identity=selected.destination_identity,
        baseline_fingerprint=prepared.baseline_fingerprint,
        baseline_capture_fingerprint=prepared.capture.capture_fingerprint,
        platform_build=prepared.platform_build,
        mutation_target=mutation_target.value,
        extension_name=(extension_name if mutation_target is MutationTarget.EXTENSION else None),
        source_fingerprint=source_fingerprint,
        changed_resources=changed,
        diff_patch_sha256=hashlib.sha256(task_diff.patch.encode("utf-8")).hexdigest(),
        diff_stats_sha256=_fingerprint_json(stats_payload),
        acceptance_evidence_fingerprint=_fingerprint_evidence(acceptance),
        authoritative_verification_fingerprint=_fingerprint_evidence(authoritative),
        final_review_pass_id=review_pass.evidence_id,
        final_review_pass_fingerprint=_fingerprint_evidence((review_pass,)),
        expected_post_capture_fingerprint=expected_post,
    )


def _required_acceptance_evidence(state: TaskState) -> tuple[EvidenceRef, ...]:
    by_id = {item.evidence_id: item for item in state.evidence}
    selected: list[EvidenceRef] = []
    seen: set[str] = set()
    for criterion in state.acceptance_criteria:
        if not criterion.required:
            continue
        if criterion.result is not CriterionResult.PASSED:
            raise InfobaseDeliveryError("required acceptance criterion is not passed")
        for evidence_id in criterion.evidence_ids:
            item = by_id.get(evidence_id)
            if (
                item is None
                or item.kind is not EvidenceKind.ACCEPTANCE
                or item.criterion_id != criterion.criterion_id
                or item.criterion_revision != criterion.revision
                or item.verification_kind is not criterion.verification_kind
            ):
                raise InfobaseDeliveryError("required acceptance evidence is missing or stale")
            if evidence_id not in seen:
                selected.append(item)
                seen.add(evidence_id)
    return tuple(sorted(selected, key=lambda item: item.evidence_id))


def _fingerprint_evidence(items: tuple[EvidenceRef, ...]) -> str:
    payload = [
        {
            "evidence_id": item.evidence_id,
            "kind": item.kind.value,
            "source": item.source,
            "artifact_ref": item.artifact_ref,
            "criterion_id": item.criterion_id,
            "criterion_revision": item.criterion_revision,
            "verification_kind": (
                None if item.verification_kind is None else item.verification_kind.value
            ),
            "authoritative": item.authoritative,
            "observation_summary": item.observation_summary,
        }
        for item in items
    ]
    return _fingerprint_json(payload)


def _requires_post_runtime_acceptance(state: TaskState) -> bool:
    return any(
        item.required and item.verification_kind in _POST_RUNTIME_KINDS
        for item in state.acceptance_criteria
    )


def _selected_source_root(workspace: Workspace, target: MutationTarget) -> Path:
    if target is MutationTarget.BASE_CONFIGURATION:
        return workspace.root
    extension_root = getattr(workspace, "extension_root", None)
    if not isinstance(extension_root, Path):
        raise InfobaseDeliveryError(
            "extension delivery requires the exact task-owned extension workspace"
        )
    return extension_root


def _expected_post_capture_fingerprint(
    prepared: PreparedInfobaseRuntimeInput,
    target: MutationTarget,
    source_fingerprint: str,
    extension_name: str,
) -> str:
    extensions = [item.manifest_payload() for item in prepared.capture.extensions]
    if target is MutationTarget.BASE_CONFIGURATION:
        base = source_fingerprint
    else:
        base = prepared.capture.base_source_fingerprint
        if any(
            cast(str, item["name"]).casefold() == extension_name.casefold()
            for item in extensions
        ):
            raise InfobaseDeliveryError(
                "task-owned delivery extension collides with captured destination extension"
            )
        extensions.append(
            {
                "name": extension_name,
                "source_origin": f"selected-infobase-extension:{extension_name}",
                "source_revision": source_fingerprint,
                "source_fingerprint": source_fingerprint,
                "active": True,
                "safe_mode": True,
            }
        )
        extensions.sort(
            key=lambda item: (
                cast(str, item["name"]).casefold(),
                cast(str, item["name"]),
            )
        )
    return _fingerprint_json(
        {
            "destination_identity": prepared.capture.destination_identity,
            "base_source_fingerprint": base,
            "extensions": extensions,
        }
    )


def _designer_semantic_arguments(
    phase: str,
    selected: SelectedInfobase,
    credentials: InfobaseCredentials,
    source_root: Path,
    target: MutationTarget,
    extension_name: str,
    log_path: Path,
    result_path: Path,
) -> tuple[str, ...]:
    connection = selected.designer_connection_arguments(credentials)
    extension = ("-Extension", extension_name) if target is MutationTarget.EXTENSION else ()
    if phase == "load":
        operation = (
            "/LoadConfigFromFiles",
            str(source_root),
            *extension,
            "-Format",
            "Hierarchical",
        )
    elif phase in {"check", "post-check"}:
        operation = ("/CheckConfig", *extension, "-ConfigLogIntegrity", "-Server")
    elif phase == "update":
        operation = ("/UpdateDBCfg", *extension)
    else:
        raise ValueError(f"unsupported delivery phase: {phase}")
    return (
        "DESIGNER",
        *connection,
        *operation,
        "/Out",
        str(log_path),
        "/DumpResult",
        str(result_path),
        "/DisableStartupDialogs",
    )


def _stage_designer_command(arguments: tuple[str, ...]) -> Path:
    path = Path(tempfile.gettempdir()) / f".onec-ai-delivery-command-{uuid4().hex}.txt"
    command = subprocess.list2cmdline(arguments)
    encoding = locale.getpreferredencoding(False) or "utf-8"
    try:
        payload = command.encode(encoding)
    except UnicodeEncodeError as exc:
        raise InfobaseDeliveryError(
            "delivery Designer command cannot be represented in local encoding"
        ) from exc
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise InfobaseDeliveryError("cannot stage transient delivery Designer command") from exc
    return path


def _cleanup_transient(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise InfobaseDeliveryError("transient delivery command cleanup failed") from exc


def _native_result(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8-sig").strip()
        return int(raw) if raw else None
    except (OSError, UnicodeError, ValueError):
        return None


def _phase_evidence_fingerprint(
    phase: str,
    log_path: Path,
    result_path: Path,
    status: str,
) -> str:
    payload: dict[str, object] = {"phase": phase, "status": status}
    for label, path in (("log", log_path), ("result", result_path)):
        try:
            raw = path.read_bytes()
        except OSError:
            payload[label] = None
        else:
            payload[label] = {
                "sha256": hashlib.sha256(raw).hexdigest(),
                "size": len(raw),
            }
    return _fingerprint_json(payload)


def _candidate_keys() -> tuple[str, ...]:
    return (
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
    )


def _fingerprint_json(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def _require_digest(value: str, label: str) -> None:
    if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
        raise ValueError(f"{label} must be a lowercase SHA-256")


def _real_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)


def _object(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise InfobaseDeliveryError(f"{label} must be an object")
    return cast(dict[str, object], value)


def _text(value: dict[str, object], key: str) -> str:
    raw = value.get(key)
    if not isinstance(raw, str) or not raw:
        raise InfobaseDeliveryError(f"{key} must be non-empty text")
    return raw


def _optional_text(value: dict[str, object], key: str) -> str | None:
    raw = value.get(key)
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise InfobaseDeliveryError(f"{key} must be text or null")
    return raw


def _integer(value: dict[str, object], key: str) -> int:
    raw = value.get(key)
    if not isinstance(raw, int) or isinstance(raw, bool):
        raise InfobaseDeliveryError(f"{key} must be an integer")
    return raw


def _bounded(value: str | None) -> str | None:
    if value is None:
        return None
    compact = " ".join(value.split())
    return compact[:_MAX_REASON_CHARS] if compact else None


__all__ = [
    "DeliveryApproval",
    "DeliveryCandidate",
    "DeliveryMutationState",
    "DeliveryOutcome",
    "DeliveryReport",
    "DestinationPostVerifier",
    "InfobaseDeliveryError",
    "InfobaseDeliveryService",
    "InfobaseDeliveryStore",
    "PostApplyVerification",
    "ProductDestinationRecapturer",
    "build_delivery_candidate",
]
