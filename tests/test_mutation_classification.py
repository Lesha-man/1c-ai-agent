from __future__ import annotations

from typing import cast

import pytest

from agent.mutation import (
    DatabaseUpdateRequirement,
    MutationClass,
    MutationUpdateDecision,
    classify_mutation,
    enforce_database_update_policy,
    record_mutation_classification,
)
from agent.planner import PlanChangeClass
from agent.state import PlanRevision, TaskState, TaskStatus
from tools.onec import (
    Capability,
    CapabilityManifest,
    CapabilityName,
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
)
from tools.onec import (
    EvidenceKind as ToolEvidenceKind,
)
from tools.onec import (
    EvidenceRef as ToolEvidenceRef,
)
from tools.onec import (
    MutationState as ToolMutationState,
)
from tools.workspace import ChangeKind, DiffStat, SnapshotId, WorkspaceDiff, WorkspacePath

NOW = "2026-08-14T06:00:00Z"
BASE = SnapshotId("a" * 64)
CONFIGURATION = ResourceRef(ResourceKind.CONFIGURATION, "infobase-configuration")


def _diff(*paths: str) -> WorkspaceDiff:
    return WorkspaceDiff(
        BASE,
        tuple(
            DiffStat(
                WorkspacePath(path),
                ChangeKind.MODIFIED,
                added_lines=1,
                removed_lines=1,
                before_size=10,
                after_size=11,
            )
            for path in paths
        ),
        "test patch",
    )


def _state() -> TaskState:
    state = TaskState.create(task_id="task-26", goal="classify actual mutation", created_at=NOW)
    state = state.transition(TaskStatus.PLANNING, updated_at=NOW)
    state = state.add_plan_revision(
        PlanRevision(1, "plan-26", NOW, "mutation policy test"),
        updated_at=NOW,
    )
    state = state.transition(TaskStatus.EXECUTING, updated_at=NOW)
    return state.start_attempt(
        attempt_id="attempt-26",
        plan_revision=1,
        started_at=NOW,
        intended_scope=("fixture",),
    )


def _success_update() -> OperationResult[None]:
    return OperationResult(
        CapabilityName.UPDATE_DATABASE,
        OperationStatus.SUCCEEDED,
        0.1,
        OperationScope.full(),
        affected_resources=(CONFIGURATION,),
        evidence=(
            ToolEvidenceRef(
                "update-native",
                ToolEvidenceKind.NATIVE_RESULT,
                "memory://update-result",
            ),
        ),
    )


class FakeUpdateTools:
    def __init__(
        self, result: OperationResult[None] | None = None, *, available: bool = True
    ) -> None:
        self.result = result or _success_update()
        self.available = available
        self.update_calls = 0

    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            (
                Capability(
                    CapabilityName.UPDATE_DATABASE,
                    self.available,
                    MutationEffect.INFOBASE,
                    False,
                    True,
                    True,
                    unavailable_reason=None
                    if self.available
                    else "update disabled in TEST composition",
                ),
            )
        )

    async def update_database(
        self,
        controls: OperationControls,
    ) -> OperationResult[None]:
        del controls
        self.update_calls += 1
        return self.result


@pytest.mark.parametrize(
    ("paths", "expected_class", "expected_requirement"),
    [
        (
            ("CommonModules/Calculation/Ext/Module.bsl",),
            MutationClass.CODE_ONLY,
            DatabaseUpdateRequirement.NO,
        ),
        (
            ("Catalogs/Products.xml",),
            MutationClass.METADATA_STRUCTURAL,
            DatabaseUpdateRequirement.YES,
        ),
        (("Configuration.xml",), MutationClass.METADATA_STRUCTURAL, DatabaseUpdateRequirement.YES),
        (
            ("Catalogs/Products/Forms/ItemForm/Ext/Form.xml",),
            MutationClass.FORM_INTERFACE_ONLY,
            DatabaseUpdateRequirement.YES,
        ),
        (
            ("CommonModules/Calculation/Ext/Module.bsl", "Catalogs/Products.xml"),
            MutationClass.MIXED,
            DatabaseUpdateRequirement.UNKNOWN,
        ),
        (("Unrecognized/Thing.xml",), MutationClass.UNKNOWN, DatabaseUpdateRequirement.UNKNOWN),
    ],
)
def test_classify_actual_diff_paths(
    paths: tuple[str, ...],
    expected_class: MutationClass,
    expected_requirement: DatabaseUpdateRequirement,
) -> None:
    classification = classify_mutation(_diff(*paths))
    assert classification.mutation_class is expected_class
    assert classification.database_update_required is expected_requirement
    assert classification.changed_paths == paths
    assert classification.facts


