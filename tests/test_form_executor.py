from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Any, cast

import pytest

from agent._planner_state import apply_plan
from agent.form_executor import FormExecutor
from agent.form_intent import semantic_form_reference
from agent.planner import (
    ExpectedMutationClass,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlanStep,
    PlanStepKind,
    VerificationStep,
)
from agent.state import AcceptanceCriterion, TaskState, TaskStatus, VerificationKind
from tests.executor_test_support import NOW, FakeWorkspace
from tools.forms import (
    AddBoundInputFieldRequest,
    FormAnalysis,
    FormAnalysisResult,
    FormAttestation,
    FormAttestationResult,
    FormCapability,
    FormCapabilityManifest,
    FormControl,
    FormEditReceipt,
    FormEditResult,
    FormFailure,
    FormFailureKind,
    FormOperationName,
    FormToolProvenance,
    FormTools,
    FormToolScript,
    form_source_path,
)
from tools.onec import (
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    MutationEffect,
    OneCTools,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceKind,
    ResourceRef,
    Retryability,
    SourcePath,
)
from tools.onec import EvidenceKind as ToolEvidenceKind
from tools.onec import EvidenceRef as ToolEvidenceRef
from tools.onec import MutationState as ToolMutationState
from tools.workspace import DiffStat, Workspace, WorkspaceDiff, WorkspacePath, WorkspaceSnapshot

TARGET = ConfigurationTarget("Catalog", "GoldenItem")
REQUEST = AddBoundInputFieldRequest(TARGET, "ItemForm", "GoldenCode", "Code")
FORM_WS = form_source_path(TARGET, REQUEST.form_name)
FORM = SourcePath(FORM_WS.value)
OBJECT = SourcePath("Catalogs/GoldenItem.xml")
OBJECT_WS = WorkspacePath(OBJECT.value)
CONFIGURATION = ResourceRef(ResourceKind.CONFIGURATION, "infobase-configuration")
BASE_FORM = (
    b"<Form><ChildItems><InputField name='Name'>"
    b"<DataPath>\xd0\x9e\xd0\xb1\xd1\x8a\xd0\xb5\xd0\xba\xd1\x82.Description</DataPath>"
    b"</InputField></ChildItems></Form>\n"
)
EDITED_FORM = (
    b"<Form><ChildItems><InputField name='Name'>"
    b"<DataPath>\xd0\x9e\xd0\xb1\xd1\x8a\xd0\xb5\xd0\xba\xd1\x82.Description</DataPath>"
    b"</InputField><InputField name='GoldenCode'>"
    b"<DataPath>\xd0\x9e\xd0\xb1\xd1\x8a\xd0\xb5\xd0\xba\xd1\x82.Code</DataPath>"
    b"</InputField></ChildItems></Form>\n"
)
GROUP_REQUEST = AddBoundInputFieldRequest(
    TARGET,
    "ItemForm",
    "GoldenGroupedCode",
    "Code",
    group_name="GoldenGroup",
)
EDITED_GROUP_FORM = (
    b"<Form><ChildItems><InputField name='Name'>"
    b"<DataPath>\xd0\x9e\xd0\xb1\xd1\x8a\xd0\xb5\xd0\xba\xd1\x82.Description</DataPath>"
    b"</InputField><UsualGroup name='GoldenGroup'><ChildItems>"
    b"<InputField name='GoldenGroupedCode'>"
    b"<DataPath>\xd0\x9e\xd0\xb1\xd1\x8a\xd0\xb5\xd0\xba\xd1\x82.Code</DataPath>"
    b"</InputField></ChildItems></UsualGroup></ChildItems></Form>\n"
)
OBJECT_XML = b"<Catalog><Properties><Name>GoldenItem</Name></Properties></Catalog>\n"
PROVENANCE = FormToolProvenance(
    "Nikolay-Shirokov/cc-1c-skills",
    "fddaca37e7ca1054be980e7438f2f71330540fd3",
    (
        FormToolScript("form-info", "form-info/scripts/form-info.ps1", "a" * 64),
        FormToolScript("form-edit", "form-edit/scripts/form-edit.ps1", "b" * 64),
        FormToolScript("form-validate", "form-validate/scripts/form-validate.ps1", "c" * 64),
    ),
)


class FormWorkspace(FakeWorkspace):
    def __init__(self) -> None:
        super().__init__()
        self._files = {WorkspacePath("README.fixture"): b"fixture\n"}


