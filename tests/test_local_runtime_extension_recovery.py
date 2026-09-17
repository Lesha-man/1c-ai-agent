from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent.change_policy import MutationTarget
from agent.retry import has_unresolved_unknown_mutation
from agent.state import TaskStatus
from integrations import local_runtime
from integrations.local_runtime_extension_mode import _LocalRecovery
from integrations.scoped_workspace import ScopedRuntimeWorkspace
from tests.test_local_runtime_recovery import RECOVERED, _config, _unknown_state
from tools.onec import DEFAULT_CONTROLS, OperationStatus
from tools.workspace import WorkspacePath


@pytest.mark.asyncio
async def test_extension_recovery_restores_effective_extension_after_fresh_test(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = tmp_path / "base"
    extension_root = tmp_path / "extension"
    base.mkdir()
    extension_root.mkdir()
    workspace = ScopedRuntimeWorkspace(
        base,
        extension_root,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )
    workspace.bind_target(MutationTarget.EXTENSION)
    events: list[str] = []

    class Mcp:
        async def close(self) -> None:
            events.append("close")

    class Environment:
        async def recreate(self, controls: Any) -> None:
            assert controls is DEFAULT_CONTROLS
            events.append("recreate")

    class Tools:
        def replace_test_environment(self, *, mcp: Any, cli: Any) -> None:
            events.append("replace")

    class Extension:
        async def reload_source(self, controls: Any) -> Any:
            events.append("reload")
            return SimpleNamespace(status=OperationStatus.SUCCEEDED)

        async def check_configuration(self, controls: Any) -> Any:
            events.append("check")
            return SimpleNamespace(status=OperationStatus.SUCCEEDED)

        async def update_database(self, controls: Any) -> Any:
            events.append("update")
            return SimpleNamespace(status=OperationStatus.SUCCEEDED)

    old_bindings = SimpleNamespace(mcp=Mcp(), cli=object())
    new_bindings = SimpleNamespace(mcp=object(), cli=object())

    def build_bindings(*args: Any, **kwargs: Any) -> Any:
        events.append("build")
        return new_bindings

    monkeypatch.setattr(local_runtime, "_build_onec_bindings", build_bindings)
    recovery = cast(Any, _LocalRecovery.__new__(_LocalRecovery))
    recovery._bindings = old_bindings
    recovery._environment = Environment()
    recovery._config = object()
    recovery._paths = object()
    recovery._workspace = workspace
    recovery._tools = Tools()
    recovery._extension = Extension()

    await recovery._recreate_test_environment(DEFAULT_CONTROLS)

    assert events == ["close", "recreate", "build", "replace", "reload", "check", "update"]


@pytest.mark.asyncio
async def test_unknown_extension_mutation_reconciles_only_after_full_effective_rebuild(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = tmp_path / "base"
    extension_root = tmp_path / "extension"
    base.mkdir()
    extension_root.mkdir()
    target = WorkspacePath("Catalogs/Products.xml")
    target_path = extension_root.joinpath(*target.parts)
    target_path.parent.mkdir(parents=True)
    target_path.write_bytes(b"extension-baseline")
    workspace = ScopedRuntimeWorkspace(
        base,
        extension_root,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )
    workspace.create_task_baseline()
    workspace.bind_target(MutationTarget.EXTENSION)
    workspace.write_bytes(target, b"ambiguous-structural-mutation")
    state, plan = _unknown_state(TaskStatus.BLOCKED)
    events: list[str] = []

    class Mcp:
        async def close(self) -> None:
            events.append("close")

    class Environment:
        async def recreate(self, controls: Any) -> None:
            events.append("recreate")

    class Tools:
        def replace_test_environment(self, *, mcp: Any, cli: Any) -> None:
            events.append("replace")

    class Extension:
        async def reload_source(self, controls: Any) -> Any:
            events.append("reload")
            assert workspace.read_bytes(target) == b"extension-baseline"
            return SimpleNamespace(status=OperationStatus.SUCCEEDED)

        async def check_configuration(self, controls: Any) -> Any:
            events.append("check")
            return SimpleNamespace(status=OperationStatus.SUCCEEDED)

        async def update_database(self, controls: Any) -> Any:
            events.append("update")
            return SimpleNamespace(status=OperationStatus.SUCCEEDED)

    old_bindings = SimpleNamespace(mcp=Mcp(), cli=object())
    new_bindings = SimpleNamespace(mcp=object(), cli=object())

    def build_bindings(*args: Any, **kwargs: Any) -> Any:
        events.append("build")
        return new_bindings

    monkeypatch.setattr(local_runtime, "_build_onec_bindings", build_bindings)
    recovery = cast(Any, _LocalRecovery.__new__(_LocalRecovery))
    recovery._bindings = old_bindings
    recovery._environment = Environment()
    recovery._config = _config(tmp_path)
    recovery._paths = object()
    recovery._workspace = workspace
    recovery._tools = Tools()
    recovery._extension = Extension()

    reconciled = await recovery.reconcile(state, plan, now=RECOVERED)

    assert workspace.read_bytes(target) == b"extension-baseline"
    assert events == ["close", "recreate", "build", "replace", "reload", "check", "update"]
    assert reconciled.status is TaskStatus.PLANNING
    assert reconciled.blocker is None
    assert not has_unresolved_unknown_mutation(reconciled)
    assert len(reconciled.mutation_resolutions) == 1
    assert reconciled.mutation_resolutions[0].evidence_ids
