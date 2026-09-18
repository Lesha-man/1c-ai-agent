from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from agent.change_policy import ChangeMode, MutationTarget
from integrations.change_mode import (
    ChangeModeError,
    ChangeTargetRecord,
    ChangeTargetStore,
    PolicyAwareInitialAuthor,
    change_target_fingerprint,
)
from integrations.effective_configuration import (
    ExistingExtensionInput,
    ExistingExtensionMutationTarget,
)
from integrations.extension_module_policy import ExtensionModuleBinding, ExtensionModuleClass
from tests.executor_test_support import _state_and_plan
from tests.test_change_mode import _Author, _CheckpointStore, _safe_plan, _workspace
from tests.test_metadata_executor import _state_and_plan as _metadata_state_and_plan
from tools.onec import SourcePath

_SHA_A = "a" * 64
_SHA_B = "b" * 64
_SHA_C = "c" * 64
_SHA_D = "d" * 64
_UUID_A = "11111111-1111-4111-8111-111111111111"
_UUID_B = "22222222-2222-4222-8222-222222222222"
_FORM = SourcePath("Catalogs/GoldenItem/Forms/ItemForm/Ext/Form/Module.bsl")
_OTHER_FORM = SourcePath("Catalogs/Other/Forms/ItemForm/Ext/Form/Module.bsl")
_MANAGER = SourcePath("Catalogs/GoldenItem/Ext/ManagerModule.bsl")


def _binding(
    source: SourcePath = _FORM,
    *,
    extension_sha: str = _SHA_B,
) -> ExtensionModuleBinding:
    return ExtensionModuleBinding(
        source,
        source,
        ExtensionModuleClass.FORM_MODULE,
        _SHA_A,
        extension_sha,
        _SHA_C,
        _SHA_D,
        _UUID_A,
        _UUID_B,
    )


def test_change_target_record_constructor_keeps_legacy_schema_default() -> None:
    record = ChangeTargetRecord(
        "task-legacy",
        ChangeMode.DIRECT,
        MutationTarget.BASE_CONFIGURATION,
        "plan-legacy",
        1,
        "legacy direct target",
    )

    assert record.schema_version == 1
    assert record.extension_bindings == ()


def test_schema_v2_binding_round_trips_and_fingerprints_exact_mapping(tmp_path: Path) -> None:
    _, plan = _state_and_plan()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    selected = store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_FIRST,
        target=MutationTarget.EXTENSION,
        plan=plan,
        reason="typed form binding",
        extension_bindings=(_binding(),),
    )

    loaded = store.load()

    assert loaded == selected
    assert loaded is not None
    assert loaded.schema_version == 2
    assert loaded.extension_bindings[0].logical_source == _FORM
    assert change_target_fingerprint(loaded) == change_target_fingerprint(selected)


def test_replan_preserves_binding_identity_when_only_extension_bsl_bytes_changed(
    tmp_path: Path,
) -> None:
    _, plan = _state_and_plan()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    selected = store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_FIRST,
        target=MutationTarget.EXTENSION,
        plan=plan,
        reason="initial binding",
        extension_bindings=(_binding(),),
    )
    replanned = replace(plan, plan_id="plan-26", revision=2)

    updated = store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_FIRST,
        target=MutationTarget.EXTENSION,
        plan=replanned,
        reason="same mapping after authoring",
        extension_bindings=(_binding(extension_sha="e" * 64),),
    )

    assert updated.extension_bindings == selected.extension_bindings
    assert updated.plan_id == "plan-26"
    assert updated.plan_revision == 2
    assert change_target_fingerprint(updated) == change_target_fingerprint(selected)


def test_replan_cannot_switch_bound_extension_module(tmp_path: Path) -> None:
    _, plan = _state_and_plan()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_FIRST,
        target=MutationTarget.EXTENSION,
        plan=plan,
        reason="initial binding",
        extension_bindings=(_binding(),),
    )
    replanned = replace(plan, plan_id="plan-26", revision=2)

    with pytest.raises(ChangeModeError, match="different durable extension modules"):
        store.record_decision(
            task_id=plan.task_id,
            mode=ChangeMode.EXTENSION_FIRST,
            target=MutationTarget.EXTENSION,
            plan=replanned,
            reason="switch requested",
            extension_bindings=(_binding(_OTHER_FORM),),
        )


