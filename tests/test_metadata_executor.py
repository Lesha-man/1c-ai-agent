from __future__ import annotations

import hashlib
from typing import cast

import pytest

from agent._planner_state import apply_plan
from agent.executor import ExecutionDecision, ExecutionResult
from agent.metadata_executor import MetadataExecutor
from agent.planner import (
    ExpectedMutationClass,
    MetadataPlanRequest,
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
from tools.metadata import (
    AddAttributeRequest,
    MetadataAttestationResult,
    MetadataAttributeAttestation,
    MetadataAttributeDefinition,
    MetadataAttributeType,
    MetadataCapability,
    MetadataCapabilityManifest,
    MetadataEditReceipt,
    MetadataEditResult,
    MetadataFailure,
    MetadataFailureKind,
    MetadataOperationName,
    MetadataScalarKind,
    MetadataToolProvenance,
    MetadataTools,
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
from tools.workspace import Workspace, WorkspacePath

TARGET = ConfigurationTarget("Catalog", "GoldenItem")
SOURCE = SourcePath("Catalogs/GoldenItem.xml")
SOURCE_WS = WorkspacePath(SOURCE.value)
OTHER = SourcePath("Catalogs/Other.xml")
OTHER_WS = WorkspacePath(OTHER.value)
CONFIGURATION_SOURCE = SourcePath("Configuration.xml")
CONFIGURATION_WS = WorkspacePath(CONFIGURATION_SOURCE.value)
BASE_XML = b"<Catalog><Properties><Name>GoldenItem</Name></Properties><ChildObjects /></Catalog>\n"
EDITED_XML = (
    b"<Catalog><Properties><Name>GoldenItem</Name></Properties><ChildObjects>"
    b"<Attribute><Properties><Name>NewField</Name></Properties></Attribute>"
    b"</ChildObjects></Catalog>\n"
)
CONFIGURATION = ResourceRef(ResourceKind.CONFIGURATION, "infobase-configuration")
PROVENANCE = MetadataToolProvenance(
    "Nikolay-Shirokov/cc-1c-skills",
    "fddaca37e7ca1054be980e7438f2f71330540fd3",
    "meta-edit",
    ".claude/skills/meta-edit/scripts/meta-edit.ps1",
    "a" * 64,
)


class MetadataWorkspace(FakeWorkspace):
    def __init__(self) -> None:
        super().__init__()
        self._files = {WorkspacePath("README.fixture"): b"fixture\n"}


class FakeMetadataTools:
    def __init__(self, workspace: MetadataWorkspace, mode: str = "success") -> None:
        self.workspace = workspace
        self.mode = mode
        self.calls = 0
        self.attest_calls = 0

    def capabilities(self) -> MetadataCapabilityManifest:
        return MetadataCapabilityManifest(
            (
                MetadataCapability(
                    MetadataOperationName.ADD_ATTRIBUTE,
                    True,
                    ("Catalog", "Document"),
                    (
                        MetadataScalarKind.STRING,
                        MetadataScalarKind.NUMBER,
                        MetadataScalarKind.BOOLEAN,
                    ),
                    provenance=PROVENANCE,
                ),
            )
        )

    async def add_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls,
    ) -> MetadataEditResult:
        del controls
        self.calls += 1
        before = self.workspace.read_bytes(SOURCE_WS)
        if self.mode == "unknown":
            return MetadataEditResult(
                MetadataOperationName.ADD_ATTRIBUTE,
                OperationStatus.UNKNOWN,
                0.01,
                request,
                failure=MetadataFailure(
                    MetadataFailureKind.UNKNOWN_STATE,
                    "editor response was lost",
                    Retryability.AFTER_RECONCILIATION,
                    ToolMutationState.UNKNOWN,
                ),
            )
        self.workspace.write_bytes(SOURCE_WS, EDITED_XML)
        if self.mode == "unrelated":
            self.workspace.write_bytes(OTHER_WS, b"<Catalog />\n")
        if self.mode == "validation-failure":
            return MetadataEditResult(
                MetadataOperationName.ADD_ATTRIBUTE,
                OperationStatus.FAILED,
                0.01,
                request,
                failure=MetadataFailure(
                    MetadataFailureKind.SOURCE_VALIDATION,
                    "generated metadata failed structural validation",
                    Retryability.NEVER,
                    ToolMutationState.MUTATED,
                ),
            )
        return MetadataEditResult(
            MetadataOperationName.ADD_ATTRIBUTE,
            OperationStatus.SUCCEEDED,
            0.01,
            request,
            receipt=MetadataEditReceipt(
                TARGET,
                request.attribute,
                SOURCE_WS,
                hashlib.sha256(before).hexdigest(),
                hashlib.sha256(EDITED_XML).hexdigest(),
                PROVENANCE,
            ),
        )

    async def attest_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls,
    ) -> MetadataAttestationResult:
        del controls
        self.attest_calls += 1
        current = self.workspace.read_bytes(SOURCE_WS)
        if self.mode == "attestation-failure" or current != EDITED_XML:
            return MetadataAttestationResult(
                MetadataOperationName.ADD_ATTRIBUTE,
                OperationStatus.FAILED,
                0.01,
                request,
                failure=MetadataFailure(
                    MetadataFailureKind.SOURCE_VALIDATION,
                    "fresh dump does not contain the requested attribute",
                    Retryability.NEVER,
                ),
            )
        return MetadataAttestationResult(
            MetadataOperationName.ADD_ATTRIBUTE,
            OperationStatus.SUCCEEDED,
            0.01,
            request,
            attestation=MetadataAttributeAttestation(
                TARGET,
                request.attribute,
                SOURCE_WS,
                hashlib.sha256(current).hexdigest(),
                PROVENANCE.attestation_id,
            ),
        )


