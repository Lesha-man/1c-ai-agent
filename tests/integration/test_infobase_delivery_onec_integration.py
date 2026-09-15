from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Callable
from pathlib import Path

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
    AcceptanceCriterion,
    CriterionResult,
    EvidenceKind,
    EvidenceRef,
    PlanRevision,
    TaskState,
    TaskStatus,
    VerificationKind,
)
from integrations._infobase_delivery_content import capture_content_fingerprint
from integrations.infobase_delivery import (
    DeliveryApproval,
    DeliveryMutationState,
    DeliveryOutcome,
    InfobaseDeliveryService,
    InfobaseDeliveryStore,
)
from integrations.infobase_extension_state import create_product_infobase_intake
from integrations.infobase_intake import (
    InfobaseCredentials,
    InfobaseIntakeSettings,
    InfobasePurpose,
    InfobaseTransport,
    SelectedInfobase,
)
from integrations.infobase_runtime import prepare_infobase_runtime_input
from integrations.resumable_workspace import ResumableFilesystemWorkspace
from tests.integration.onec_baseline import OneCTestBaseline
from tools.onec import CapabilityName, OperationControls
from tools.workspace import WorkspacePath

_MODULE = WorkspacePath("CommonModules/М/Ext/Module.bsl")
_MARKER = b"\r\n// issue-98 delivery integration marker\r\n"
_BINDING = "9" * 64
_T0 = "2026-09-15T12:00:00+00:00"
_T1 = "2026-09-15T12:01:00+00:00"
_T2 = "2026-09-15T12:02:00+00:00"
_T3 = "2026-09-15T12:03:00+00:00"
_T4 = "2026-09-15T12:04:00+00:00"


def _cleanup_owned(actions: tuple[Callable[[], None], ...], paths: dict[str, Path]) -> None:
    errors: list[Exception] = []
    for action in actions:
        try:
            action()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    print(
        "INFOBASE_DELIVERY_CLEANUP="
        + json.dumps(
            {
                **{name: not path.exists() for name, path in paths.items()},
                "cleanup_errors": [type(error).__name__ for error in errors],
            },
            sort_keys=True,
        )
    )
    if errors:
        raise ExceptionGroup("owned delivery cleanup failed", errors)


class _Gate:
    def authorize_authoritative_verification(
        self,
        state: TaskState,
        plan: Plan,
    ) -> tuple[str | None, str | None]:
        del state, plan
        return _BINDING, None


