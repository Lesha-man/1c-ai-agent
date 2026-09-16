from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from agent.authoring import InitialAuthoringDecision, InitialAuthoringResult
from agent.change_policy import ChangeMode, MutationTarget
from agent.planner import Plan
from agent.state import TaskState
from integrations.change_mode import (
    ChangeModeError,
    ChangeTargetStore,
    PolicyAwareInitialAuthor,
    change_target_fingerprint,
    extension_eligibility,
)
from integrations.scoped_workspace import ScopedRuntimeWorkspace
from tests.test_metadata_executor import _state_and_plan
from tools.metadata import (
    AddTabularSectionAttributeRequest,
    MetadataAttributeDefinition,
    MetadataAttributeType,
    MetadataOperationName,
)
from tools.model import DEFAULT_MODEL_CONTROLS, ModelControls
from tools.workspace import WorkspaceSnapshot

_BASE_UUID = "11111111-1111-1111-1111-111111111111"


class _Author:
    async def author(
        self,
        state: TaskState,
        plan: Plan,
        *,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> InitialAuthoringResult:
        del state, plan, controls
        return InitialAuthoringResult(InitialAuthoringDecision.SUCCEEDED, (), "delegated")


class _CheckpointStore:
    def __init__(self) -> None:
        self.snapshots: list[WorkspaceSnapshot] = []

    def save_checkpoint(
        self,
        state: TaskState,
        checkpoint: WorkspaceSnapshot,
        *,
        updated_at: str,
    ) -> object:
        assert updated_at == state.updated_at
        self.snapshots.append(checkpoint)
        return object()


def _workspace(tmp_path: Path) -> ScopedRuntimeWorkspace:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    target = base / "Catalogs" / "GoldenItem.xml"
    target.parent.mkdir(parents=True)
    target.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses">
  <Catalog uuid="{_BASE_UUID}">
    <Properties><Name>GoldenItem</Name></Properties>
    <ChildObjects />
  </Catalog>
</MetaDataObject>
""",
        encoding="utf-8",
    )
    extension.mkdir()
    return ScopedRuntimeWorkspace(
        base,
        extension,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )


def test_metadata_plan_is_repository_certified_for_extension_before_adoption(
    tmp_path: Path,
) -> None:
    _, plan = _state_and_plan()
    workspace = _workspace(tmp_path)

    eligibility = extension_eligibility(plan, workspace)

    assert eligibility.supported
    assert "adopted representation will be materialized" in eligibility.reason


@pytest.mark.asyncio
async def test_policy_persists_metadata_binding_before_any_extension_mutation(
    tmp_path: Path,
) -> None:
    state, plan = _state_and_plan()
    workspace = _workspace(tmp_path)
    workspace.create_task_baseline()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    checkpoints = _CheckpointStore()
    author = PolicyAwareInitialAuthor(
        _Author(),
        workspace,
        store,
        checkpoints,
        mode=ChangeMode.EXTENSION_ONLY,
        allow_direct_fallback=False,
    )

    result = await author.author(state, plan)

    assert result.decision is InitialAuthoringDecision.SUCCEEDED
    record = store.load()
    assert record is not None
    assert record.schema_version == 3
    assert record.mutation_target is MutationTarget.EXTENSION
    assert record.extension_bindings == ()
    assert len(record.extension_metadata_bindings) == 1
    binding = record.extension_metadata_bindings[0]
    assert binding.operation is MetadataOperationName.ADD_ATTRIBUTE
    assert binding.target.reference == "Catalog.GoldenItem"
    assert workspace.policy_fingerprint == change_target_fingerprint(record)
    assert len(checkpoints.snapshots) == 1
    assert (
        store.assert_resume(
            state=state,
            mode=ChangeMode.EXTENSION_ONLY,
            workspace=workspace,
        )
        == record
    )


def test_replan_cannot_change_bound_metadata_operation(tmp_path: Path) -> None:
    _, plan = _state_and_plan()
    workspace = _workspace(tmp_path)
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    first_eligibility, _, first_metadata, _ = __import__(
        "integrations.change_mode", fromlist=["_extension_assessment"]
    )._extension_assessment(plan, workspace, (), skip=False)
    assert first_eligibility.supported
    selected = store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_ONLY,
        target=MutationTarget.EXTENSION,
        plan=plan,
        reason="safe metadata",
        extension_metadata_bindings=first_metadata,
    )
    request = AddTabularSectionAttributeRequest(
        plan.metadata_requests[0].request.target,
        "Lines",
        MetadataAttributeDefinition("Extra", MetadataAttributeType.string(20)),
    )
    changed = replace(
        plan,
        plan_id="plan-metadata-30",
        revision=2,
        metadata_requests=(
            replace(
                plan.metadata_requests[0],
                operation=MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE,
                request=request,
            ),
        ),
    )
    _, _, changed_metadata, _ = __import__(
        "integrations.change_mode", fromlist=["_extension_assessment"]
    )._extension_assessment(changed, workspace, (), skip=False)

    with pytest.raises(ChangeModeError, match="different durable extension metadata"):
        store.record_decision(
            task_id=plan.task_id,
            mode=ChangeMode.EXTENSION_ONLY,
            target=MutationTarget.EXTENSION,
            plan=changed,
            reason="changed operation",
            extension_metadata_bindings=changed_metadata,
        )
    assert store.load() == selected
