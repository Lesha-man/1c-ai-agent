from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Self

import pytest

from agent._planner_types import (
    ExpectedMutationClass,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlanStep,
    PlanStepKind,
    VerificationStep,
)
from agent.change_policy import MutationTarget
from agent.state import (
    AttemptStatus,
    CriterionResult,
    CriterionVerification,
    EvidenceKind,
    EvidenceRef,
    TaskState,
    TaskStatus,
)
from integrations import _infobase_delivery_service as delivery_service
from integrations._infobase_delivery_content import source_content_fingerprint
from integrations._infobase_delivery_state import fingerprint_json
from integrations.effective_configuration import (
    ExistingExtensionInput,
    ExistingExtensionMutationTarget,
    source_tree_fingerprint,
)
from integrations.infobase_delivery import (
    DeliveryApproval,
    DeliveryCandidate,
    DeliveryMutationState,
    DeliveryOutcome,
    InfobaseDeliveryError,
    InfobaseDeliveryService,
    InfobaseDeliveryStore,
    PostApplyVerification,
)
from integrations.infobase_intake import (
    InfobaseCredentials,
    InfobasePurpose,
    InfobaseTransport,
    PreparedInfobaseCapture,
    SelectedInfobase,
)
from integrations.infobase_runtime import PreparedInfobaseRuntimeInput
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from integrations.resumable_workspace import ResumableFilesystemWorkspace
from integrations.scoped_workspace import ScopedRuntimeWorkspace
from tests.integration.test_infobase_delivery_onec_integration import _cleanup_owned
from tests.task_state_helpers import (
    T1,
    T2,
    T3,
    T4,
    T5,
    T6,
    _acceptance_evidence,
    _executing_state,
    _implementation_evidence,
    _successful_mutation,
)
from tools.onec import CapabilityName, OperationControls
from tools.workspace import WorkspacePath

_PLATFORM_BUILD = "8.3.27.1644"
_BINDING = "c" * 64
_SECRET = "delivery-super-secret"


class _Gate:
    def authorize_authoritative_verification(
        self,
        state: TaskState,
        plan: Plan,
    ) -> tuple[str | None, str | None]:
        del state, plan
        return _BINDING, None


class _Recapturer:
    def __init__(self) -> None:
        self.values: list[str] = []
        self.calls: list[str] = []

    async def capture_fingerprint(
        self,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        controls: OperationControls,
        *,
        phase: str,
    ) -> str:
        del selected, credentials, controls
        self.calls.append(phase)
        if not self.values:
            raise AssertionError("unexpected destination recapture")
        return self.values.pop(0)


class _PostVerifier:
    def __init__(self, *, passed: bool = True) -> None:
        self.passed = passed
        self.calls = 0

    async def verify(
        self,
        candidate: DeliveryCandidate,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        controls: OperationControls,
    ) -> PostApplyVerification:
        del candidate, selected, credentials, controls
        self.calls += 1
        return PostApplyVerification(
            self.passed,
            "e" * 64,
            "destination acceptance passed" if self.passed else "destination acceptance failed",
        )


class _Runner:
    def __init__(self, evidence_root: Path, *, timeout_call: int | None = None) -> None:
        self.evidence_root = evidence_root
        self.timeout_call = timeout_call
        self.requests: list[ProcessRequest] = []
        self.command_texts: list[str] = []

    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        del controls
        self.requests.append(request)
        assert request.arguments[0] == "/@"
        command_file = Path(request.arguments[1])
        self.command_texts.append(command_file.read_text(encoding="utf-8"))
        call = len(self.requests)
        if call == self.timeout_call:
            return ProcessOutcome(
                started=True,
                exit_code=None,
                duration_seconds=0.1,
                timed_out=True,
            )
        pending = sorted(
            path
            for path in self.evidence_root.glob("attempt-*/*")
            if path.is_dir() and not (path / "onec.result").exists()
        )
        assert pending
        run_root = pending[-1]
        (run_root / "onec.log").write_text("delivery phase ok", encoding="utf-8")
        (run_root / "onec.result").write_text("0", encoding="utf-8")
        return ProcessOutcome(started=True, exit_code=0, duration_seconds=0.1)


async def _matching_build(executable: Path, controls: OperationControls) -> str:
    del executable, controls
    return _PLATFORM_BUILD