class NamespacedFormWorkspace(FormWorkspace):
    def public_diff_path(self, path: WorkspacePath) -> WorkspacePath:
        return WorkspacePath(f"extension/{path.value}")

    def diff(
        self,
        snapshot: WorkspaceSnapshot,
        *,
        context_lines: int = 3,
        max_patch_chars: int = 200_000,
    ) -> WorkspaceDiff:
        result = super().diff(
            snapshot,
            context_lines=context_lines,
            max_patch_chars=max_patch_chars,
        )
        stats = tuple(
            DiffStat(
                WorkspacePath(f"extension/{item.path.value}"),
                item.kind,
                item.added_lines,
                item.removed_lines,
                item.before_size,
                item.after_size,
            )
            for item in result.stats
        )
        patch = result.patch.replace("--- a/", "--- a/extension/").replace(
            "+++ b/", "+++ b/extension/"
        )
        return WorkspaceDiff(result.base_snapshot, stats, patch, result.truncated)


class FakeFormTools:
    def __init__(self, workspace: FormWorkspace, mode: str = "success") -> None:
        self.workspace = workspace
        self.mode = mode
        self.calls: list[str] = []

    def capabilities(self) -> FormCapabilityManifest:
        return FormCapabilityManifest(
            tuple(
                FormCapability(
                    operation,
                    True,
                    ("Catalog", "Document"),
                    provenance=PROVENANCE,
                )
                for operation in FormOperationName
            )
        )

    async def analyze_form(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls,
    ) -> FormAnalysisResult:
        del controls
        self.calls.append("analyze_form")
        current = self.workspace.read_bytes(FORM_WS)
        return FormAnalysisResult(
            FormOperationName.ANALYZE_FORM,
            OperationStatus.SUCCEEDED,
            0.01,
            request,
            analysis=FormAnalysis(
                TARGET,
                request.form_name,
                FORM_WS,
                hashlib.sha256(current).hexdigest(),
                (FormControl("Name", "InputField", "Объект.Description"),),
            ),
        )

    async def add_bound_input_field(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls,
    ) -> FormEditResult:
        del controls
        self.calls.append("add_bound_input_field")
        before = self.workspace.read_bytes(FORM_WS)
        if self.mode == "unknown":
            return FormEditResult(
                FormOperationName.ADD_BOUND_INPUT_FIELD,
                OperationStatus.UNKNOWN,
                0.01,
                request,
                failure=FormFailure(
                    FormFailureKind.UNKNOWN_STATE,
                    "editor response lost",
                    Retryability.AFTER_RECONCILIATION,
                    ToolMutationState.UNKNOWN,
                ),
            )
        self.workspace.write_bytes(FORM_WS, EDITED_FORM)
        if self.mode == "validation-failure":
            return FormEditResult(
                FormOperationName.ADD_BOUND_INPUT_FIELD,
                OperationStatus.FAILED,
                0.01,
                request,
                failure=FormFailure(
                    FormFailureKind.VALIDATION_FAILED,
                    "form-validate rejected generated form",
                    Retryability.NEVER,
                    ToolMutationState.MUTATED,
                ),
            )
        return FormEditResult(
            FormOperationName.ADD_BOUND_INPUT_FIELD,
            OperationStatus.SUCCEEDED,
            0.01,
            request,
            receipt=FormEditReceipt(
                TARGET,
                request.form_name,
                request.control_name,
                request.data_path,
                FORM_WS,
                hashlib.sha256(before).hexdigest(),
                hashlib.sha256(EDITED_FORM).hexdigest(),
                PROVENANCE,
            ),
        )

    async def attest_bound_input_field(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls,
    ) -> FormAttestationResult:
        del controls
        self.calls.append("attest_bound_input_field")
        current = self.workspace.read_bytes(FORM_WS)
        if current != EDITED_FORM:
            raise AssertionError("post-load dump must reproduce edited form")
        return FormAttestationResult(
            FormOperationName.ATTEST_BOUND_INPUT_FIELD,
            OperationStatus.SUCCEEDED,
            0.01,
            request,
            attestation=FormAttestation(
                TARGET,
                request.form_name,
                request.control_name,
                request.data_path,
                FORM_WS,
                hashlib.sha256(current).hexdigest(),
                PROVENANCE.attestation_id,
            ),
        )


