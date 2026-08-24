from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from integrations.effective_configuration import (
    ExistingExtensionInput,
    prepare_existing_extension_snapshot,
)
from tests.realistic import runner as realistic_runner
from tests.realistic.runner import (
    _cleanup_aborted_session,
    _cleanup_session_owned,
    _load_discovered_resources,
    _preflight_source,
    _snapshot_workspace,
)
from tools.onec import OperationStatus


class _FakeEnvironment:
    def __init__(self, run_root: Path) -> None:
        self.settings = SimpleNamespace(run_root=run_root)
        self.cleanup_called = False

    def cleanup(self) -> None:
        self.cleanup_called = True


class _FakeWorkspace:
    def __init__(self) -> None:
        self.cleanup_called = False

    def cleanup(self) -> None:
        self.cleanup_called = True


class _FakeSession:
    def __init__(self, run_root: Path, effective_root: Path | None = None) -> None:
        self.environment = _FakeEnvironment(run_root)
        self.workspace = _FakeWorkspace()
        self.paths = SimpleNamespace(effective_extension_source_root=effective_root)
        self.closed = False

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_aborted_realistic_task_closes_provider_and_owned_runtime_state(
    tmp_path: Path,
) -> None:
    run_root = tmp_path / "onec-run"
    run_root.mkdir()
    session = _FakeSession(run_root)
    failure = RuntimeError("boom")

    await _cleanup_aborted_session(cast(Any, session), failure)

    assert session.closed
    assert session.environment.cleanup_called
    assert session.workspace.cleanup_called
    assert not getattr(failure, "__notes__", ())


def _existing_extension(source_root: Path) -> ExistingExtensionInput:
    source_root.mkdir()
    (source_root / "Configuration.xml").write_text("<extension />", encoding="utf-8")
    return ExistingExtensionInput(
        "ExistingExtension",
        source_root,
        "owner-real-effective-v1",
        "prepared-v1",
    )


def test_realistic_cleanup_removes_effective_extension_snapshot(tmp_path: Path) -> None:
    run_root = tmp_path / "onec-run"
    run_root.mkdir()
    effective_root = tmp_path / "effective-snapshot"
    extension = _existing_extension(tmp_path / "extension-source")
    prepare_existing_extension_snapshot((extension,), effective_root)
    session = _FakeSession(run_root, effective_root)

    assert _cleanup_session_owned(cast(Any, session))
    assert session.environment.cleanup_called
    assert session.workspace.cleanup_called
    assert not effective_root.exists()


@pytest.mark.asyncio
async def test_preflight_restores_complete_effective_configuration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = tmp_path / "1cv8"
    executable.write_bytes(b"")
    source_root = tmp_path / "base-source"
    source_root.mkdir()
    extension = _existing_extension(tmp_path / "extension-source")
    output_root = tmp_path / "output"
    output_root.mkdir()
    captured: dict[str, Any] = {}

    class FakeEnvironment:
        def __init__(self, settings: Any) -> None:
            captured["settings"] = settings
            self.settings = settings
            self.infobase_path = settings.run_root / "infobase"

        async def ensure(self, controls: Any) -> bool:
            del controls
            self.settings.run_root.mkdir()
            self.infobase_path.mkdir()
            return True

        def cleanup(self) -> None:
            shutil.rmtree(self.settings.run_root)

    class FakeCli:
        def __init__(self, settings: Any) -> None:
            captured["cli_settings"] = settings

        async def check_configuration(self, controls: Any) -> Any:
            del controls
            return SimpleNamespace(status=OperationStatus.SUCCEEDED)

    monkeypatch.setattr(realistic_runner, "DisposableOneCEnvironment", FakeEnvironment)
    monkeypatch.setattr(realistic_runner, "OneCCliAdapter", FakeCli)
    config = cast(
        Any,
        SimpleNamespace(
            preexisting_extensions=(extension,),
            runtime_controls=SimpleNamespace(operation=object()),
        ),
    )

    await _preflight_source(config, source_root, output_root, executable)

    assert captured["settings"].preexisting_extensions == (extension,)


def test_realistic_cleanup_rejects_a_snapshot_that_survives_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_root = tmp_path / "onec-run"
    run_root.mkdir()
    effective_root = tmp_path / "effective-snapshot"
    effective_root.mkdir()
    session = _FakeSession(run_root, effective_root)
    monkeypatch.setattr(
        realistic_runner,
        "cleanup_existing_extension_snapshot",
        lambda path: None,
    )

    assert not _cleanup_session_owned(cast(Any, session))
    assert effective_root.exists()


def test_missing_workspace_is_a_scored_snapshot_failure(tmp_path: Path) -> None:
    snapshot, reason = _snapshot_workspace(tmp_path / "missing-workspace")

    assert snapshot == {}
    assert reason == "workspace snapshot failed: RealisticTaskPackError"


def test_corrupt_plan_reporting_becomes_a_scored_failure() -> None:
    class BrokenStore:
        def load_plan(self) -> Any:
            raise OSError("corrupt")

    resources, reason = _load_discovered_resources(
        cast(Any, SimpleNamespace(store=BrokenStore()))
    )

    assert resources == ()
    assert reason == "product plan report failed: OSError"


def test_missing_plan_reporting_becomes_a_scored_failure() -> None:
    resources, reason = _load_discovered_resources(
        cast(Any, SimpleNamespace(store=SimpleNamespace(load_plan=lambda: None)))
    )

    assert resources == ()
    assert reason == "product plan report is unavailable"