class FakePlatformTools:
    def __init__(self, workspace: MetadataWorkspace) -> None:
        self.workspace = workspace
        self.calls: list[str] = []
        self.loaded_paths: tuple[SourcePath, ...] | None = None
        self.loaded_scope: OperationScope | None = None
        self.load_result: OperationResult[None] | None = None
        self.update_result: OperationResult[None] | None = None
        self.database_source = BASE_XML
        self.pending_source: bytes | None = None
        self.apply_loaded_on_update = True
        self.initial_dump_mode = "normal"
        self.dump_count = 0

    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            (
                _cap(CapabilityName.DUMP_OBJECTS, MutationEffect.WORKSPACE, partial=True),
                _cap(CapabilityName.LOAD_CHANGES, MutationEffect.INFOBASE, partial=True),
                _cap(CapabilityName.CHECK_CONFIGURATION, MutationEffect.READ_ONLY),
                _cap(CapabilityName.UPDATE_DATABASE, MutationEffect.INFOBASE),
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
        values: tuple[SourcePath, ...]
        if self.dump_count == 1 and self.initial_dump_mode == "wrong-target":
            self.workspace.write_bytes(OTHER_WS, BASE_XML)
            values = (OTHER,)
        elif self.dump_count == 1 and self.initial_dump_mode == "unrelated":
            self.workspace.write_bytes(SOURCE_WS, self.database_source)
            self.workspace.write_bytes(OTHER_WS, BASE_XML)
            values = (SOURCE, OTHER)
        elif self.initial_dump_mode == "root-index":
            self.workspace.write_bytes(SOURCE_WS, self.database_source)
            self.workspace.write_bytes(CONFIGURATION_WS, b"<Configuration />\n")
            values = (SOURCE, CONFIGURATION_SOURCE)
        else:
            self.workspace.write_bytes(SOURCE_WS, self.database_source)
            values = (SOURCE,)
        return OperationResult(
            CapabilityName.DUMP_OBJECTS,
            OperationStatus.SUCCEEDED,
            0.01,
            scope,
            value=values,
            affected_resources=scope.resources,
            evidence=(
                ToolEvidenceRef(
                    f"dump-native-{self.dump_count}",
                    ToolEvidenceKind.SOURCE_DUMP,
                    "memory://metadata-dump",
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
                    "load-native",
                    ToolEvidenceKind.NATIVE_RESULT,
                    "memory://load",
                ),
            ),
        )
        if result.succeeded:
            self.pending_source = self.workspace.read_bytes(SOURCE_WS)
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
                    "check-native",
                    ToolEvidenceKind.NATIVE_RESULT,
                    "memory://check",
                ),
            ),
        )

    async def update_database(
        self,
        controls: OperationControls,
    ) -> OperationResult[None]:
        del controls
        self.calls.append("update_database")
        result = self.update_result or OperationResult(
            CapabilityName.UPDATE_DATABASE,
            OperationStatus.SUCCEEDED,
            0.01,
            OperationScope.full(),
            affected_resources=(CONFIGURATION,),
            evidence=(
                ToolEvidenceRef(
                    "update-native",
                    ToolEvidenceKind.NATIVE_RESULT,
                    "memory://update",
                ),
            ),
        )
        if result.succeeded and self.apply_loaded_on_update and self.pending_source is not None:
            self.database_source = self.pending_source
        return result


