from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent.change_policy import ChangeMode, MutationTarget
from agent.report import FinalReport
from integrations import local_runtime_base as base_runtime
from integrations import local_runtime_extension_mode as extension_runtime
from integrations.change_mode import ChangeTargetStore
from integrations.effective_configuration import (
    EffectiveConfigurationManifest,
    ExistingExtensionInput,
    source_tree_fingerprint,
)
from integrations.extension_module_policy import ExtensionModuleBinding, ExtensionModuleClass
from integrations.local_runtime_extension_mode import LocalRuntimeSession
from tests.executor_test_support import _state_and_plan
from tools.onec import SourcePath

_FORM = SourcePath("Catalogs/GoldenItem/Forms/ItemForm/Ext/Form/Module.bsl")


def _binding() -> ExtensionModuleBinding:
    return ExtensionModuleBinding(
        _FORM,
        _FORM,
        ExtensionModuleClass.FORM_MODULE,
        "a" * 64,
        "b" * 64,
        "c" * 64,
        "d" * 64,
        "11111111-1111-4111-8111-111111111111",
        "22222222-2222-4222-8222-222222222222",
    )


def test_upgrade_session_uses_immutable_preexisting_extension_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_root = tmp_path / "configured-extension"
    snapshot_root = tmp_path / "effective-extension-snapshot"
    for root in (original_root, snapshot_root):
        conflict = root / "Ext" / "ManagedApplicationModule.bsl"
        conflict.parent.mkdir(parents=True)
        conflict.write_text("// customer override\n", encoding="utf-8")

    configured = ExistingExtensionInput(
        "CustomerPatch",
        original_root,
        "fixture-configured",
        "rev-1",
    )
    snapshot = ExistingExtensionInput(
        "CustomerPatch",
        snapshot_root,
        "fixture-snapshot",
        "rev-1",
    )
    (original_root / "Ext" / "ManagedApplicationModule.bsl").unlink()

    task_dir = tmp_path / "task"
    task_dir.mkdir()
    recovery = SimpleNamespace(invalidate_source_search=lambda: None)
    monkeypatch.setattr(extension_runtime, "_extension_adapter", lambda *_args: object())
    monkeypatch.setattr(extension_runtime, "ChangeModeOneCTools", lambda *_args: object())
    monkeypatch.setattr(extension_runtime, "_LocalRecovery", lambda *_args: recovery)
    monkeypatch.setattr(
        extension_runtime,
        "RepairOrchestrator",
        lambda *_args, **_kwargs: object(),
    )

    runner = SimpleNamespace(
        _authoring=object(),
        _orchestrator=SimpleNamespace(_retry=object()),
    )
    session = SimpleNamespace(
        config=SimpleNamespace(
            change_mode=ChangeMode.EXTENSION_FIRST,
            allow_direct_fallback=True,
            preexisting_extensions=(configured,),
        ),
        paths=SimpleNamespace(task_dir=task_dir),
        task_id="task-snapshot-policy",
        goal="change module safely",
        store=object(),
        runner=runner,
        request=object(),
        environment=SimpleNamespace(
            settings=SimpleNamespace(preexisting_extensions=(snapshot,)),
        ),
        model=object(),
        recovery=SimpleNamespace(_tools=object(), _bindings=object()),
        initialized=True,
        enterprise=None,
    )

    upgraded = extension_runtime._upgrade_session(
        cast(Any, session),
        cast(Any, object()),
    )
    authoring = cast(Any, upgraded.runner._authoring)

    assert authoring._preexisting_extensions == (snapshot,)
    assert authoring._preexisting_extensions != (configured,)
    assert (snapshot_root / "Ext" / "ManagedApplicationModule.bsl").is_file()
    assert not (original_root / "Ext" / "ManagedApplicationModule.bsl").exists()


def test_extension_final_report_exposes_durable_logical_and_physical_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, plan = _state_and_plan()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    binding = _binding()
    ChangeTargetStore(task_dir).record_decision(
        task_id=state.task_id,
        mode=ChangeMode.EXTENSION_FIRST,
        target=MutationTarget.EXTENSION,
        plan=plan,
        reason="typed form target",
        extension_bindings=(binding,),
    )
    base_report = FinalReport({"attempts": [{}]})
    monkeypatch.setattr(
        base_runtime.LocalRuntimeSession,
        "finalize",
        lambda *_args: base_runtime.LocalSessionFinalization(
            base_report,
            task_dir / "base-final-report.json",
        ),
    )
    session = LocalRuntimeSession(
        config=cast(Any, SimpleNamespace(change_mode=ChangeMode.EXTENSION_FIRST)),
        paths=cast(Any, SimpleNamespace(task_dir=task_dir)),
        task_id=state.task_id,
        goal=state.goal,
        store=cast(Any, object()),
        runner=cast(Any, object()),
        request=cast(Any, object()),
        workspace=cast(Any, object()),
        environment=cast(Any, object()),
        model=cast(Any, object()),
        recovery=cast(Any, object()),
        initialized=True,
        enterprise=None,
    )

    finalized = session.finalize(cast(Any, object()))
    payload = finalized.report.to_dict()
    bindings = cast(list[dict[str, object]], payload["extension_bindings"])
    attempts = cast(list[dict[str, object]], payload["attempts"])

    assert payload["change_mode"] == ChangeMode.EXTENSION_FIRST.value
    assert payload["mutation_target"] == MutationTarget.EXTENSION.value
    assert payload["change_policy_provenance"] == {
        "schema_version": 2,
        "plan_id": plan.plan_id,
        "plan_revision": plan.revision,
    }
    assert bindings == [binding.to_dict()]
    assert bindings[0]["logical_source"] == _FORM.value
    assert bindings[0]["physical_source"] == _FORM.value
    assert attempts[0]["mutation_target"] == MutationTarget.EXTENSION.value
    assert finalized.path == task_dir / "final-report.json"


