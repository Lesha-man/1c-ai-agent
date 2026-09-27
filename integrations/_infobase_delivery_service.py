from __future__ import annotations

import asyncio
import hashlib
import locale
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from agent._planner_identity import canonical_plan_digest
from agent._planner_types import Plan
from agent.change_policy import MutationTarget
from agent.state import (
    CriterionResult,
    EvidenceKind,
    EvidenceRef,
    TaskState,
    TaskStatus,
    VerificationKind,
)
from integrations._infobase_delivery_content import (
    capture_content_fingerprint,
    configuration_content_fingerprint,
    source_content_fingerprint,
)
from integrations._infobase_delivery_state import (
    DeliveryApproval,
    DeliveryCandidate,
    DeliveryCandidateGate,
    DeliveryMutationState,
    DeliveryOutcome,
    DeliveryReport,
    DestinationPostVerifier,
    DestinationRecapturer,
    InfobaseDeliveryError,
    InfobaseDeliveryStore,
    PlatformBuildResolver,
    bounded,
    fingerprint_json,
    require_digest,
)
from integrations.effective_configuration import (
    EffectiveConfigurationError,
    ExistingExtensionMutationTarget,
    _copy_tree,
    source_tree_fingerprint,
)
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
from integrations.scoped_workspace import ScopedRuntimeWorkspace
from tools.onec import DEFAULT_CONTROLS, OperationControls
from tools.workspace import Workspace

_REVIEW_DECISION_SOURCE = "agent.final-review.decision"
_AUTHORITATIVE_INVOCATION_SOURCE = "agent.authoritative-verification.invocation"
_MAX_PATCH_CHARS = 2_000_000
_POST_RUNTIME_KINDS = frozenset({VerificationKind.ENTERPRISE, VerificationKind.CUSTOM})


