from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent.change_policy import ChangeMode, MutationTarget
from agent.report import FinalReport
from integrations import local_runtime_base as base_runtime
from integrations.change_mode import ChangeTargetStore
from integrations.extension_module_policy import ExtensionModuleBinding, ExtensionModuleClass
from integrations.local_runtime_extension_mode import LocalRuntimeSession
from tests.executor_test_support import _state_and_plan
from tools.onec import SourcePath

_CATALOG = SourcePath("Catalogs/GoldenItem/Ext/ObjectModule.bsl")


def _binding() -> ExtensionModuleBinding:
    return ExtensionModuleBinding(
        _CATALOG,
        _CATALOG,
        ExtensionModuleClass.CATALOG_OBJECT,
        "a" * 64,
        "b" * 64,
        "c" * 64,
        "d" * 64,
        "11111111-1111-4111-8111-111111111111",
        "22222222-2222-4222-8222-222222222222",
    )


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
        reason="typed catalog target",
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
    assert bindings[0]["logical_source"] == _CATALOG.value
    assert bindings[0]["physical_source"] == _CATALOG.value
    assert attempts[0]["mutation_target"] == MutationTarget.EXTENSION.value
    assert finalized.path == task_dir / "final-report.json"