def test_schema_v1_selected_extension_cannot_widen_to_new_module_class(tmp_path: Path) -> None:
    _, plan = _state_and_plan()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    legacy = store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_FIRST,
        target=MutationTarget.EXTENSION,
        plan=plan,
        reason="legacy managed application target",
    )
    assert legacy.schema_version == 1
    replanned = replace(plan, plan_id="plan-26", revision=2)

    with pytest.raises(ChangeModeError, match="cannot widen beyond ManagedApplicationModule"):
        store.record_decision(
            task_id=plan.task_id,
            mode=ChangeMode.EXTENSION_FIRST,
            target=MutationTarget.EXTENSION,
            plan=replanned,
            reason="form requested",
            extension_bindings=(_binding(),),
        )


@pytest.mark.asyncio
async def test_existing_extension_conflict_cannot_authorize_direct_fallback(tmp_path: Path) -> None:
    state, plan = _state_and_plan()
    plan = _safe_plan(plan)
    workspace = _workspace(tmp_path / "workspace")
    workspace.create_task_baseline()
    existing_root = tmp_path / "existing"
    existing_root.mkdir()
    conflict = existing_root / "Ext" / "ManagedApplicationModule.bsl"
    conflict.parent.mkdir(parents=True)
    conflict.write_text("// customer override\n", encoding="utf-8")
    existing = ExistingExtensionInput(
        "CustomerPatch",
        existing_root,
        "fixture-existing",
        "rev-1",
    )
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    checkpoints = _CheckpointStore()
    author = PolicyAwareInitialAuthor(
        _Author(),
        workspace,
        ChangeTargetStore(task_dir),
        checkpoints,
        mode=ChangeMode.EXTENSION_FIRST,
        allow_direct_fallback=True,
        preexisting_extensions=(existing,),
    )

    result = await author.author(state, plan)

    assert result.decision.value == "blocked"
    assert "CustomerPatch" in result.reason
    record = ChangeTargetStore(task_dir).load()
    assert record is not None and record.mutation_target is None
    assert checkpoints.snapshots == []


@pytest.mark.asyncio
async def test_recognized_unsupported_module_can_use_explicit_direct_fallback(
    tmp_path: Path,
) -> None:
    state, plan = _state_and_plan()
    plan = replace(
        plan,
        resources=tuple(
            replace(item, reference=_MANAGER.value) if item.mutating else item
            for item in plan.resources
        ),
    )
    workspace = _workspace(tmp_path / "workspace")
    for root in (workspace.root, workspace.extension_root):
        path = root / _MANAGER.value
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("// manager\n", encoding="utf-8")
    workspace.create_task_baseline()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    checkpoints = _CheckpointStore()
    author = PolicyAwareInitialAuthor(
        _Author(),
        workspace,
        ChangeTargetStore(task_dir),
        checkpoints,
        mode=ChangeMode.EXTENSION_FIRST,
        allow_direct_fallback=True,
    )

    result = await author.author(state, plan)

    assert result.decision.value == "succeeded"
    record = ChangeTargetStore(task_dir).load()
    assert record is not None
    assert record.mutation_target is MutationTarget.BASE_CONFIGURATION
    assert record.schema_version == 1
    assert len(checkpoints.snapshots) == 1


def test_selected_existing_extension_identity_is_durable_across_replan(tmp_path: Path) -> None:
    _, plan = _state_and_plan()
    task_dir = tmp_path / "task-existing-target"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    selected_target = ExistingExtensionMutationTarget("CustomerPatch", "e" * 64)
    selected = store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_ONLY,
        target=MutationTarget.EXTENSION,
        plan=plan,
        reason="trusted existing extension",
        extension_bindings=(_binding(),),
        existing_extension_target=selected_target,
    )
    replanned = replace(plan, plan_id="plan-existing-2", revision=2)

    updated = store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_ONLY,
        target=MutationTarget.EXTENSION,
        plan=replanned,
        reason="same trusted existing extension",
        extension_bindings=(_binding(extension_sha="f" * 64),),
        existing_extension_target=selected_target,
    )

    assert selected.schema_version == 4
    assert updated.existing_extension_target == selected_target
    assert updated.extension_bindings == selected.extension_bindings
    assert change_target_fingerprint(updated) == change_target_fingerprint(selected)
    with pytest.raises(ChangeModeError, match="different existing extension target"):
        store.record_decision(
            task_id=plan.task_id,
            mode=ChangeMode.EXTENSION_ONLY,
            target=MutationTarget.EXTENSION,
            plan=replanned,
            reason="attempted target switch",
            extension_bindings=(_binding(),),
            existing_extension_target=ExistingExtensionMutationTarget(
                "OtherPatch",
                "f" * 64,
            ),
        )