class ProductDestinationRecapturer:
    """Recapture the selected DEV/TEST through the same product intake used by #97.

    Pre-apply phases return the exact raw #97 capture fingerprint so any destination
    drift is detected. Post-apply phases return a canonical configuration-content
    fingerprint: Designer's regenerated ConfigDumpInfo.xml is excluded, while every
    real configuration/extension source byte and attachment flag remains bound.
    """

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
        intake = create_product_infobase_intake(
            InfobaseIntakeSettings(
                self._onec_executable,
                self._work_root / f"{phase}-{token}",
                self._evidence_root / f"{phase}-{token}",
            ),
            runner=self._runner,
        )
        try:
            capture = await intake.prepare(selected, credentials, controls)
            if phase.endswith("-pre"):
                fingerprint = capture.capture_fingerprint
            elif phase.endswith("-post"):
                fingerprint = capture_content_fingerprint(capture)
            else:
                raise InfobaseDeliveryError("delivery recapture phase is unsupported")
        except BaseException as exc:
            try:
                intake.cleanup()
            except (InfobaseIntakeError, OSError) as cleanup_exc:
                exc.add_note(
                    f"delivery recapture cleanup also failed: {type(cleanup_exc).__name__}"
                )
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
    """Deterministic, model-free Apply back to one bound selected DEV/TEST."""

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
        existing_extension_target: ExistingExtensionMutationTarget | None = None,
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
        self._existing_extension_target = existing_extension_target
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
            existing_extension_target=self._existing_extension_target,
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
            existing_extension_target=self._existing_extension_target,
        )
        if current.fingerprint != candidate.fingerprint:
            return self._report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.BLOCKED,
                DeliveryMutationState.NOT_MUTATED,
                reason="verified candidate changed after approval",
                recovery="Prepare and explicitly approve a new delivery candidate.",
            )

        self._store.begin_attempt(attempt, candidate, approval)
        try:
            source_root = await asyncio.to_thread(
                self._materialize_source_snapshot, candidate, attempt
            )
        except (OSError, EffectiveConfigurationError) as exc:
            return self._report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.FAILED,
                DeliveryMutationState.NOT_MUTATED,
                reason=f"cannot stage exact approved delivery source: {type(exc).__name__}",
                recovery="Restore the approved source before explicitly retrying Apply.",
            )

        try:
            platform_build = await self._platform_build_resolver(
                self._onec_executable,
                controls,
            )
        except (PlatformVersionAttestationError, OSError, ValueError) as exc:
            return self._report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.FAILED,
                DeliveryMutationState.NOT_MUTATED,
                reason=f"cannot attest delivery 1C platform build: {type(exc).__name__}",
                recovery="Correct the 1C environment and explicitly retry the same approval.",
            )
        if platform_build != candidate.platform_build:
            return self._report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.BLOCKED,
                DeliveryMutationState.NOT_MUTATED,
                reason="1C platform build changed since candidate verification",
                recovery="Start a new task against the current selected DEV/TEST environment.",
            )

        pre = await self._recapture_or_report(candidate, approval, attempt, controls)
        if isinstance(pre, DeliveryReport):
            return pre
        if pre != candidate.baseline_capture_fingerprint:
            return self._report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.BLOCKED,
                DeliveryMutationState.NOT_MUTATED,
                pre=pre,
                reason="selected DEV/TEST destination changed since task baseline capture",
                recovery="Start a new task against the current destination state.",
            )

        evidence: list[str] = []
        load = await self._designer_phase("load", source_root, attempt, controls, mutating=True)
        evidence.append(load.evidence_fingerprint)
        if not load.succeeded:
            return self._mutation_failure_report(
                candidate,
                approval,
                attempt,
                load,
                pre,
                evidence,
            )

        check = await self._designer_phase("check", source_root, attempt, controls, mutating=False)
        evidence.append(check.evidence_fingerprint)
        if not check.succeeded:
            return self._report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.PARTIAL,
                DeliveryMutationState.MUTATED,
                pre=pre,
                phase_evidence=evidence,
                reason=check.reason or "post-load CheckConfig failed",
                recovery="Reconcile the selected DEV/TEST destination before another Apply.",
            )

        update = await self._designer_phase("update", source_root, attempt, controls, mutating=True)
        evidence.append(update.evidence_fingerprint)
        if not update.succeeded:
            return self._report(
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
                phase_evidence=evidence,
                reason=update.reason,
                recovery="Reconcile the selected DEV/TEST destination before another Apply.",
            )

        final_check = await self._designer_phase(
            "post-check",
            source_root,
            attempt,
            controls,
            mutating=False,
        )
        evidence.append(final_check.evidence_fingerprint)
        if not final_check.succeeded:
            return self._report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.PARTIAL,
                DeliveryMutationState.MUTATED,
                pre=pre,
                phase_evidence=evidence,
                reason=final_check.reason or "post-update CheckConfig failed",
                recovery="Inspect post-apply evidence and reconcile before another Apply.",
            )

        post = await self._post_recapture_or_report(
            candidate,
            approval,
            attempt,
            controls,
            pre,
            evidence,
        )
        if isinstance(post, DeliveryReport):
            return post
        if post != candidate.expected_post_capture_fingerprint:
            return self._report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.PARTIAL,
                DeliveryMutationState.MUTATED,
                pre=pre,
                post=post,
                phase_evidence=evidence,
                reason=(
                    "post-apply destination content fingerprint does not match "
                    "the exact verified candidate"
                ),
                recovery="Reconcile destination state; do not replay Apply blindly.",
            )

        post_acceptance = await self._post_acceptance_or_report(
            candidate,
            approval,
            attempt,
            controls,
            pre,
            post,
            evidence,
        )
        if isinstance(post_acceptance, DeliveryReport):
            return post_acceptance

        return self._report(
            candidate,
            approval,
            attempt,
            DeliveryOutcome.APPLIED,
            DeliveryMutationState.MUTATED,
            pre=pre,
            post=post,
            phase_evidence=evidence,
            post_acceptance=post_acceptance,
        )

    def _materialize_source_snapshot(self, candidate: DeliveryCandidate, attempt: int) -> Path:
        source = _selected_source_root(self._workspace, self._mutation_target)
        target = self._store.root / f"attempt-{attempt:04d}" / "source"
        _copy_tree(source, target)
        if source_tree_fingerprint(target) != candidate.source_fingerprint:
            raise EffectiveConfigurationError("staged source differs from approved candidate")
        return target

    async def _recapture_or_report(
        self,
        candidate: DeliveryCandidate,
        approval: DeliveryApproval,
        attempt: int,
        controls: OperationControls,
    ) -> str | DeliveryReport:
        try:
            return await self._recapturer.capture_fingerprint(
                self._selected,
                self._credentials,
                controls,
                phase=f"attempt-{attempt}-pre",
            )
        except (InfobaseIntakeError, OSError, ValueError) as exc:
            return self._report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.FAILED,
                DeliveryMutationState.NOT_MUTATED,
                reason=f"pre-apply destination recapture failed: {type(exc).__name__}",
                recovery="Correct the connection/environment and explicitly retry the same approval.",
            )

    async def _post_recapture_or_report(
        self,
        candidate: DeliveryCandidate,
        approval: DeliveryApproval,
        attempt: int,
        controls: OperationControls,
        pre: str,
        evidence: list[str],
    ) -> str | DeliveryReport:
        try:
            return await self._recapturer.capture_fingerprint(
                self._selected,
                self._credentials,
                controls,
                phase=f"attempt-{attempt}-post",
            )
        except (InfobaseIntakeError, OSError, ValueError) as exc:
            return self._report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.PARTIAL,
                DeliveryMutationState.MUTATED,
                pre=pre,
                phase_evidence=evidence,
                reason=f"post-apply destination recapture failed: {type(exc).__name__}",
                recovery="Reconcile destination state before any further Apply.",
            )

    async def _post_acceptance_or_report(
        self,
        candidate: DeliveryCandidate,
        approval: DeliveryApproval,
        attempt: int,
        controls: OperationControls,
        pre: str,
        post: str,
        evidence: list[str],
    ) -> str | None | DeliveryReport:
        if not _requires_post_runtime_acceptance(self._state):
            return None
        if self._post_verifier is None:
            return self._report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.PARTIAL,
                DeliveryMutationState.MUTATED,
                pre=pre,
                post=post,
                phase_evidence=evidence,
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
            return self._report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.PARTIAL,
                DeliveryMutationState.MUTATED,
                pre=pre,
                post=post,
                phase_evidence=evidence,
                reason=f"post-apply acceptance failed to execute: {type(exc).__name__}",
                recovery="Review retained evidence and reconcile before another Apply.",
            )
        if not verification.passed:
            return self._report(
                candidate,
                approval,
                attempt,
                DeliveryOutcome.PARTIAL,
                DeliveryMutationState.MUTATED,
                pre=pre,
                post=post,
                phase_evidence=evidence,
                post_acceptance=verification.evidence_fingerprint,
                reason="required post-apply acceptance failed",
                recovery="Review destination behavior and retained evidence; do not replay blindly.",
            )
        return verification.evidence_fingerprint

    def _mutation_failure_report(
        self,
        candidate: DeliveryCandidate,
        approval: DeliveryApproval,
        attempt: int,
        phase: _PhaseResult,
        pre: str,
        evidence: list[str],
    ) -> DeliveryReport:
        if phase.unknown:
            outcome = DeliveryOutcome.UNKNOWN
            mutation = DeliveryMutationState.UNKNOWN
            recovery = "Reconcile the destination before any new Apply."
        elif phase.mutated:
            outcome = DeliveryOutcome.PARTIAL
            mutation = DeliveryMutationState.MUTATED
            recovery = "Reconcile the destination before any new Apply."
        else:
            outcome = DeliveryOutcome.FAILED
            mutation = DeliveryMutationState.NOT_MUTATED
            recovery = "Correct the 1C environment and explicitly retry the same approval."
        return self._report(
            candidate,
            approval,
            attempt,
            outcome,
            mutation,
            pre=pre,
            phase_evidence=evidence,
            reason=phase.reason,
            recovery=recovery,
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
                fingerprint_json({"phase": phase, "startup": type(exc).__name__}),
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
                await asyncio.to_thread(
                    _phase_evidence_fingerprint,
                    phase,
                    log_path,
                    result_path,
                    "command-stage-failed",
                ),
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
                    await asyncio.to_thread(
                        _phase_evidence_fingerprint, phase, log_path, result_path, "startup-failed"
                    ),
                    "1C Designer process could not start",
                )
        finally:
            try:
                _cleanup_transient(command_file)
            except InfobaseDeliveryError:
                cleanup_failed = True

        assert outcome is not None
        evidence = await asyncio.to_thread(
            _phase_evidence_fingerprint,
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
            return _PhaseResult(
                False,
                False,
                mutating and outcome.started,
                evidence,
                "1C Designer delivery phase did not terminate with an authoritative result",
            )

        native = await asyncio.to_thread(_native_result, result_path)
        succeeded = outcome.started and outcome.exit_code == 0 and native == 0
        if succeeded and not cleanup_failed:
            return _PhaseResult(True, mutating, False, evidence)
        if succeeded:
            return _PhaseResult(
                False,
                mutating,
                False,
                evidence,
                "delivery phase succeeded but transient command cleanup failed",
            )
        return _PhaseResult(
            False,
            False,
            mutating and outcome.started,
            evidence,
            "1C Designer delivery phase failed without an authoritative successful result",
        )

    def _report(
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
                candidate.changed_resources if mutation is DeliveryMutationState.MUTATED else ()
            ),
            phase_evidence=tuple(phase_evidence),
            post_acceptance_fingerprint=post_acceptance,
            reason=bounded(reason),
            recovery_action=bounded(recovery),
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
    existing_extension_target: ExistingExtensionMutationTarget | None = None,
) -> DeliveryCandidate:
    """Build one immutable delivery identity from the fully verified current task."""

    if state.status is not TaskStatus.COMPLETED:
        raise InfobaseDeliveryError("Apply is unavailable until the task is fully VERIFIED")
    if selected.purpose is not InfobasePurpose.DEV_TEST:
        raise InfobaseDeliveryError("Alpha delivery accepts only the selected DEV/TEST infobase")
    if selected.destination_identity != prepared.capture.destination_identity:
        raise InfobaseDeliveryError("delivery destination differs from the task-start selection")
    if Path(os.path.realpath(workspace.root)) != prepared.workspace_root:
        raise InfobaseDeliveryError(
            "delivery workspace differs from the #97 prepared runtime input"
        )
    _validate_existing_extension_delivery_target(
        prepared,
        mutation_target,
        extension_name,
        existing_extension_target,
    )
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
            "Apply requires the current exact-candidate review binding: "
            + (reason or "unavailable")
        )
    require_digest(binding, "current candidate binding")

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
        and item.artifact_ref.startswith(f"authoritative-verification:sha256:{binding}:invocation:")
    )
    if not authoritative:
        raise InfobaseDeliveryError(
            "Apply requires authoritative verification evidence for the exact current candidate"
        )

    acceptance = _required_acceptance_evidence(state)
    baseline = workspace.create_task_baseline()
    if isinstance(workspace, ScopedRuntimeWorkspace):
        inactive_target = (
            MutationTarget.EXTENSION
            if mutation_target is MutationTarget.BASE_CONFIGURATION
            else MutationTarget.BASE_CONFIGURATION
        )
        inactive_match = workspace.scope_snapshot_matches(baseline, inactive_target)
        if inactive_match is False:
            raise InfobaseDeliveryError("delivery diff contains changes outside selected target")
        task_diff, scopes = workspace.diff_with_scope_summary(
            baseline, max_patch_chars=_MAX_PATCH_CHARS
        )
        inactive = scopes.get(inactive_target.value)
        if not isinstance(inactive, dict) or inactive.get("changed_files") != 0:
            raise InfobaseDeliveryError("delivery diff contains changes outside selected target")
        if workspace.mutation_target is not mutation_target:
            raise InfobaseDeliveryError("delivery mutation target differs from workspace policy")
    else:
        task_diff = workspace.diff(baseline, max_patch_chars=_MAX_PATCH_CHARS)
    if not task_diff.stats:
        raise InfobaseDeliveryError("delivery candidate has no cumulative task changes")
    changed = tuple(sorted(item.path.value for item in task_diff.stats))
    source_root = _selected_source_root(workspace, mutation_target)
    try:
        source_fingerprint = source_tree_fingerprint(source_root)
    except EffectiveConfigurationError as exc:
        raise InfobaseDeliveryError("verified delivery source is unavailable or unsafe") from exc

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
        diff_stats_sha256=fingerprint_json(stats_payload),
        acceptance_evidence_fingerprint=_fingerprint_evidence(acceptance),
        authoritative_verification_fingerprint=_fingerprint_evidence(authoritative),
        final_review_pass_id=review_pass.evidence_id,
        final_review_pass_fingerprint=_fingerprint_evidence((review_pass,)),
        expected_post_capture_fingerprint=_expected_post_capture_fingerprint(
            prepared,
            mutation_target,
            source_root,
            extension_name,
            existing_extension_target,
        ),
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
    return fingerprint_json(
        [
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
    )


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


def _validate_existing_extension_delivery_target(
    prepared: PreparedInfobaseRuntimeInput,
    mutation_target: MutationTarget,
    extension_name: str,
    existing_extension_target: ExistingExtensionMutationTarget | None,
) -> None:
    if existing_extension_target is None:
        return
    if mutation_target is not MutationTarget.EXTENSION:
        raise InfobaseDeliveryError(
            "selected existing extension delivery requires the extension mutation target"
        )
    if extension_name.casefold() != existing_extension_target.extension_name.casefold():
        raise InfobaseDeliveryError(
            "delivery extension name differs from the trusted existing-extension target"
        )
    matches = tuple(
        item
        for item in prepared.capture.extensions
        if item.name.casefold() == existing_extension_target.extension_name.casefold()
    )
    if len(matches) != 1:
        raise InfobaseDeliveryError(
            "trusted existing-extension delivery target is absent or ambiguous in the capture"
        )
    if matches[0].source_fingerprint != existing_extension_target.expected_source_fingerprint:
        raise InfobaseDeliveryError(
            "trusted existing-extension delivery fingerprint differs from the captured baseline"
        )


def _expected_post_capture_fingerprint(
    prepared: PreparedInfobaseRuntimeInput,
    target: MutationTarget,
    source_root: Path,
    extension_name: str,
    existing_extension_target: ExistingExtensionMutationTarget | None,
) -> str:
    extensions = [
        (
            item.name,
            source_content_fingerprint(item.source_root),
            item.active,
            item.safe_mode,
        )
        for item in prepared.capture.extensions
    ]
    if target is MutationTarget.BASE_CONFIGURATION:
        base_content = source_content_fingerprint(source_root)
    else:
        base_content = source_content_fingerprint(prepared.capture.base_source_root)
        matches = tuple(
            index
            for index, (name, _, _, _) in enumerate(extensions)
            if name.casefold() == extension_name.casefold()
        )
        candidate = source_content_fingerprint(source_root)
        if existing_extension_target is None:
            if matches:
                raise InfobaseDeliveryError(
                    "task-owned delivery extension collides with captured destination extension"
                )
            extensions.append((extension_name, candidate, True, True))
        else:
            if len(matches) != 1:
                raise InfobaseDeliveryError(
                    "trusted existing-extension delivery target is absent or ambiguous"
                )
            index = matches[0]
            name, _, active, safe_mode = extensions[index]
            extensions[index] = (name, candidate, active, safe_mode)
    return configuration_content_fingerprint(
        prepared.capture.destination_identity,
        base_content,
        tuple(extensions),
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
        with path.open("rb") as stream:
            data = stream.read(65)
        if len(data) > 64:
            return None
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            raw = data.decode("utf-16").strip()
        else:
            raw = data.decode("utf-8-sig").strip()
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
            digest = hashlib.sha256()
            size = 0
            with path.open("rb") as stream:
                while chunk := stream.read(64 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
        except OSError:
            payload[label] = None
        else:
            payload[label] = {"sha256": digest.hexdigest(), "size": size}
    return fingerprint_json(payload)
