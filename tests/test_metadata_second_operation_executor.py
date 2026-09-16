from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import cast

import pytest

from agent._planner_state import apply_plan
from agent.executor import ExecutionDecision
from agent.metadata_executor import MetadataExecutor
from agent.planner import MetadataPlanRequest, Plan
from agent.state import TaskState, TaskStatus
from tests.executor_test_support import NOW
from tests.test_metadata_executor import (
    FakePlatformTools,
    MetadataWorkspace,
    PROVENANCE,
    SOURCE_WS,
    TARGET,
    _state_and_plan,
)
from tools.metadata import (
    AddTabularSectionAttributeRequest,
    MetadataAttestationResult,
    MetadataAttributeAttestation,
    MetadataAttributeDefinition,
    MetadataAttributeType,
    MetadataCapability,
    MetadataCapabilityManifest,
    MetadataEditReceipt,
    MetadataEditResult,
    MetadataOperationName,
    MetadataScalarKind,
    MetadataTools,
)
from tools.onec import OneCTools, OperationControls, OperationStatus
from tools.workspace import Workspace

_NESTED_BASE = b"""<Catalog><Properties><Name>GoldenItem</Name></Properties><ChildObjects><TabularSection><Properties><Name>Lines</Name></Properties><ChildObjects /></TabularSection></ChildObjects></Catalog>\n"""
_NESTED_EDITED = b"""<Catalog><Properties><Name>GoldenItem</Name></Properties><ChildObjects><TabularSection><Properties><Name>Lines</Name></Properties><ChildObjects><Attribute><Properties><Name>Discount</Name></Properties></Attribute></ChildObjects></TabularSection></ChildObjects></Catalog>\n"""


def _request() -> AddTabularSectionAttributeRequest:
    return AddTabularSectionAttributeRequest(
        TARGET,
        "Lines",
        MetadataAttributeDefinition("Discount", MetadataAttributeType.number(15, 2)),
    )


def _bound_state_and_plan() -> tuple[TaskState, Plan]:
    _, original = _state_and_plan()
    request = _request()
    plan = replace(
        original,
        task_goal="Add a typed Discount requisite to GoldenItem.Lines.",
        metadata_requests=(
            MetadataPlanRequest(
                MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE,
                request,
            ),
        ),
    )
    state = TaskState.create(
        task_id=plan.task_id,
        goal=plan.task_goal,
        created_at=NOW,
    ).transition(TaskStatus.PLANNING, updated_at=NOW)
    return apply_plan(state, plan, now=NOW), plan


class _TabularMetadataTools:
    def __init__(self, workspace: MetadataWorkspace, *, wrong_receipt: bool = False) -> None:
        self.workspace = workspace
        self.wrong_receipt = wrong_receipt
        self.calls = 0
        self.attest_calls = 0

    def capabilities(self) -> MetadataCapabilityManifest:
        return MetadataCapabilityManifest(
            (
                MetadataCapability(
                    MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE,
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

    async def add_tabular_section_attribute(
        self,
        request: AddTabularSectionAttributeRequest,
        controls: OperationControls,
    ) -> MetadataEditResult:
        del controls
        self.calls += 1
        before = self.workspace.read_bytes(SOURCE_WS)
        self.workspace.write_bytes(SOURCE_WS, _NESTED_EDITED)
        return MetadataEditResult(
            MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE,
            OperationStatus.SUCCEEDED,
            0.01,
            request,
            receipt=MetadataEditReceipt(
                request.target,
                request.attribute,
                SOURCE_WS,
                hashlib.sha256(before).hexdigest(),
                hashlib.sha256(_NESTED_EDITED).hexdigest(),
                PROVENANCE,
                tabular_section="Other" if self.wrong_receipt else request.tabular_section,
            ),
        )

    async def attest_tabular_section_attribute(
        self,
        request: AddTabularSectionAttributeRequest,
        controls: OperationControls,
    ) -> MetadataAttestationResult:
        del controls
        self.attest_calls += 1
        current = self.workspace.read_bytes(SOURCE_WS)
        return MetadataAttestationResult(
            MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE,
            OperationStatus.SUCCEEDED,
            0.01,
            request,
            attestation=MetadataAttributeAttestation(
                request.target,
                request.attribute,
                SOURCE_WS,
                hashlib.sha256(current).hexdigest(),
                PROVENANCE.attestation_id,
                tabular_section=request.tabular_section,
            ),
        )

    async def add_attribute(self, *args: object, **kwargs: object) -> MetadataEditResult:
        del args, kwargs
        raise AssertionError("second operation must not dispatch to add_attribute")

    async def attest_attribute(self, *args: object, **kwargs: object) -> MetadataAttestationResult:
        del args, kwargs
        raise AssertionError("second operation must not dispatch to attest_attribute")


@pytest.mark.asyncio
async def test_second_typed_metadata_operation_runs_full_direct_pipeline() -> None:
    workspace = MetadataWorkspace()
    metadata = _TabularMetadataTools(workspace)
    platform = FakePlatformTools(workspace)
    platform.database_source = _NESTED_BASE
    state, plan = _bound_state_and_plan()

    result = await MetadataExecutor(
        cast(MetadataTools, metadata),
        cast(OneCTools, platform),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        _request(),
        attempt_id="metadata-tabular-attempt-1",
        now=NOW,
    )

    assert result.decision is ExecutionDecision.SUCCEEDED
    assert result.state.status is TaskStatus.VERIFYING
    assert metadata.calls == 1
    assert metadata.attest_calls == 1
    assert platform.calls == [
        "dump_objects",
        "load_changes",
        "check_configuration",
        "update_database",
        "dump_objects",
    ]
    assert workspace.read_bytes(SOURCE_WS) == _NESTED_EDITED
    assert any(
        item.source == "MetadataTools.add_tabular_section_attribute"
        and "tabular_section=Lines" in item.summary
        for item in result.state.evidence
    )
    assert any(
        item.source == "MetadataTools.attest_tabular_section_attribute"
        for item in result.state.evidence
    )


@pytest.mark.asyncio
async def test_second_operation_rejects_receipt_for_different_tabular_section() -> None:
    workspace = MetadataWorkspace()
    metadata = _TabularMetadataTools(workspace, wrong_receipt=True)
    platform = FakePlatformTools(workspace)
    platform.database_source = _NESTED_BASE
    state, plan = _bound_state_and_plan()

    result = await MetadataExecutor(
        cast(MetadataTools, metadata),
        cast(OneCTools, platform),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        _request(),
        attempt_id="metadata-tabular-attempt-mismatch",
        now=NOW,
    )

    assert result.decision is ExecutionDecision.BLOCKED
    assert "exact requested target/source" in result.reason
    assert platform.calls == ["dump_objects"]
    assert result.rolled_back