class GroupFormTools(FakeFormTools):
    async def add_bound_input_group(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls,
    ) -> FormEditResult:
        del controls
        self.calls.append("add_bound_input_group")
        before = self.workspace.read_bytes(FORM_WS)
        self.workspace.write_bytes(FORM_WS, EDITED_GROUP_FORM)
        return FormEditResult(
            FormOperationName.ADD_BOUND_INPUT_GROUP,
            OperationStatus.SUCCEEDED,
            0.01,
            request,
            receipt=FormEditReceipt(
                TARGET,
                request.form_name,
                request.control_name,
                request.data_path,
                FORM_WS,
                hashlib.sha256(before).hexdigest(),
                hashlib.sha256(EDITED_GROUP_FORM).hexdigest(),
                PROVENANCE,
                request.group_name,
            ),
        )

    async def attest_bound_input_field(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls,
    ) -> FormAttestationResult:
        del controls
        self.calls.append("attest_bound_input_field")
        current = self.workspace.read_bytes(FORM_WS)
        if current != EDITED_GROUP_FORM:
            raise AssertionError("post-load dump must reproduce grouped edited form")
        return FormAttestationResult(
            FormOperationName.ATTEST_BOUND_INPUT_FIELD,
            OperationStatus.SUCCEEDED,
            0.01,
            request,
            attestation=FormAttestation(
                TARGET,
                request.form_name,
                request.control_name,
                request.data_path,
                FORM_WS,
                hashlib.sha256(current).hexdigest(),
                PROVENANCE.attestation_id,
                request.group_name,
            ),
        )