def _cap(
    name: CapabilityName,
    effect: MutationEffect,
    *,
    partial: bool = False,
) -> Capability:
    return Capability(name, True, effect, partial, effect is not MutationEffect.READ_ONLY, True)


def _request() -> AddAttributeRequest:
    return AddAttributeRequest(
        TARGET,
        MetadataAttributeDefinition("NewField", MetadataAttributeType.string(50)),
    )


def _state_and_plan() -> tuple[TaskState, Plan]:
    designer = AcceptanceCriterion(
        "designer-clean",
        1,
        "The structural metadata edit remains a valid 1C configuration.",
        VerificationKind.DESIGNER,
    )
    database = AcceptanceCriterion(
        "database-updated",
        1,
        "The required database configuration update completes authoritatively.",
        VerificationKind.DATABASE,
    )
    request = _request()
    plan = Plan(
        plan_id="plan-metadata-29",
        revision=1,
        task_id="task-metadata-29",
        task_goal="Add one typed attribute to the existing GoldenItem catalog.",
        rationale="Use the typed metadata capability and validate structural consequences.",
        change_class=PlanChangeClass.METADATA,
        expected_mutation=ExpectedMutationClass.CONFIGURATION_CHANGE,
        resources=(
            PlannedResource(
                "target",
                PlannedResourceKind.CONFIGURATION_TARGET,
                TARGET.reference,
                True,
                "Existing metadata object selected by discovery.",
                ("discovery-target",),
            ),
        ),
        implementation_steps=(
            PlanStep(
                "dump",
                PlanStepKind.IMPLEMENTATION,
                "Resolve the current source for the exact metadata object.",
                ("target",),
                (CapabilityName.DUMP_OBJECTS,),
                (),
                True,
            ),
            PlanStep(
                "load",
                PlanStepKind.IMPLEMENTATION,
                "Partially load only the attested target metadata source.",
                ("target",),
                (CapabilityName.LOAD_CHANGES,),
                ("dump",),
                True,
            ),
        ),
        required_capabilities=(
            CapabilityName.DUMP_OBJECTS,
            CapabilityName.LOAD_CHANGES,
            CapabilityName.CHECK_CONFIGURATION,
            CapabilityName.UPDATE_DATABASE,
        ),
        preconditions=(),
        risks=(),
        unknowns=(),
        verification_steps=(
            VerificationStep(
                "designer-check",
                VerificationKind.DESIGNER,
                "Run full Designer structural validation.",
                ("target",),
                ("designer-clean",),
                CapabilityName.CHECK_CONFIGURATION,
            ),
            VerificationStep(
                "database-check",
                VerificationKind.DATABASE,
                "Require the current attempt UpdateDBCfg evidence.",
                ("target",),
                ("database-updated",),
                CapabilityName.UPDATE_DATABASE,
            ),
        ),
        acceptance_criteria=(designer, database),
        provenance_ids=(),
        metadata_requests=(MetadataPlanRequest(MetadataOperationName.ADD_ATTRIBUTE, request),),
    )
    state = TaskState.create(
        task_id=plan.task_id,
        goal=plan.task_goal,
        created_at=NOW,
    ).transition(TaskStatus.PLANNING, updated_at=NOW)
    return apply_plan(state, plan, now=NOW), plan