def test_resume_rejects_trusted_existing_extension_target_change(tmp_path: Path) -> None:
    state, plan = _state_and_plan()
    workspace = _workspace(tmp_path / "workspace-existing-target")
    workspace.create_task_baseline()
    task_dir = tmp_path / "task-existing-resume"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    selected_target = ExistingExtensionMutationTarget("CustomerPatch", "e" * 64)
    record = store.record_decision(
        task_id=plan.task_id,
        mode=ChangeMode.EXTENSION_ONLY,
        target=MutationTarget.EXTENSION,
        plan=plan,
        reason="trusted existing extension",
        extension_bindings=(_binding(),),
        existing_extension_target=selected_target,
    )
    workspace.bind_policy(change_target_fingerprint(record), MutationTarget.EXTENSION)

    assert (
        store.assert_resume(
            state=state,
            mode=ChangeMode.EXTENSION_ONLY,
            workspace=workspace,
            existing_extension_target=selected_target,
        )
        == record
    )
    with pytest.raises(ChangeModeError, match="trusted existing extension target changed"):
        store.assert_resume(
            state=state,
            mode=ChangeMode.EXTENSION_ONLY,
            workspace=workspace,
            existing_extension_target=ExistingExtensionMutationTarget(
                "OtherPatch",
                "f" * 64,
            ),
        )


@pytest.mark.asyncio
async def test_policy_author_persists_trusted_existing_extension_before_authoring(
    tmp_path: Path,
) -> None:
    state, plan = _state_and_plan()
    plan = _safe_plan(plan)
    workspace = _workspace(tmp_path / "workspace-author-existing")
    workspace.create_task_baseline()
    task_dir = tmp_path / "task-author-existing"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    checkpoints = _CheckpointStore()
    selected_target = ExistingExtensionMutationTarget("CustomerPatch", "e" * 64)
    author = PolicyAwareInitialAuthor(
        _Author(),
        workspace,
        store,
        checkpoints,
        mode=ChangeMode.EXTENSION_ONLY,
        allow_direct_fallback=False,
        existing_extension_target=selected_target,
    )

    result = await author.author(state, plan)
    record = store.load()

    assert result.decision.value == "succeeded"
    assert record is not None
    assert record.existing_extension_target == selected_target
    assert record.schema_version == 4
    assert workspace.policy_fingerprint == change_target_fingerprint(record)
    assert len(checkpoints.snapshots) == 1


@pytest.mark.asyncio
async def test_selected_existing_extension_blocks_structural_metadata_until_explicitly_wired(
    tmp_path: Path,
) -> None:
    state, plan = _metadata_state_and_plan()
    workspace = _workspace(tmp_path / "workspace-existing-metadata")
    workspace.create_task_baseline()
    task_dir = tmp_path / "task-existing-metadata"
    task_dir.mkdir()
    checkpoints = _CheckpointStore()
    selected_target = ExistingExtensionMutationTarget("CustomerPatch", "e" * 64)
    store = ChangeTargetStore(task_dir)
    author = PolicyAwareInitialAuthor(
        _Author(),
        workspace,
        store,
        checkpoints,
        mode=ChangeMode.EXTENSION_ONLY,
        allow_direct_fallback=False,
        existing_extension_target=selected_target,
    )

    result = await author.author(state, plan)
    record = store.load()

    assert result.decision.value == "blocked"
    assert "#94 code-only BSL" in result.reason
    assert record is not None
    assert record.schema_version == 4
    assert record.mutation_target is None
    assert record.existing_extension_target == selected_target
    assert checkpoints.snapshots == []
