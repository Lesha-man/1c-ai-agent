from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from agent.change_policy import ChangeMode
from integrations import local_runtime


def test_direct_create_uses_legacy_runtime_without_extension_materialization(monkeypatch) -> None:
    config = SimpleNamespace(change_mode=ChangeMode.DIRECT)
    sentinel = object()
    called: list[str] = []

    def base_create(config_arg, *, task_id: str, goal: str, now: str):
        assert config_arg is config
        assert (task_id, goal, now) == ("task-12345678", "goal", "now")
        called.append("base")
        return sentinel

    def extension_create(*args, **kwargs):
        raise AssertionError("direct mode must not materialize an extension scope")

    monkeypatch.setattr(local_runtime._base, "create_new_local_session", base_create)
    monkeypatch.setattr(local_runtime._extension, "create_new_local_session", extension_create)

    result = local_runtime.create_new_local_session(
        config,  # type: ignore[arg-type]
        task_id="task-12345678",
        goal="goal",
        now="now",
    )

    assert result is sentinel
    assert called == ["base"]


def test_direct_resume_dispatches_legacy_workspace_identity(monkeypatch, tmp_path: Path) -> None:
    config = SimpleNamespace(change_mode=ChangeMode.DIRECT)
    task_dir = tmp_path / "task"
    sentinel = object()

    def base_resume(config_arg, supplied: Path):
        assert config_arg is config
        assert supplied == task_dir
        return sentinel

    def extension_resume(*args, **kwargs):
        raise AssertionError("legacy direct resume must not parse a scoped workspace id")

    monkeypatch.setattr(local_runtime._base, "resume_local_session", base_resume)
    monkeypatch.setattr(local_runtime._extension, "resume_local_session", extension_resume)

    result = local_runtime.resume_local_session(config, task_dir)  # type: ignore[arg-type]

    assert result is sentinel
