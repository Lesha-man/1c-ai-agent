from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent.change_policy import MutationTarget
from integrations import local_runtime
from integrations.local_runtime_extension_mode import _LocalRecovery
from integrations.scoped_workspace import ScopedRuntimeWorkspace
from tools.onec import DEFAULT_CONTROLS, OperationStatus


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