def _verified_state_and_plan() -> tuple[TaskState, Plan]:
    criterion = AcceptanceCriterion(
        "designer",
        1,
        "The exact candidate passes authoritative Designer verification.",
        VerificationKind.DESIGNER,
    )
    goal = "Apply the verified issue-98 marker back to the selected DEV/TEST base"
    resource = PlannedResource(
        "module",
        PlannedResourceKind.SOURCE_PATH,
        _MODULE.value,
        True,
        "The captured fixture module is the only changed source resource.",
        ("capture-target",),
    )
    plan = Plan(
        "plan-98-real",
        1,
        "task-98-real",
        goal,
        "Deliver one already-verified source edit without model authoring.",
        PlanChangeClass.CODE_ONLY,
        ExpectedMutationClass.SOURCE_EDIT,
        (resource,),
        (
            PlanStep(
                "edit",
                PlanStepKind.IMPLEMENTATION,
                "Edit the internal source candidate only.",
                (resource.resource_id,),
                (CapabilityName.WRITE_TEXT,),
                (),
                True,
            ),
        ),
        (
            CapabilityName.WRITE_TEXT,
            CapabilityName.CHECK_CONFIGURATION,
        ),
        ("The selected DEV/TEST capture remains the delivery baseline.",),
        ("Destination drift must block Apply.",),
        (),
        (
            VerificationStep(
                "designer",
                VerificationKind.DESIGNER,
                "Designer verification passed for the exact candidate.",
                (resource.resource_id,),
                (criterion.criterion_id,),
                CapabilityName.CHECK_CONFIGURATION,
            ),
        ),
        (criterion,),
        (),
    )

    state = TaskState.create(
        task_id=plan.task_id,
        goal=goal,
        created_at=_T0,
        acceptance_criteria=(criterion,),
    )
    state = state.add_plan_revision(
        PlanRevision(
            revision=1,
            plan_id=plan.plan_id,
            created_at=_T0,
            summary="One bounded source-only delivery candidate",
        ),
        updated_at=_T0,
    )
    state = state.transition(TaskStatus.PLANNING, updated_at=_T0)
    state = state.transition(TaskStatus.EXECUTING, updated_at=_T1)

    acceptance = EvidenceRef(
        evidence_id="delivery-designer-pass",
        kind=EvidenceKind.ACCEPTANCE,
        source="integration.delivery.designer",
        recorded_at=_T2,
        summary="The candidate passed authoritative Designer verification before delivery.",
        artifact_ref="integration:delivery-designer-pass",
        criterion_id=criterion.criterion_id,
        criterion_revision=criterion.revision,
        verification_kind=criterion.verification_kind,
        authoritative=True,
    )
    state = state.add_evidence(acceptance, updated_at=_T2)
    state = state.set_criterion_result(
        criterion.criterion_id,
        CriterionResult.PASSED,
        evidence_ids=(acceptance.evidence_id,),
        updated_at=_T2,
    )
    state = state.add_evidence(
        EvidenceRef(
            evidence_id=f"final-review:{_BINDING[:16]}:round-1:pass",
            kind=EvidenceKind.IMPLEMENTATION,
            source="agent.final-review.decision",
            recorded_at=_T3,
            summary=f"decision=pass; candidate={_BINDING}; reason=integration preverified",
            artifact_ref=f"final-review:sha256:{_BINDING}:round:1",
        ),
        updated_at=_T3,
    )
    state = state.add_evidence(
        EvidenceRef(
            evidence_id=f"authoritative-verification:{_BINDING[:16]}:1",
            kind=EvidenceKind.IMPLEMENTATION,
            source="agent.authoritative-verification.invocation",
            recorded_at=_T3,
            summary=f"candidate_fingerprint={_BINDING}; invocation=1",
            artifact_ref=f"authoritative-verification:sha256:{_BINDING}:invocation:1",
        ),
        updated_at=_T3,
    )
    state = state.transition(TaskStatus.VERIFYING, updated_at=_T3)
    state = state.transition(TaskStatus.COMPLETED, updated_at=_T4)
    return state, plan