def _capture_fingerprint(
    destination: str,
    base_fingerprint: str,
    extensions: tuple[ExistingExtensionInput, ...] = (),
) -> str:
    payload = {
        "destination_identity": destination,
        "base_source_fingerprint": base_fingerprint,
        "extensions": [item.manifest_payload() for item in extensions],
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _baseline_fingerprint(capture: PreparedInfobaseCapture) -> str:
    payload = {
        "schema_version": 2,
        "capture_fingerprint": capture.capture_fingerprint,
        "destination_identity": capture.destination_identity,
        "platform_build": _PLATFORM_BUILD,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _plan(state: TaskState) -> Plan:
    criterion = state.acceptance_criteria[0]
    resource = PlannedResource(
        resource_id="resource-1",
        kind=PlannedResourceKind.SOURCE_PATH,
        reference="Configuration.xml",
        mutating=True,
        justification="Update the verified configuration source",
        evidence_ids=("implementation-1",),
    )
    return Plan(
        plan_id="plan-1",
        revision=1,
        task_id=state.task_id,
        task_goal=state.goal,
        rationale="Apply one bounded verified source edit",
        change_class=PlanChangeClass.CODE_ONLY,
        expected_mutation=ExpectedMutationClass.SOURCE_EDIT,
        resources=(resource,),
        implementation_steps=(
            PlanStep(
                step_id="edit-1",
                kind=PlanStepKind.IMPLEMENTATION,
                summary="Edit the selected source",
                resource_ids=(resource.resource_id,),
                capabilities=(CapabilityName.WRITE_TEXT,),
                mutates=True,
            ),
        ),
        required_capabilities=(CapabilityName.WRITE_TEXT, CapabilityName.RUN_TEST),
        preconditions=("selected DEV/TEST baseline is captured",),
        risks=("destination drift",),
        unknowns=(),
        verification_steps=(
            VerificationStep(
                verification_id="verify-1",
                kind=criterion.verification_kind,
                summary="Verify the changed behavior",
                resource_ids=(resource.resource_id,),
                criterion_ids=(criterion.criterion_id,),
                capability=CapabilityName.RUN_TEST,
            ),
        ),
        acceptance_criteria=(criterion,),
        provenance_ids=(),
    )


def _verified_state_and_plan(*, completed: bool = True) -> tuple[TaskState, Plan]:
    state = _executing_state()
    plan = _plan(state)
    implementation = _implementation_evidence("implementation-1", recorded_at=T2)
    acceptance = _acceptance_evidence("acceptance-1", recorded_at=T3)
    state = state.add_evidence(implementation, updated_at=T2)
    state = state.add_evidence(acceptance, updated_at=T3)
    state = state.start_attempt(
        attempt_id="attempt-1",
        plan_revision=1,
        started_at=T1,
        intended_scope=("Configuration.xml",),
    )
    state = state.finish_attempt(
        attempt_id="attempt-1",
        finished_at=T3,
        status=AttemptStatus.SUCCEEDED,
        changed_resources=("Configuration.xml",),
        tool_outcomes=(
            _successful_mutation(
                "write-1",
                recorded_at=T2,
                evidence_id=implementation.evidence_id,
            ),
        ),
        diff_evidence_ids=(implementation.evidence_id,),
        verification_results=(
            CriterionVerification(
                criterion_id="criterion-1",
                criterion_revision=1,
                result=CriterionResult.PASSED,
                evidence_ids=(acceptance.evidence_id,),
            ),
        ),
    )
    state = state.set_criterion_result(
        "criterion-1",
        CriterionResult.PASSED,
        evidence_ids=(acceptance.evidence_id,),
        updated_at=T3,
    )
    review = EvidenceRef(
        evidence_id=f"final-review:{_BINDING[:16]}:round-1:pass",
        kind=EvidenceKind.IMPLEMENTATION,
        source="agent.final-review.decision",
        recorded_at=T4,
        summary=f"decision=pass; candidate={_BINDING}; reason=verified",
        artifact_ref=f"final-review:sha256:{_BINDING}:round:1",
    )
    authoritative = EvidenceRef(
        evidence_id=f"authoritative-verification:{_BINDING[:16]}:1",
        kind=EvidenceKind.IMPLEMENTATION,
        source="agent.authoritative-verification.invocation",
        recorded_at=T5,
        summary=f"candidate_fingerprint={_BINDING}; invocation=1",
        artifact_ref=f"authoritative-verification:sha256:{_BINDING}:invocation:1",
    )
    state = state.add_evidence(review, updated_at=T4)
    state = state.add_evidence(authoritative, updated_at=T5)
    state = state.transition(TaskStatus.VERIFYING, updated_at=T5)
    if completed:
        state = state.transition(TaskStatus.COMPLETED, updated_at=T6)
    return state, plan


class _Context:
    def __init__(self, tmp_path: Path, *, completed: bool = True) -> None:
        self.selected = SelectedInfobase(
            "Selected DEV",
            InfobasePurpose.DEV_TEST,
            InfobaseTransport.CLIENT_SERVER,
            client_server_ref="srv-1\\DevBase",
        )
        capture_root = tmp_path / "capture"
        base_root = capture_root / "base"
        base_root.mkdir(parents=True)
        (base_root / "Configuration.xml").write_text("before\n", encoding="utf-8")
        base_fingerprint = source_tree_fingerprint(base_root)
        capture_fingerprint = _capture_fingerprint(
            self.selected.destination_identity,
            base_fingerprint,
        )
        self.capture = PreparedInfobaseCapture(
            capture_root,
            "Selected DEV",
            InfobaseTransport.CLIENT_SERVER,
            self.selected.destination_identity,
            base_root,
            base_fingerprint,
            (),
            capture_fingerprint,
        )
        workspace_root = capture_root / "workspace"
        workspace_root.mkdir()
        (workspace_root / "Configuration.xml").write_text("before\n", encoding="utf-8")
        self.prepared = PreparedInfobaseRuntimeInput(
            self.capture,
            workspace_root,
            _PLATFORM_BUILD,
            _baseline_fingerprint(self.capture),
        )
        self.workspace = ResumableFilesystemWorkspace(
            workspace_root,
            state_root=tmp_path / "workspace-state",
        )
        self.workspace.create_task_baseline()
        self.workspace.write_bytes(WorkspacePath("Configuration.xml"), b"after\n")
        self.state, self.plan = _verified_state_and_plan(completed=completed)
        self.task_dir = tmp_path / "task"
        self.task_dir.mkdir()
        self.store = InfobaseDeliveryStore(self.task_dir)
        self.evidence_root = tmp_path / "delivery-evidence"
        self.executable = tmp_path / "1cv8.exe"
        self.executable.write_bytes(b"stub")
        self.recapturer = _Recapturer()
        self.runner = _Runner(self.evidence_root)
        self.post_verifier = _PostVerifier()

    def service(
        self,
        *,
        runner: _Runner | None = None,
        selected: SelectedInfobase | None = None,
    ) -> InfobaseDeliveryService:
        return InfobaseDeliveryService(
            state=self.state,
            plan=self.plan,
            gate=_Gate(),
            workspace=self.workspace,
            prepared=self.prepared,
            selected=self.selected if selected is None else selected,
            credentials=InfobaseCredentials("delivery-user", _SECRET),
            mutation_target=MutationTarget.BASE_CONFIGURATION,
            extension_name="OneCAIAgent",
            onec_executable=self.executable,
            store=self.store,
            evidence_root=self.evidence_root,
            runner=self.runner if runner is None else runner,
            recapturer=self.recapturer,
            post_verifier=self.post_verifier,
            platform_build_resolver=_matching_build,
        )


def _approve(service: InfobaseDeliveryService) -> DeliveryCandidate:
    candidate = service.prepare_candidate()
    service.record_approval(
        DeliveryApproval.for_candidate(
            candidate,
            approval_id="approval-1",
            approved_at=T6,
        )
    )
    return candidate


def test_unverified_candidate_cannot_expose_apply(tmp_path: Path) -> None:
    context = _Context(tmp_path, completed=False)

    with pytest.raises(InfobaseDeliveryError, match="fully VERIFIED"):
        context.service().prepare_candidate()


def test_apply_target_cannot_change_from_task_start_selection(tmp_path: Path) -> None:
    context = _Context(tmp_path)
    other = SelectedInfobase(
        "Other DEV",
        InfobasePurpose.DEV_TEST,
        InfobaseTransport.CLIENT_SERVER,
        client_server_ref="srv-1\\OtherBase",
    )

    with pytest.raises(InfobaseDeliveryError, match="destination differs"):
        context.service(selected=other).prepare_candidate()


@pytest.mark.asyncio
async def test_missing_explicit_approval_blocks_before_mutation(tmp_path: Path) -> None:
    context = _Context(tmp_path)
    service = context.service()
    service.prepare_candidate()

    with pytest.raises(InfobaseDeliveryError):
        await service.apply()
    assert context.runner.requests == []


def test_stale_approval_is_rejected_before_mutation(tmp_path: Path) -> None:
    context = _Context(tmp_path)
    service = context.service()
    candidate = service.prepare_candidate()
    stale = DeliveryApproval(
        approval_id="approval-stale",
        approved_at=T6,
        task_id=candidate.task_id,
        candidate_identity=candidate.fingerprint,
        candidate_fingerprint="d" * 64,
        destination_identity=candidate.destination_identity,
        baseline_fingerprint=candidate.baseline_fingerprint,
    )

    with pytest.raises(InfobaseDeliveryError, match="exact current candidate"):
        context.store.persist_approval(stale)
    assert context.runner.requests == []


@pytest.mark.asyncio
async def test_destination_drift_blocks_before_platform_mutation(tmp_path: Path) -> None:
    context = _Context(tmp_path)
    service = context.service()
    _approve(service)
    context.recapturer.values = ["f" * 64]

    report = await service.apply()

    assert report.outcome is DeliveryOutcome.BLOCKED
    assert report.mutation_state is DeliveryMutationState.NOT_MUTATED
    assert context.runner.requests == []


@pytest.mark.asyncio
async def test_exact_candidate_applies_only_through_onec_and_post_acceptance(
    tmp_path: Path,
) -> None:
    context = _Context(tmp_path)
    service = context.service()
    candidate = _approve(service)
    context.recapturer.values = [
        context.capture.capture_fingerprint,
        candidate.expected_post_capture_fingerprint,
    ]

    report = await service.apply()

    assert report.outcome is DeliveryOutcome.APPLIED
    assert report.mutation_state is DeliveryMutationState.MUTATED
    assert report.applied_resources == candidate.changed_resources
    assert len(context.runner.requests) == 4
    assert context.post_verifier.calls == 1
    for request in context.runner.requests:
        assert request.executable == context.executable
        assert request.arguments[0] == "/@"
        assert _SECRET not in " ".join(request.arguments)
    assert any("/S" in command for command in context.runner.command_texts)
    assert any(_SECRET in command for command in context.runner.command_texts)
    serialized = json.dumps(report.to_dict(), ensure_ascii=False, sort_keys=True)
    assert _SECRET not in serialized
    assert "srv-1" not in serialized
    assert "sql" not in " ".join(context.runner.command_texts).casefold()


@pytest.mark.asyncio
async def test_unknown_mutation_is_not_blindly_replayed(tmp_path: Path) -> None:
    context = _Context(tmp_path)
    runner = _Runner(context.evidence_root, timeout_call=1)
    service = context.service(runner=runner)
    _approve(service)
    context.recapturer.values = [context.capture.capture_fingerprint]

    report = await service.apply()

    assert report.outcome is DeliveryOutcome.UNKNOWN
    assert report.mutation_state is DeliveryMutationState.UNKNOWN
    with pytest.raises(InfobaseDeliveryError, match="non-replayable"):
        await service.apply()
    assert len(runner.requests) == 1


@pytest.mark.asyncio
async def test_post_apply_mismatch_never_reports_delivered_pass(tmp_path: Path) -> None:
    context = _Context(tmp_path)
    service = context.service()
    _approve(service)
    context.recapturer.values = [context.capture.capture_fingerprint, "f" * 64]

    report = await service.apply()

    assert report.outcome is DeliveryOutcome.PARTIAL
    assert report.mutation_state is DeliveryMutationState.MUTATED
    assert "does not match" in (report.reason or "")


@pytest.mark.asyncio
async def test_enterprise_required_task_cannot_pass_without_destination_evidence(
    tmp_path: Path,
) -> None:
    context = _Context(tmp_path)
    service = InfobaseDeliveryService(
        state=context.state,
        plan=context.plan,
        gate=_Gate(),
        workspace=context.workspace,
        prepared=context.prepared,
        selected=context.selected,
        credentials=InfobaseCredentials("delivery-user", _SECRET),
        mutation_target=MutationTarget.BASE_CONFIGURATION,
        extension_name="OneCAIAgent",
        onec_executable=context.executable,
        store=context.store,
        evidence_root=context.evidence_root,
        runner=context.runner,
        recapturer=context.recapturer,
        post_verifier=None,
        platform_build_resolver=_matching_build,
    )
    candidate = _approve(service)
    context.recapturer.values = [
        context.capture.capture_fingerprint,
        candidate.expected_post_capture_fingerprint,
    ]

    report = await service.apply()

    assert report.outcome is DeliveryOutcome.PARTIAL
    assert report.mutation_state is DeliveryMutationState.MUTATED
    assert "post-apply acceptance is unavailable" in (report.reason or "")


@pytest.mark.asyncio
async def test_crash_after_load_blocks_reopened_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _Context(tmp_path)
    service = context.service()
    _approve(service)
    context.recapturer.values = [context.capture.capture_fingerprint]
    original_run = context.runner.run

    async def crash_after_load(
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        await original_run(request, controls)
        raise RuntimeError("simulated crash after external mutation")

    monkeypatch.setattr(context.runner, "run", crash_after_load)
    with pytest.raises(RuntimeError, match="simulated crash"):
        await service.apply()

    assert context.store.reports() == ()
    reopened = context.service()
    with pytest.raises(InfobaseDeliveryError, match="unfinished non-replayable"):
        await reopened.apply()
    assert len(context.runner.requests) == 1


def test_attempt_reservation_is_exclusive_across_store_instances(tmp_path: Path) -> None:
    context = _Context(tmp_path)
    candidate = _approve(context.service())
    approval = context.store.load_approval()
    other = InfobaseDeliveryStore(context.task_dir)

    context.store.begin_attempt(1, candidate, approval)

    with pytest.raises(InfobaseDeliveryError, match="non-replayable"):
        other.begin_attempt(1, candidate, approval)
    assert (context.store.root / "attempt-0001" / "intent.json").is_file()


@pytest.mark.asyncio
async def test_workspace_change_during_recapture_cannot_change_applied_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _Context(tmp_path)
    service = context.service()
    candidate = _approve(service)
    context.recapturer.values = [
        context.capture.capture_fingerprint,
        candidate.expected_post_capture_fingerprint,
    ]
    original_capture = context.recapturer.capture_fingerprint

    async def change_workspace(
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        controls: OperationControls,
        *,
        phase: str,
    ) -> str:
        if phase.endswith("-pre"):
            context.workspace.write_bytes(WorkspacePath("Configuration.xml"), b"unapproved\n")
        return await original_capture(selected, credentials, controls, phase=phase)

    monkeypatch.setattr(context.recapturer, "capture_fingerprint", change_workspace)
    report = await service.apply()

    assert report.outcome is DeliveryOutcome.APPLIED
    staged = context.store.root / "attempt-0001" / "source"
    assert (staged / "Configuration.xml").read_bytes() == b"after\n"
    assert all(request.cwd == staged for request in context.runner.requests)
    assert context.workspace.read_bytes(WorkspacePath("Configuration.xml")) == b"unapproved\n"


@pytest.mark.asyncio
async def test_post_acceptance_failure_cannot_echo_connection_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _Context(tmp_path)
    service = context.service()
    candidate = _approve(service)
    context.recapturer.values = [
        context.capture.capture_fingerprint,
        candidate.expected_post_capture_fingerprint,
    ]

    async def secret_failure(
        candidate: DeliveryCandidate,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        controls: OperationControls,
    ) -> PostApplyVerification:
        return PostApplyVerification(False, "e" * 64, _SECRET + " srv-1")

    monkeypatch.setattr(context.post_verifier, "verify", secret_failure)
    report = await service.apply()

    assert report.outcome is DeliveryOutcome.PARTIAL
    serialized = json.dumps(report.to_dict())
    assert _SECRET not in serialized
    assert "srv-1" not in serialized


@pytest.mark.parametrize("target", ["file", "directory"])
def test_delivery_state_reparse_points_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    context = _Context(tmp_path)
    _approve(context.service())
    candidate_path = context.store.root / "candidate.json"
    unsafe_path = candidate_path if target == "file" else context.store.root
    original_lstat = Path.lstat

    def reparse_stat(path: Path) -> object:
        if path == unsafe_path:
            return SimpleNamespace(
                st_mode=stat.S_IFREG if target == "file" else stat.S_IFDIR,
                st_file_attributes=0x400,
            )
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", reparse_stat)
    with pytest.raises(InfobaseDeliveryError, match="unsafe"):
        context.store.load_candidate()
    if target == "directory":
        with pytest.raises(InfobaseDeliveryError, match="unsafe"):
            context.store.reports()


def test_content_identity_excludes_only_designer_dump_metadata(tmp_path: Path) -> None:
    left = tmp_path / "left"
    right = tmp_path / "right"
    for root in (left, right):
        root.mkdir()
        (root / "Configuration.xml").write_bytes(b"configuration")
        (root / "Ext").mkdir()
        (root / "Ext" / "ConfigDumpInfo.xml").write_bytes(b"nested-content")
    (left / "ConfigDumpInfo.xml").write_bytes(b"old-dump-version")
    (right / "ConfigDumpInfo.xml").write_bytes(b"new-dump-version")

    assert source_content_fingerprint(left) == source_content_fingerprint(right)
    (right / "Ext" / "ConfigDumpInfo.xml").write_bytes(b"changed-nested-content")
    assert source_content_fingerprint(left) != source_content_fingerprint(right)
    (right / "Ext" / "ConfigDumpInfo.xml").write_bytes(b"nested-content")
    (right / "Configuration.xml").write_bytes(b"changed-configuration")
    assert source_content_fingerprint(left) != source_content_fingerprint(right)


def test_approval_publication_cannot_overwrite_a_concurrent_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _Context(tmp_path)
    candidate = context.service().prepare_candidate()
    approval = DeliveryApproval.for_candidate(
        candidate, approval_id="approval-loser", approved_at=T6
    )
    winner = DeliveryApproval.for_candidate(
        candidate, approval_id="approval-winner", approved_at=T6
    )
    original_link = os.link

    def concurrent_winner(source: Path, destination: Path, *, follow_symlinks: bool) -> None:
        destination.write_text(json.dumps(winner.to_dict()), encoding="utf-8")
        original_link(source, destination, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "link", concurrent_winner)
    with pytest.raises(InfobaseDeliveryError, match="cannot persist"):
        context.store.persist_approval(approval)

    assert context.store.load_approval() == winner
    assert list(context.store.root.glob(".*.tmp")) == []


@pytest.mark.parametrize("target", tuple(MutationTarget))
@pytest.mark.parametrize("mixed", (False, True))
def test_delivery_rejects_inactive_scope_changes(
    tmp_path: Path, target: MutationTarget, mixed: bool
) -> None:
    context = _Context(tmp_path)
    context.workspace.rollback_task()
    extension_root = tmp_path / "extension-source"
    extension_root.mkdir()
    workspace = ScopedRuntimeWorkspace(
        context.workspace.root,
        extension_root,
        base_state_root=tmp_path / "scoped-base-state",
        extension_state_root=tmp_path / "scoped-extension-state",
    )
    try:
        workspace.create_task_baseline()
        workspace.bind_target(target)
        if mixed:
            workspace.write_bytes(WorkspacePath("Configuration.xml"), b"selected edit")
        inactive_root = (
            extension_root if target is MutationTarget.BASE_CONFIGURATION else workspace.root
        )
        (inactive_root / "Configuration.xml").write_bytes(b"inactive edit")
        with pytest.raises(InfobaseDeliveryError, match="outside selected target"):
            delivery_service.build_delivery_candidate(
                context.state,
                context.plan,
                _Gate(),
                workspace,
                context.prepared,
                context.selected,
                mutation_target=target,
                extension_name="OneCAIAgent",
            )
    finally:
        workspace.cleanup()


@pytest.mark.parametrize("target", tuple(MutationTarget))
def test_delivery_accepts_only_selected_scope_changes(
    tmp_path: Path, target: MutationTarget
) -> None:
    context = _Context(tmp_path)
    context.workspace.rollback_task()
    extension_root = tmp_path / "extension-source"
    extension_root.mkdir()
    workspace = ScopedRuntimeWorkspace(
        context.workspace.root,
        extension_root,
        base_state_root=tmp_path / "scoped-base-state",
        extension_state_root=tmp_path / "scoped-extension-state",
    )
    try:
        workspace.create_task_baseline()
        workspace.bind_target(target)
        # A base folder named extension must not be mistaken for extension scope.
        workspace.write_bytes(WorkspacePath("extension/Module.bsl"), b"selected edit")
        candidate = delivery_service.build_delivery_candidate(
            context.state,
            context.plan,
            _Gate(),
            workspace,
            context.prepared,
            context.selected,
            mutation_target=target,
            extension_name="OneCAIAgent",
        )
        expected = (
            "extension/Module.bsl"
            if target is MutationTarget.BASE_CONFIGURATION
            else "extension/extension/Module.bsl"
        )
        assert candidate.changed_resources == (expected,)
    finally:
        workspace.cleanup()


@pytest.mark.asyncio
async def test_designer_evidence_hashing_runs_off_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _Context(tmp_path)
    service = context.service()
    candidate = _approve(service)
    context.recapturer.values = [
        candidate.baseline_capture_fingerprint,
        candidate.expected_post_capture_fingerprint,
    ]
    original = delivery_service._phase_evidence_fingerprint
    loop_thread = threading.get_ident()
    calls: list[str] = []

    def worker_hash(phase: str, log: Path, result: Path, status: str) -> str:
        assert threading.get_ident() != loop_thread
        calls.append(phase)
        return original(phase, log, result, status)

    monkeypatch.setattr(delivery_service, "_phase_evidence_fingerprint", worker_hash)
    report = await service.apply()
    assert report.outcome is DeliveryOutcome.APPLIED
    assert calls == ["load", "check", "update", "post-check"]


def test_phase_hashing_uses_bounded_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "large.log"
    result = tmp_path / "result"
    payload = b"log-line\\n" * 100_000
    log.write_bytes(payload)
    result.write_bytes(b"0")
    original_open = Path.open
    sizes: list[int] = []

    class GuardedReader:
        def __init__(self, path: Path) -> None:
            self.stream = original_open(path, "rb")

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            self.stream.close()

        def read(self, size: int = -1) -> bytes:
            assert 0 < size <= 64 * 1024
            sizes.append(size)
            return self.stream.read(size)

    monkeypatch.setattr(Path, "open", lambda path, *args, **kwargs: GuardedReader(path))
    fingerprint = delivery_service._phase_evidence_fingerprint("check", log, result, "ok")
    assert fingerprint == fingerprint_json(
        {
            "phase": "check",
            "status": "ok",
            "log": {"sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)},
            "result": {"sha256": hashlib.sha256(b"0").hexdigest(), "size": 1},
        }
    )
    assert len(sizes) > 3


def test_native_result_rejects_oversized_payload(tmp_path: Path) -> None:
    result = tmp_path / "result"
    result.write_bytes(b"0" + b" " * 100_000)
    assert delivery_service._native_result(result) is None


def test_owned_cleanup_continues_and_emits_evidence_after_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    failed = tmp_path / "failed"
    removed = tmp_path / "removed"
    failed.mkdir()
    removed.mkdir()
    calls: list[str] = []

    def fail() -> None:
        calls.append("failed")
        raise OSError("locked")

    def remove() -> None:
        calls.append("removed")
        removed.rmdir()

    with pytest.raises(ExceptionGroup, match="owned delivery cleanup failed") as error:
        _cleanup_owned((fail, remove), {"failed_removed": failed, "other_removed": removed})
    assert calls == ["failed", "removed"]
    assert len(error.value.exceptions) == 1
    evidence = json.loads(capsys.readouterr().out.strip().split("=", 1)[1])
    assert evidence == {
        "failed_removed": False,
        "other_removed": True,
        "cleanup_errors": ["OSError"],
    }


def _selected_existing_delivery_context(
    tmp_path: Path,
) -> tuple[_Context, ScopedRuntimeWorkspace, ExistingExtensionMutationTarget]:
    context = _Context(tmp_path)
    context.workspace.rollback_task()
    original_root = context.capture.capture_root / "extensions" / "CustomerPatch"
    original_root.mkdir(parents=True)
    (original_root / "Configuration.xml").write_text("extension-before\n", encoding="utf-8")
    original = ExistingExtensionInput(
        "CustomerPatch",
        original_root,
        "selected-infobase-extension:CustomerPatch",
        "rev-customer-patch",
    )
    original_fingerprint = original.source_fingerprint
    assert original_fingerprint is not None
    capture = PreparedInfobaseCapture(
        context.capture.capture_root,
        context.capture.display_name,
        context.capture.transport,
        context.capture.destination_identity,
        context.capture.base_source_root,
        context.capture.base_source_fingerprint,
        (original,),
        _capture_fingerprint(
            context.capture.destination_identity,
            context.capture.base_source_fingerprint,
            (original,),
        ),
    )
    context.capture = capture
    context.prepared = PreparedInfobaseRuntimeInput(
        capture,
        context.prepared.workspace_root,
        _PLATFORM_BUILD,
        _baseline_fingerprint(capture),
    )
    clone_root = tmp_path / "selected-existing-clone"
    clone_root.mkdir()
    (clone_root / "Configuration.xml").write_text("extension-before\n", encoding="utf-8")
    workspace = ScopedRuntimeWorkspace(
        context.prepared.workspace_root,
        clone_root,
        base_state_root=tmp_path / "selected-existing-base-state",
        extension_state_root=tmp_path / "selected-existing-extension-state",
    )
    workspace.create_task_baseline()
    workspace.bind_target(MutationTarget.EXTENSION)
    workspace.write_bytes(WorkspacePath("Configuration.xml"), b"extension-after\n")
    return (
        context,
        workspace,
        ExistingExtensionMutationTarget("CustomerPatch", original_fingerprint),
    )


def test_delivery_keeps_generic_extension_collision_fail_closed(tmp_path: Path) -> None:
    context, workspace, _ = _selected_existing_delivery_context(tmp_path)
    try:
        with pytest.raises(InfobaseDeliveryError, match="collides with captured"):
            delivery_service.build_delivery_candidate(
                context.state,
                context.plan,
                _Gate(),
                workspace,
                context.prepared,
                context.selected,
                mutation_target=MutationTarget.EXTENSION,
                extension_name="CustomerPatch",
            )
    finally:
        workspace.cleanup()


def test_selected_existing_delivery_requires_exact_captured_target_identity(
    tmp_path: Path,
) -> None:
    context, workspace, target = _selected_existing_delivery_context(tmp_path)
    try:
        candidate = delivery_service.build_delivery_candidate(
            context.state,
            context.plan,
            _Gate(),
            workspace,
            context.prepared,
            context.selected,
            mutation_target=MutationTarget.EXTENSION,
            extension_name="CustomerPatch",
            existing_extension_target=target,
        )

        assert candidate.extension_name == "CustomerPatch"
        assert candidate.mutation_target == MutationTarget.EXTENSION.value
        assert candidate.source_fingerprint == source_tree_fingerprint(workspace.extension_root)

        with pytest.raises(InfobaseDeliveryError, match="fingerprint differs"):
            delivery_service.build_delivery_candidate(
                context.state,
                context.plan,
                _Gate(),
                workspace,
                context.prepared,
                context.selected,
                mutation_target=MutationTarget.EXTENSION,
                extension_name="CustomerPatch",
                existing_extension_target=ExistingExtensionMutationTarget(
                    "CustomerPatch",
                    "f" * 64,
                ),
            )
        with pytest.raises(InfobaseDeliveryError, match="name differs"):
            delivery_service.build_delivery_candidate(
                context.state,
                context.plan,
                _Gate(),
                workspace,
                context.prepared,
                context.selected,
                mutation_target=MutationTarget.EXTENSION,
                extension_name="OtherPatch",
                existing_extension_target=target,
            )
    finally:
        workspace.cleanup()


@pytest.mark.asyncio
async def test_selected_existing_extension_applies_only_after_explicit_delivery_approval(
    tmp_path: Path,
) -> None:
    context, workspace, target = _selected_existing_delivery_context(tmp_path)
    service = InfobaseDeliveryService(
        state=context.state,
        plan=context.plan,
        gate=_Gate(),
        workspace=workspace,
        prepared=context.prepared,
        selected=context.selected,
        credentials=InfobaseCredentials("delivery-user", _SECRET),
        mutation_target=MutationTarget.EXTENSION,
        extension_name="CustomerPatch",
        onec_executable=context.executable,
        store=context.store,
        evidence_root=context.evidence_root,
        existing_extension_target=target,
        runner=context.runner,
        recapturer=context.recapturer,
        post_verifier=context.post_verifier,
        platform_build_resolver=_matching_build,
    )
    try:
        candidate = service.prepare_candidate()
        with pytest.raises(InfobaseDeliveryError):
            await service.apply()
        assert context.runner.requests == []

        service.record_approval(
            DeliveryApproval.for_candidate(
                candidate,
                approval_id="selected-existing-approval",
                approved_at=T6,
            )
        )
        context.recapturer.values = [
            context.capture.capture_fingerprint,
            candidate.expected_post_capture_fingerprint,
        ]
        report = await service.apply()

        assert report.outcome is DeliveryOutcome.APPLIED
        assert len(context.runner.requests) == 4
        assert all(
            "-Extension CustomerPatch" in command for command in context.runner.command_texts
        )
        assert source_tree_fingerprint(context.capture.extensions[0].source_root) == (
            target.expected_source_fingerprint
        )
    finally:
        workspace.cleanup()