def test_selected_existing_extension_policy_filters_only_its_immutable_original(
    tmp_path: Path,
) -> None:
    selected_root = tmp_path / "selected"
    other_root = tmp_path / "other"
    for root, value in ((selected_root, "selected"), (other_root, "other")):
        root.mkdir()
        (root / "Configuration.xml").write_text(value, encoding="utf-8")
    selected = ExistingExtensionInput("Selected", selected_root, "fixture:selected", "rev:selected")
    other = ExistingExtensionInput("Other", other_root, "fixture:other", "rev:other")
    config = cast(Any, SimpleNamespace(selected_existing_extension=selected))

    filtered = extension_runtime._policy_preexisting_extensions(
        config,
        (other, selected),
    )

    assert filtered == (other,)


def test_selected_existing_extension_source_drift_fails_closed(tmp_path: Path) -> None:
    source = tmp_path / "selected-drift"
    source.mkdir()
    config_file = source / "Configuration.xml"
    config_file.write_text("baseline", encoding="utf-8")
    selected = ExistingExtensionInput(
        "Selected",
        source,
        "fixture:selected",
        "rev:selected",
    )
    config = cast(Any, SimpleNamespace(selected_existing_extension=selected))
    config_file.write_text("changed externally", encoding="utf-8")

    with pytest.raises(
        base_runtime.LocalRuntimeError, match="changed after trusted target selection"
    ):
        extension_runtime._assert_selected_existing_source(config)


def test_selected_existing_extension_report_separates_original_clone_and_candidate(
    tmp_path: Path,
) -> None:
    original = tmp_path / "selected-original"
    clone = tmp_path / "selected-clone"
    other_root = tmp_path / "other-extension"
    original.mkdir()
    clone.mkdir()
    other_root.mkdir()
    (original / "Configuration.xml").write_text("selected", encoding="utf-8")
    (clone / "Configuration.xml").write_text("selected changed", encoding="utf-8")
    (other_root / "Configuration.xml").write_text("other", encoding="utf-8")
    selected = ExistingExtensionInput(
        "Selected",
        original,
        "fixture:selected",
        "rev:selected",
    )
    other = ExistingExtensionInput("Other", other_root, "fixture:other", "rev:other")
    manifest = EffectiveConfigurationManifest("fixture:base", "rev:base", (selected, other))
    config = cast(
        Any,
        SimpleNamespace(
            selected_existing_extension=selected,
            effective_configuration_manifest=manifest,
        ),
    )
    workspace = cast(Any, SimpleNamespace(extension_root=clone))

    payload = extension_runtime._selected_existing_extension_report(config, workspace)

    assert payload is not None
    assert payload["extension_name"] == "Selected"
    assert payload["source_fingerprint"] == selected.source_fingerprint
    assert payload["clone_baseline_fingerprint"] == selected.source_fingerprint
    assert payload["candidate_fingerprint"] == source_tree_fingerprint(clone)
    assert payload["candidate_fingerprint"] != payload["source_fingerprint"]
    assert payload["effective_manifest_fingerprint"] == manifest.fingerprint
    assert payload["effective_configuration"] == manifest.to_dict()
    serialized = str(payload["effective_configuration"])
    assert str(original) not in serialized
    assert str(other_root) not in serialized
    assert source_tree_fingerprint(original) == selected.source_fingerprint


def test_selected_existing_extension_policy_rejects_snapshot_identity_drift(
    tmp_path: Path,
) -> None:
    selected_root = tmp_path / "selected-original-policy"
    stale_snapshot_root = tmp_path / "selected-stale-snapshot"
    for root, value in ((selected_root, "selected-v1"), (stale_snapshot_root, "selected-v0")):
        root.mkdir()
        (root / "Configuration.xml").write_text(value, encoding="utf-8")
    selected = ExistingExtensionInput(
        "Selected",
        selected_root,
        "fixture:selected",
        "rev:selected",
    )
    stale = ExistingExtensionInput(
        "Selected",
        stale_snapshot_root,
        "fixture:selected",
        "rev:selected",
    )
    config = cast(Any, SimpleNamespace(selected_existing_extension=selected))

    with pytest.raises(base_runtime.LocalRuntimeError, match="identity disagrees"):
        extension_runtime._policy_preexisting_extensions(config, (stale,))