def test_classifier_overflow_bounds_paths_and_preserves_planner_context() -> None:
    paths = tuple(f"Catalogs/Item{index}.xml" for index in range(33))
    classification = classify_mutation(
        _diff(*paths),
        planned_change_class=PlanChangeClass.CODE_ONLY,
    )

    assert classification.mutation_class is MutationClass.UNKNOWN
    assert classification.database_update_required is DatabaseUpdateRequirement.UNKNOWN
    assert classification.changed_paths == paths[:32]
    assert "33 paths" in classification.facts[0]
    assert "bound 32" in classification.facts[0]
    assert any("first 32 path identities" in fact for fact in classification.facts)
    assert any(
        "planner intent=code-only; actual class=unknown" in fact for fact in classification.facts
    )


def test_classification_evidence_preserves_every_fact_chunk() -> None:
    state = _state()
    long_path = "Catalogs/" + "Segment" * 300 + ".xml"
    classification = classify_mutation(_diff(long_path))

    recorded, evidence_ids = record_mutation_classification(
        state,
        classification,
        attempt_id="attempt-26",
        operation_id="attempt-26:classification",
        now=NOW,
    )
    fact_items = [
        item
        for item in recorded.evidence
        if item.evidence_id in evidence_ids and item.source == "mutation.classification.fact"
    ]
    assert len(fact_items) >= 2
    reconstructed = "".join(item.summary.split(": ", 1)[1] for item in fact_items)
    assert reconstructed == classification.facts[0]


def test_noop_is_classified_without_creating_activity() -> None:
    classification = classify_mutation(WorkspaceDiff(BASE, (), ""))
    assert classification.mutation_class is MutationClass.NO_OP
    assert classification.database_update_required is DatabaseUpdateRequirement.NO


def test_planner_intent_is_secondary_to_actual_diff() -> None:
    classification = classify_mutation(
        _diff("Catalogs/Products.xml"),
        planned_change_class=PlanChangeClass.CODE_ONLY,
    )
    assert classification.mutation_class is MutationClass.METADATA_STRUCTURAL
    assert any("planner intent=code-only" in fact for fact in classification.facts)


def test_retry_reclassifies_from_each_actual_diff() -> None:
    first = classify_mutation(_diff("CommonModules/Calculation/Ext/Module.bsl"))
    second = classify_mutation(_diff("Catalogs/Products.xml"))
    assert first.mutation_class is MutationClass.CODE_ONLY
    assert second.mutation_class is MutationClass.METADATA_STRUCTURAL
    assert first.database_update_required is DatabaseUpdateRequirement.NO
    assert second.database_update_required is DatabaseUpdateRequirement.YES


@pytest.mark.asyncio
async def test_code_only_policy_skips_update_and_records_classification() -> None:
    tools = FakeUpdateTools()
    result = await enforce_database_update_policy(
        cast(OneCTools, tools),
        _state(),
        _diff("CommonModules/Calculation/Ext/Module.bsl"),
        attempt_id="attempt-26",
        operation_id="attempt-26:update-policy",
        now=NOW,
        planned_change_class=PlanChangeClass.CODE_ONLY,
    )
    assert result.decision is MutationUpdateDecision.SKIPPED
    assert not result.update_called
    assert tools.update_calls == 0
    assert any(item.source == "mutation.classification" for item in result.state.evidence)


@pytest.mark.asyncio
async def test_structural_policy_updates_exactly_once_and_records_tool_outcome() -> None:
    tools = FakeUpdateTools()
    result = await enforce_database_update_policy(
        cast(OneCTools, tools),
        _state(),
        _diff("Catalogs/Products.xml"),
        attempt_id="attempt-26",
        operation_id="attempt-26:update-database",
        now=NOW,
        planned_change_class=PlanChangeClass.METADATA,
    )
    assert result.decision is MutationUpdateDecision.UPDATED
    assert result.update_called
    assert tools.update_calls == 1
    attempt = result.state.current_attempt
    assert attempt is not None
    assert attempt.tool_outcomes[-1].capability is CapabilityName.UPDATE_DATABASE
    assert attempt.tool_outcomes[-1].evidence_ids