async def _execute(
    metadata: FakeMetadataTools,
    platform: FakePlatformTools,
    workspace: MetadataWorkspace,
) -> ExecutionResult:
    state, plan = _state_and_plan()
    return await MetadataExecutor(
        cast(MetadataTools, metadata),
        cast(OneCTools, platform),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        _request(),
        attempt_id="metadata-attempt-1",
        now=NOW,
    )


@pytest.mark.asyncio
async def test_metadata_executor_runs_exact_structural_pipeline() -> None:
    workspace = MetadataWorkspace()
    metadata = FakeMetadataTools(workspace)
    platform = FakePlatformTools(workspace)

    result = await _execute(metadata, platform, workspace)

    assert result.decision is ExecutionDecision.SUCCEEDED
    assert result.state.status is TaskStatus.VERIFYING
    assert platform.calls == [
        "dump_objects",
        "load_changes",
        "check_configuration",
        "update_database",
        "dump_objects",
    ]
    assert metadata.attest_calls == 1
    assert platform.loaded_paths == (SOURCE,)
    assert platform.loaded_scope == OperationScope.partial((ResourceRef.from_target(TARGET),))
    assert workspace.read_bytes(SOURCE_WS) == EDITED_XML
    assert result.state.current_attempt is None
    finished = result.state.attempts[-1]
    assert finished.status.value == "succeeded"
    assert any(item.capability is CapabilityName.UPDATE_DATABASE for item in finished.tool_outcomes)
    metadata_evidence = next(
        item for item in result.state.evidence if item.source == "MetadataTools.add_attribute"
    )
    assert PROVENANCE.attestation_id in metadata_evidence.summary
    assert PROVENANCE.revision not in metadata_evidence.summary
    assert PROVENANCE.skill_id not in metadata_evidence.summary
    assert any(item.source == "MetadataTools.attest_attribute" for item in result.state.evidence)


@pytest.mark.asyncio
async def test_linked_configuration_index_is_allowed_only_as_dump_materialization() -> None:
    workspace = MetadataWorkspace()
    metadata = FakeMetadataTools(workspace)
    platform = FakePlatformTools(workspace)
    platform.initial_dump_mode = "root-index"

    result = await _execute(metadata, platform, workspace)

    assert result.decision is ExecutionDecision.SUCCEEDED
    assert platform.loaded_paths == (SOURCE,)
    assert CONFIGURATION_SOURCE not in platform.loaded_paths
    assert metadata.attest_calls == 1


@pytest.mark.asyncio
async def test_initial_dump_must_return_exact_target_root() -> None:
    workspace = MetadataWorkspace()
    metadata = FakeMetadataTools(workspace)
    platform = FakePlatformTools(workspace)
    platform.initial_dump_mode = "wrong-target"

    result = await _execute(metadata, platform, workspace)

    assert result.decision is ExecutionDecision.BLOCKED
    assert "exact requested metadata root" in result.reason
    assert metadata.calls == 0
    assert platform.calls == ["dump_objects"]


@pytest.mark.asyncio
async def test_initial_dump_rejects_unrelated_workspace_materialization() -> None:
    workspace = MetadataWorkspace()
    metadata = FakeMetadataTools(workspace)
    platform = FakePlatformTools(workspace)
    platform.initial_dump_mode = "unrelated"

    result = await _execute(metadata, platform, workspace)

    assert result.decision is ExecutionDecision.BLOCKED
    assert "outside the requested metadata object" in result.reason
    assert metadata.calls == 0
    assert platform.calls == ["dump_objects"]


