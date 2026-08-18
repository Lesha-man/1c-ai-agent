from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from pytest import MonkeyPatch

from agent.change_policy import ChangeMode, MutationTarget
from integrations import local_runtime, local_runtime_base, local_runtime_extension_mode


def test_direct_create_uses_legacy_runtime_without_extension_materialization(
    monkeypatch: MonkeyPatch,
) -> None:
    config = SimpleNamespace(change_mode=ChangeMode.DIRECT)
    sentinel = object()
    called: list[str] = []

    def base_create(config_arg: Any, *, task_id: str, goal: str, now: str) -> Any:
        assert config_arg is config
        assert (task_id, goal, now) == ("task-12345678", "goal", "now")
        called.append("base")
        return sentinel

    def extension_create(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("direct mode must not materialize an extension scope")

    monkeypatch.setattr(local_runtime_base, "create_new_local_session", base_create)
    monkeypatch.setattr(local_runtime_extension_mode, "create_new_local_session", extension_create)
    monkeypatch.setattr(local_runtime, "_as_direct_session", lambda session: session)

    result = local_runtime.create_new_local_session(
        config,  # type: ignore[arg-type]
        task_id="task-12345678",
        goal="goal",
        now="now",
    )

    assert result is sentinel
    assert called == ["base"]


def test_direct_resume_dispatches_legacy_workspace_identity(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = SimpleNamespace(change_mode=ChangeMode.DIRECT)
    task_dir = tmp_path / "task"
    sentinel = object()

    def base_resume(config_arg: Any, supplied: Path) -> Any:
        assert config_arg is config
        assert supplied == task_dir
        return sentinel

    def extension_resume(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("legacy direct resume must not parse a scoped workspace id")

    monkeypatch.setattr(local_runtime_base, "resume_local_session", base_resume)
    monkeypatch.setattr(local_runtime_extension_mode, "resume_local_session", extension_resume)
    monkeypatch.setattr(local_runtime, "_as_direct_session", lambda session: session)

    result = local_runtime.resume_local_session(config, task_dir)  # type: ignore[arg-type]

    assert result is sentinel


def test_direct_report_provenance_identifies_base_target_without_extension_scope() -> None:
    payload: dict[str, object] = {
        "attempts": [
            {"attempt_id": "attempt-1"},
            {"attempt_id": "attempt-2", "mutation_target": "stale"},
        ]
    }

    result = local_runtime._direct_report_payload(
        payload,
        ["CommonModules/М/Ext/Module.bsl", "extension/base-owned.bsl"],
    )

    base_target = MutationTarget.BASE_CONFIGURATION.value
    assert result["change_mode"] == ChangeMode.DIRECT.value
    assert result["mutation_target"] == base_target
    assert result["change_policy_provenance"] is None
    assert result["diff_scopes"] == {
        base_target: {
            "changed_files": 2,
            "paths": ["CommonModules/М/Ext/Module.bsl", "extension/base-owned.bsl"],
        },
        MutationTarget.EXTENSION.value: {"changed_files": 0, "paths": []},
    }
    attempts = result["attempts"]
    assert isinstance(attempts, list)
    assert [attempt["mutation_target"] for attempt in attempts] == [base_target, base_target]