class FakePlatformTools:
    def __init__(self, workspace: FormWorkspace) -> None:
        self.workspace = workspace
        self.calls: list[str] = []
        self.dump_count = 0
        self.database_form = BASE_FORM
        self.load_result: OperationResult[None] | None = None
        self.loaded_paths: tuple[SourcePath, ...] | None = None
        self.loaded_scope: OperationScope | None = None

    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            (
                _cap(CapabilityName.DUMP_OBJECTS, MutationEffect.WORKSPACE, partial=True),
                _cap(CapabilityName.LOAD_CHANGES, MutationEffect.INFOBASE, partial=True),
                _cap(CapabilityName.CHECK_CONFIGURATION, MutationEffect.READ_ONLY),
                _cap(CapabilityName.UPDATE_DATABASE, MutationEffect.INFOBASE),
                _cap(CapabilityName.RUN_TEST, MutationEffect.INFOBASE),
            )
        )

    async def dump_objects(
        self,
        targets: tuple[ConfigurationTarget, ...],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        del controls
        self.calls.append("dump_objects")
        self.dump_count += 1
        assert targets == (TARGET,)
        self.workspace.write_bytes(OBJECT_WS, OBJECT_XML)
        self.workspace.write_bytes(FORM_WS, self.database_form)
        return OperationResult(
            CapabilityName.DUMP_OBJECTS,
            OperationStatus.SUCCEEDED,
            0.01,
            scope,
            value=(OBJECT, FORM),
            affected_resources=scope.resources,
            evidence=(
                ToolEvidenceRef(
                    f"dump-{self.dump_count}",
                    ToolEvidenceKind.SOURCE_DUMP,
                    "memory://form-dump",
                ),
            ),
        )

    async def load_changes(
        self,
        paths: tuple[SourcePath, ...],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[None]:
        del controls
        self.calls.append("load_changes")
        self.loaded_paths = paths
        self.loaded_scope = scope
        result = self.load_result or OperationResult(
            CapabilityName.LOAD_CHANGES,
            OperationStatus.SUCCEEDED,
            0.01,
            scope,
            affected_resources=scope.resources,
            evidence=(
                ToolEvidenceRef(
                    "load",
                    ToolEvidenceKind.NATIVE_RESULT,
                    "memory://form-load",
                ),
            ),
        )
        if result.succeeded:
            self.database_form = self.workspace.read_bytes(FORM_WS)
        return result

    async def check_configuration(
        self,
        controls: OperationControls,
    ) -> OperationResult[None]:
        del controls
        self.calls.append("check_configuration")
        return OperationResult(
            CapabilityName.CHECK_CONFIGURATION,
            OperationStatus.SUCCEEDED,
            0.01,
            OperationScope.full(),
            evidence=(
                ToolEvidenceRef(
                    "check",
                    ToolEvidenceKind.NATIVE_RESULT,
                    "memory://designer-check",
                ),
            ),
        )

    async def update_database(self, controls: OperationControls) -> OperationResult[None]:
        del controls
        self.calls.append("update_database")
        return OperationResult(
            CapabilityName.UPDATE_DATABASE,
            OperationStatus.SUCCEEDED,
            0.01,
            OperationScope.full(),
            affected_resources=(CONFIGURATION,),
            evidence=(
                ToolEvidenceRef(
                    "update",
                    ToolEvidenceKind.NATIVE_RESULT,
                    "memory://database-update",
                ),
            ),
        )


def _cap(
    name: CapabilityName,
    effect: MutationEffect,
    *,
    partial: bool = False,
) -> Capability:
    return Capability(name, True, effect, partial, effect is not MutationEffect.READ_ONLY, True)


def _state_and_plan() -> tuple[TaskState, Plan]:
    designer = AcceptanceCriterion(
        "designer-clean",
        1,
        "Managed-form source passes full Designer validation.",
        VerificationKind.DESIGNER,
    )
    enterprise = AcceptanceCriterion(
        "field-usable",
        1,
        "Requested field is visible and usable in 1C:Enterprise.",
        VerificationKind.ENTERPRISE,
    )
    reference = semantic_form_reference(REQUEST)
    plan = Plan(
        plan_id="plan-form-30",
        revision=1,
        task_id="task-form-30",
        task_goal="Add a GoldenCode field bound to existing Code on ItemForm.",
        rationale="Use the exact discovered managed form and semantic form editor.",
        change_class=PlanChangeClass.FORM,
        expected_mutation=ExpectedMutationClass.CONFIGURATION_CHANGE,
        resources=(
            PlannedResource(
                "form",
                PlannedResourceKind.CONFIGURATION_TARGET,
                reference,
                True,
                "Exact existing managed form selected by discovery.",
                ("form-evidence",),
            ),
        ),
        implementation_steps=(
            PlanStep(
                "author",
                PlanStepKind.IMPLEMENTATION,
                "Dump and semantically author the exact managed form.",
                ("form",),
                (CapabilityName.DUMP_OBJECTS,),
                (),
                True,
            ),
            PlanStep(
                "load",
                PlanStepKind.IMPLEMENTATION,
                "Load only the parent metadata object containing the changed form.",
                ("form",),
                (CapabilityName.LOAD_CHANGES,),
                ("author",),
                True,
            ),
        ),
        required_capabilities=(
            CapabilityName.DUMP_OBJECTS,
            CapabilityName.LOAD_CHANGES,
            CapabilityName.CHECK_CONFIGURATION,
            CapabilityName.RUN_TEST,
        ),
        preconditions=(),
        risks=(),
        unknowns=(),
        verification_steps=(
            VerificationStep(
                "designer",
                VerificationKind.DESIGNER,
                "Run full Designer validation.",
                ("form",),
                ("designer-clean",),
                CapabilityName.CHECK_CONFIGURATION,
            ),
            VerificationStep(
                "enterprise",
                VerificationKind.ENTERPRISE,
                "Verify field usability in 1C:Enterprise.",
                ("form",),
                ("field-usable",),
                CapabilityName.RUN_TEST,
            ),
        ),
        acceptance_criteria=(designer, enterprise),
        provenance_ids=("form-evidence",),
    )
    state = TaskState.create(
        task_id=plan.task_id,
        goal=plan.task_goal,
        created_at=NOW,
    ).transition(TaskStatus.PLANNING, updated_at=NOW)
    state = apply_plan(state, plan, now=NOW)
    return state, plan


@pytest.mark.asyncio
async def test_form_executor_loads_exact_form_scope_and_updates_database_once() -> None:
    workspace = FormWorkspace()
    platform = FakePlatformTools(workspace)
    forms = FakeFormTools(workspace)
    state, plan = _state_and_plan()

    result = await FormExecutor(
        cast(FormTools, forms),
        cast(OneCTools, platform),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        attempt_id="form-attempt-1",
        now=NOW,
    )

    assert result.decision.value == "succeeded"
    assert result.state.status is TaskStatus.VERIFYING
    assert platform.loaded_paths == (FORM,)
    assert platform.loaded_scope == OperationScope.partial((ResourceRef.from_target(TARGET),))
    assert platform.calls == [
        "dump_objects",
        "load_changes",
        "check_configuration",
        "update_database",
        "dump_objects",
    ]
    assert forms.calls == [
        "analyze_form",
        "add_bound_input_field",
        "attest_bound_input_field",
    ]
    assert result.source_mutations[0].path == FORM


@pytest.mark.asyncio
async def test_form_executor_does_not_require_raw_paths_in_snapshot_manifest() -> None:
    workspace = NamespacedFormWorkspace()
    platform = FakePlatformTools(workspace)
    forms = FakeFormTools(workspace)
    state, plan = _state_and_plan()

    result = await FormExecutor(
        cast(FormTools, forms),
        cast(OneCTools, platform),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        attempt_id="form-namespaced-attempt-1",
        now=NOW,
    )

    assert result.decision.value == "succeeded"
    assert result.state.status is TaskStatus.VERIFYING
    assert result.source_mutations[0].path == FORM


@pytest.mark.asyncio
async def test_form_executor_dispatches_grouped_semantic_plan_to_group_operation() -> None:
    workspace = FormWorkspace()
    platform = FakePlatformTools(workspace)
    forms = GroupFormTools(workspace)
    _state, plan = _state_and_plan()
    grouped_plan = replace(
        plan,
        plan_id="plan-form-group",
        resources=(
            replace(
                plan.resources[0],
                reference=semantic_form_reference(GROUP_REQUEST),
            ),
        ),
    )
    grouped_state = TaskState.create(
        task_id=grouped_plan.task_id,
        goal=grouped_plan.task_goal,
        created_at=NOW,
    ).transition(TaskStatus.PLANNING, updated_at=NOW)
    grouped_state = apply_plan(grouped_state, grouped_plan, now=NOW)

    result = await FormExecutor(
        cast(FormTools, forms),
        cast(OneCTools, platform),
        cast(Workspace, workspace),
    ).execute(
        grouped_state,
        grouped_plan,
        attempt_id="form-group-attempt-1",
        now=NOW,
    )

    assert result.decision.value == "succeeded"
    assert result.state.status is TaskStatus.VERIFYING
    assert forms.calls == [
        "analyze_form",
        "add_bound_input_group",
        "attest_bound_input_field",
    ]
    edit_evidence = next(
        item
        for item in result.state.evidence
        if item.operation_id == "form-group-attempt-1:3:add_bound_input_group"
    )
    assert "group=GoldenGroup" in edit_evidence.summary
    source_hash_evidence = next(
        item for item in result.state.evidence if item.source == "workspace.source-hash"
    )
    assert source_hash_evidence.operation_id == "form-group-attempt-1:3:add_bound_input_group"


@pytest.mark.asyncio
async def test_form_validation_failure_rolls_back_before_infobase_load() -> None:
    workspace = FormWorkspace()
    platform = FakePlatformTools(workspace)
    forms = FakeFormTools(workspace, "validation-failure")
    state, plan = _state_and_plan()

    result = await FormExecutor(
        cast(FormTools, forms),
        cast(OneCTools, platform),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        attempt_id="form-attempt-1",
        now=NOW,
    )

    assert result.decision.value == "failed"
    assert result.rolled_back
    assert workspace.rollback_count == 1
    assert "load_changes" not in platform.calls


@pytest.mark.asyncio
async def test_form_unknown_state_blocks_without_rollback_or_load() -> None:
    workspace = FormWorkspace()
    platform = FakePlatformTools(workspace)
    forms = FakeFormTools(workspace, "unknown")
    state, plan = _state_and_plan()

    result = await FormExecutor(
        cast(FormTools, forms),
        cast(OneCTools, platform),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        attempt_id="form-attempt-1",
        now=NOW,
    )

    assert result.decision.value == "unknown"
    assert result.state.status is TaskStatus.BLOCKED
    assert not result.rolled_back
    assert workspace.rollback_count == 0
    assert "load_changes" not in platform.calls


@pytest.mark.asyncio
async def test_form_load_failure_with_known_no_mutation_restores_source() -> None:
    workspace = FormWorkspace()
    platform = FakePlatformTools(workspace)
    forms = FakeFormTools(workspace)
    state, plan = _state_and_plan()
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))
    platform.load_result = OperationResult(
        CapabilityName.LOAD_CHANGES,
        OperationStatus.FAILED,
        0.01,
        scope,
        failure=OperationFailure(
            FailureKind.LOAD,
            "controlled load failure",
            Retryability.SAFE,
            ToolMutationState.NOT_MUTATED,
        ),
    )

    result = await FormExecutor(
        cast(FormTools, forms),
        cast(OneCTools, platform),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        attempt_id="form-attempt-1",
        now=NOW,
    )

    assert result.decision.value == "failed"
    assert result.rolled_back
    assert workspace.rollback_count == 1
    assert "check_configuration" not in platform.calls