@pytest.mark.asyncio
async def test_unrelated_metadata_churn_blocks_before_load_and_rolls_back() -> None:
    workspace = MetadataWorkspace()
    metadata = FakeMetadataTools(workspace, "unrelated")
    platform = FakePlatformTools(workspace)

    result = await _execute(metadata, platform, workspace)

    assert result.decision is ExecutionDecision.BLOCKED
    assert "outside the exact requested object source" in result.reason
    assert platform.calls == ["dump_objects"]
    assert workspace.read_bytes(SOURCE_WS) == BASE_XML
    assert OTHER_WS not in workspace._files
    assert result.rolled_back


@pytest.mark.asyncio
async def test_mutated_structural_validation_failure_rolls_back_before_load() -> None:
    workspace = MetadataWorkspace()
    metadata = FakeMetadataTools(workspace, "validation-failure")
    platform = FakePlatformTools(workspace)

    result = await _execute(metadata, platform, workspace)

    assert result.decision is ExecutionDecision.FAILED
    assert result.state.status is TaskStatus.VERIFYING
    assert platform.calls == ["dump_objects"]
    assert workspace.read_bytes(SOURCE_WS) == BASE_XML
    assert result.rolled_back


@pytest.mark.asyncio
async def test_known_load_failure_rolls_back_source_before_infobase_mutation() -> None:
    workspace = MetadataWorkspace()
    metadata = FakeMetadataTools(workspace)
    platform = FakePlatformTools(workspace)
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))
    platform.load_result = OperationResult(
        CapabilityName.LOAD_CHANGES,
        OperationStatus.FAILED,
        0.01,
        scope,
        failure=OperationFailure(
            FailureKind.LOAD,
            "load rejected before mutation",
            Retryability.SAFE,
            ToolMutationState.NOT_MUTATED,
        ),
    )

    result = await _execute(metadata, platform, workspace)

    assert result.decision is ExecutionDecision.FAILED
    assert platform.calls == ["dump_objects", "load_changes"]
    assert workspace.read_bytes(SOURCE_WS) == BASE_XML
    assert result.rolled_back


@pytest.mark.asyncio
async def test_update_failure_keeps_source_aligned_with_already_loaded_configuration() -> None:
    workspace = MetadataWorkspace()
    metadata = FakeMetadataTools(workspace)
    platform = FakePlatformTools(workspace)
    platform.update_result = OperationResult(
        CapabilityName.UPDATE_DATABASE,
        OperationStatus.FAILED,
        0.01,
        OperationScope.full(),
        failure=OperationFailure(
            FailureKind.DATABASE_UPDATE,
            "UpdateDBCfg failed before database mutation",
            Retryability.SAFE,
            ToolMutationState.NOT_MUTATED,
        ),
    )

    result = await _execute(metadata, platform, workspace)

    assert result.decision is ExecutionDecision.FAILED
    assert platform.calls[-1] == "update_database"
    assert workspace.read_bytes(SOURCE_WS) == EDITED_XML
    assert not result.rolled_back


@pytest.mark.asyncio
async def test_update_success_without_database_effect_fails_fresh_redump_attestation() -> None:
    workspace = MetadataWorkspace()
    metadata = FakeMetadataTools(workspace)
    platform = FakePlatformTools(workspace)
    platform.apply_loaded_on_update = False

    result = await _execute(metadata, platform, workspace)

    assert result.decision is ExecutionDecision.FAILED
    assert platform.calls[-1] == "dump_objects"
    assert metadata.attest_calls == 1
    assert "post-update typed metadata attestation failed" in result.reason
    assert result.state.status is TaskStatus.VERIFYING
    assert not result.rolled_back


@pytest.mark.asyncio
async def test_unknown_metadata_mutation_blocks_without_rollback_or_replay() -> None:
    workspace = MetadataWorkspace()
    metadata = FakeMetadataTools(workspace, "unknown")
    platform = FakePlatformTools(workspace)

    result = await _execute(metadata, platform, workspace)

    assert result.decision is ExecutionDecision.UNKNOWN
    assert result.state.status is TaskStatus.BLOCKED
    assert metadata.calls == 1
    assert metadata.attest_calls == 0
    assert platform.calls == ["dump_objects"]
    assert not result.rolled_back