def _tree_diff(left: Path, right: Path, *, limit: int = 20) -> tuple[str, ...]:
    left_files = {
        path.relative_to(left).as_posix(): path for path in left.rglob("*") if path.is_file()
    }
    right_files = {
        path.relative_to(right).as_posix(): path for path in right.rglob("*") if path.is_file()
    }
    result: list[str] = []
    for relative in sorted(set(left_files) | set(right_files)):
        left_path = left_files.get(relative)
        right_path = right_files.get(relative)
        if left_path is None:
            result.append(f"added:{relative}")
        elif right_path is None:
            result.append(f"missing:{relative}")
        else:
            left_raw = left_path.read_bytes()
            right_raw = right_path.read_bytes()
            if left_raw != right_raw:
                result.append(
                    "changed:"
                    f"{relative}:"
                    f"left={len(left_raw)}/{hashlib.sha256(left_raw).hexdigest()[:16]}:"
                    f"right={len(right_raw)}/{hashlib.sha256(right_raw).hexdigest()[:16]}"
                )
        if len(result) >= limit:
            break
    return tuple(result)


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_verified_candidate_applies_back_to_same_selected_file_infobase(
    tmp_path: Path,
    onec_testconfiguration_baseline: OneCTestBaseline,
) -> None:
    baseline = onec_testconfiguration_baseline
    controls = OperationControls(timeout_seconds=300)
    selected_path = baseline.clone_to(tmp_path / "selected-delivery")
    selected = SelectedInfobase(
        "Issue 98 controlled DEV",
        InfobasePurpose.DEV_TEST,
        InfobaseTransport.FILE,
        file_path=selected_path,
    )
    credentials = InfobaseCredentials()
    intake = create_product_infobase_intake(
        InfobaseIntakeSettings(
            baseline.executable,
            tmp_path / "initial-capture",
            tmp_path / "initial-capture-evidence",
        )
    )
    verify_intake = create_product_infobase_intake(
        InfobaseIntakeSettings(
            baseline.executable,
            tmp_path / "post-capture",
            tmp_path / "post-capture-evidence",
        )
    )
    workspace: ResumableFilesystemWorkspace | None = None

    try:
        prepared = await prepare_infobase_runtime_input(
            intake,
            selected,
            credentials,
            controls,
        )
        workspace = ResumableFilesystemWorkspace(
            prepared.workspace_root,
            state_root=tmp_path / "delivery-workspace-state",
        )
        workspace.create_task_baseline()
        original = workspace.read_bytes(_MODULE)
        assert _MARKER.strip() not in original
        workspace.write_bytes(_MODULE, original + _MARKER)

        state, plan = _verified_state_and_plan()
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        service = InfobaseDeliveryService(
            state=state,
            plan=plan,
            gate=_Gate(),
            workspace=workspace,
            prepared=prepared,
            selected=selected,
            credentials=credentials,
            mutation_target=MutationTarget.BASE_CONFIGURATION,
            extension_name="OneCAIAgent",
            onec_executable=baseline.executable,
            store=InfobaseDeliveryStore(task_dir),
            evidence_root=tmp_path / "delivery-evidence",
        )
        candidate = service.prepare_candidate()
        service.record_approval(
            DeliveryApproval.for_candidate(
                candidate,
                approval_id="issue-98-real-approval",
                approved_at=_T4,
            )
        )

        report = await service.apply(controls)
        post_capture = await verify_intake.prepare(selected, credentials, controls)
        delivered_module = post_capture.base_source_root.joinpath(*_MODULE.parts).read_bytes()
        differences = _tree_diff(workspace.root, post_capture.base_source_root)
        print(
            "INFOBASE_DELIVERY_EVIDENCE="
            + json.dumps(
                {
                    "report": report.to_dict(),
                    "observed_content_fingerprint": capture_content_fingerprint(post_capture),
                    "observed_raw_capture_fingerprint": post_capture.capture_fingerprint,
                    "delivered_module_sha256": hashlib.sha256(delivered_module).hexdigest(),
                    "marker_present": _MARKER.strip() in delivered_module,
                    "tree_diff": differences,
                },
                sort_keys=True,
            )
        )

        assert _MARKER.strip() in delivered_module
        assert report.outcome is DeliveryOutcome.APPLIED, (
            f"delivery={report.outcome.value}; reason={report.reason}; tree_diff={differences}"
        )
        assert report.mutation_state is DeliveryMutationState.MUTATED
        assert report.destination_identity == selected.destination_identity
        assert report.post_apply_capture_fingerprint == candidate.expected_post_capture_fingerprint
        assert (
            capture_content_fingerprint(post_capture) == candidate.expected_post_capture_fingerprint
        )
        assert post_capture.capture_fingerprint != candidate.expected_post_capture_fingerprint
        assert len(differences) == 1
        assert differences[0].startswith("changed:ConfigDumpInfo.xml:")
    finally:
        actions: list[Callable[[], None]] = []
        if workspace is not None:
            actions.append(workspace.cleanup)
        if verify_intake.settings.capture_root.exists():
            actions.append(verify_intake.cleanup)
        if intake.settings.capture_root.exists():
            actions.append(intake.cleanup)
        if selected_path.exists():
            actions.append(lambda: shutil.rmtree(selected_path, ignore_errors=False))
        _cleanup_owned(
            tuple(actions),
            {
                "selected_removed": selected_path,
                "initial_capture_removed": intake.settings.capture_root,
                "post_capture_removed": verify_intake.settings.capture_root,
            },
        )