@pytest.mark.asyncio
async def test_form_policy_updates_exactly_once_before_enterprise_acceptance() -> None:
    tools = FakeUpdateTools()
    result = await enforce_database_update_policy(
        cast(OneCTools, tools),
        _state(),
        _diff("Catalogs/Products/Forms/ItemForm/Ext/Form.xml"),
        attempt_id="attempt-26",
        operation_id="attempt-26:update-form-database",
        now=NOW,
        planned_change_class=PlanChangeClass.FORM,
    )
    assert result.classification.mutation_class is MutationClass.FORM_INTERFACE_ONLY
    assert result.classification.database_update_required is DatabaseUpdateRequirement.YES
    assert result.decision is MutationUpdateDecision.UPDATED
    assert result.update_called
    assert tools.update_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "diff",
    [
        _diff("CommonModules/Calculation/Ext/Module.bsl", "Catalogs/Products.xml"),
        _diff("Unknown/Thing.xml"),
        WorkspaceDiff(BASE, (), ""),
    ],
)
async def test_ambiguous_unknown_and_noop_block_before_update(diff: WorkspaceDiff) -> None:
    tools = FakeUpdateTools()
    result = await enforce_database_update_policy(
        cast(OneCTools, tools),
        _state(),
        diff,
        attempt_id="attempt-26",
        operation_id="attempt-26:update-policy",
        now=NOW,
    )
    assert result.decision is MutationUpdateDecision.BLOCKED
    assert tools.update_calls == 0


@pytest.mark.asyncio
async def test_required_update_unavailable_blocks_without_call() -> None:
    tools = FakeUpdateTools(available=False)
    result = await enforce_database_update_policy(
        cast(OneCTools, tools),
        _state(),
        _diff("Documents/Order.xml"),
        attempt_id="attempt-26",
        operation_id="attempt-26:update-policy",
        now=NOW,
    )
    assert result.decision is MutationUpdateDecision.BLOCKED
    assert "update disabled" in result.reason
    assert tools.update_calls == 0


@pytest.mark.asyncio
async def test_known_failed_update_prevents_success_decision() -> None:
    failed: OperationResult[None] = OperationResult(
        CapabilityName.UPDATE_DATABASE,
        OperationStatus.FAILED,
        0.1,
        OperationScope.full(),
        failure=OperationFailure(
            FailureKind.DATABASE_UPDATE,
            "UpdateDBCfg failed before mutation",
            Retryability.SAFE,
            ToolMutationState.NOT_MUTATED,
        ),
    )
    tools = FakeUpdateTools(failed)
    result = await enforce_database_update_policy(
        cast(OneCTools, tools),
        _state(),
        _diff("Constants/Mode.xml"),
        attempt_id="attempt-26",
        operation_id="attempt-26:update-database",
        now=NOW,
    )
    assert result.decision is MutationUpdateDecision.FAILED
    assert tools.update_calls == 1
    attempt = result.state.current_attempt
    assert attempt is not None
    assert attempt.tool_outcomes[-1].status.value == "failed"


@pytest.mark.asyncio
async def test_unknown_update_state_requires_reconciliation() -> None:
    unknown: OperationResult[None] = OperationResult(
        CapabilityName.UPDATE_DATABASE,
        OperationStatus.UNKNOWN,
        0.1,
        OperationScope.full(),
        affected_resources=(CONFIGURATION,),
        failure=OperationFailure(
            FailureKind.UNKNOWN_STATE,
            "UpdateDBCfg timed out after process start",
            Retryability.AFTER_RECONCILIATION,
            ToolMutationState.UNKNOWN,
        ),
    )
    tools = FakeUpdateTools(unknown)
    result = await enforce_database_update_policy(
        cast(OneCTools, tools),
        _state(),
        _diff("InformationRegisters/Prices.xml"),
        attempt_id="attempt-26",
        operation_id="attempt-26:update-database",
        now=NOW,
    )
    assert result.decision is MutationUpdateDecision.UNKNOWN
    assert tools.update_calls == 1
    attempt = result.state.current_attempt
    assert attempt is not None
    assert attempt.tool_outcomes[-1].mutation_state.value == "unknown"


@pytest.mark.asyncio
async def test_malformed_unknown_update_preserves_reconciliation_decision() -> None:
    unknown: OperationResult[None] = OperationResult(
        CapabilityName.UPDATE_DATABASE,
        OperationStatus.UNKNOWN,
        0.1,
        OperationScope.partial((CONFIGURATION,)),
        affected_resources=(CONFIGURATION,),
        failure=OperationFailure(
            FailureKind.UNKNOWN_STATE,
            "UpdateDBCfg timed out after process start",
            Retryability.AFTER_RECONCILIATION,
            ToolMutationState.UNKNOWN,
        ),
    )
    tools = FakeUpdateTools(unknown)
    result = await enforce_database_update_policy(
        cast(OneCTools, tools),
        _state(),
        _diff("InformationRegisters/Prices.xml"),
        attempt_id="attempt-26",
        operation_id="attempt-26:update-database",
        now=NOW,
    )
    assert result.decision is MutationUpdateDecision.UNKNOWN
    assert result.update_called
    assert tools.update_calls == 1
    assert "requires reconciliation" in result.reason
    assert "full configuration scope" in result.reason
