from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from integrations.effective_configuration import (
    ExistingExtensionInput,
    prepare_existing_extension_snapshot,
)
from integrations.onec_cli import ConfigurationCheckProfile
from integrations.onec_cli.check_profile import (
    bind_configuration_check_profile_to_source_origin,
)
from tests.realistic import runner as realistic_runner
from tests.realistic.private_tasks import RealisticTaskPackError
from tests.realistic.runner import (
    _cleanup_aborted_session,
    _cleanup_session_owned,
    _load_discovered_resources,
    _prepare_task_environment,
    _require_baseline_infobase,
    _require_bound_source_check_profile,
    _snapshot_workspace,
    _target_root_source_path,
)
from tools.onec import OperationScope, OperationStatus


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


def test_realistic_source_identity_requires_bound_server_profile() -> None:
    source_hash = "a" * 64
    bound_origin = bind_configuration_check_profile_to_source_origin(
        "private-profile:owner-real-cf",
        ConfigurationCheckProfile.SERVER,
    )
    valid = cast(
        Any,
        SimpleNamespace(
            source_origin=bound_origin,
            source_revision=source_hash,
            configuration_check_profile=ConfigurationCheckProfile.SERVER,
        ),
    )

    _require_bound_source_check_profile(
        valid,
        source_profile="owner-real-cf",
        source_cf_sha256=source_hash,
    )

    for invalid in (
        SimpleNamespace(
            source_origin="private-profile:owner-real-cf",
            source_revision=source_hash,
            configuration_check_profile=ConfigurationCheckProfile.SERVER,
        ),
        SimpleNamespace(
            source_origin=bound_origin,
            source_revision="b" * 64,
            configuration_check_profile=ConfigurationCheckProfile.SERVER,
        ),
        SimpleNamespace(
            source_origin=bound_origin,
            source_revision=source_hash,
            configuration_check_profile=ConfigurationCheckProfile.STRICT,
        ),
    ):
        with pytest.raises(RealisticTaskPackError, match="baseline check profile"):
            _require_bound_source_check_profile(
                cast(Any, invalid),
                source_profile="owner-real-cf",
                source_cf_sha256=source_hash,
            )


def test_realistic_requires_materialized_trusted_baseline(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    (baseline / "1Cv8.1CD").write_bytes(b"baseline")

    assert _require_baseline_infobase(baseline) == baseline.resolve()

    (baseline / "1Cv8.1CD").unlink()
    with pytest.raises(RealisticTaskPackError, match="missing 1Cv8.1CD"):
        _require_baseline_infobase(baseline)


@pytest.mark.parametrize(
    ("target_path", "root_path"),
    (
        (
            "AccountingRegisters/Хозрасчетный/Ext/RecordSetModule.bsl",
            "AccountingRegisters/Хозрасчетный.xml",
        ),
        ("Catalogs/Items.xml", "Catalogs/Items.xml"),
    ),
)
def test_realistic_seed_parent_path_uses_validated_source_layout(
    target_path: str,
    root_path: str,
) -> None:
    assert _target_root_source_path(target_path).value == root_path


@pytest.mark.asyncio
async def test_task_provisioning_clones_baseline_and_seeds_before_scored_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    (baseline / "1Cv8.1CD").write_bytes(b"baseline")
    infobase = tmp_path / "task" / "infobase"
    infobase.parent.mkdir()

    class Environment:
        settings = SimpleNamespace(onec_executable=tmp_path / "1cv8")
        infobase_path = infobase

        async def clone_from_baseline(self, source: Path, controls: Any) -> bool:
            del controls
            assert source == baseline.resolve()
            infobase.mkdir()
            (infobase / "1Cv8.1CD").write_bytes(b"clone")
            calls.append("clone")
            return True

    class Mcp:
        async def load_changes(self, paths: Any, scope: OperationScope, controls: Any) -> Any:
            del scope, controls
            assert tuple(path.value for path in paths) == (
                "AccountingRegisters/Хозрасчетный.xml",
                "AccountingRegisters/Хозрасчетный/Ext/RecordSetModule.bsl",
            )
            calls.append("targeted-load")
            return SimpleNamespace(status=OperationStatus.SUCCEEDED)

    class Cli:
        def __init__(self, settings: Any) -> None:
            del settings

        async def update_database(self, controls: Any) -> Any:
            del controls
            calls.append("update")
            return SimpleNamespace(status=OperationStatus.SUCCEEDED)

    monkeypatch.setattr(realistic_runner, "OneCCliAdapter", Cli)
    session = cast(
        Any,
        SimpleNamespace(
            environment=Environment(),
            recovery=SimpleNamespace(mcp=Mcp()),
            paths=SimpleNamespace(evidence_root=tmp_path / "evidence"),
        ),
    )
    config = cast(
        Any,
        SimpleNamespace(
            runtime_controls=SimpleNamespace(operation=object()),
            source_origin=bind_configuration_check_profile_to_source_origin(
                "private-profile:owner-real-cf",
                ConfigurationCheckProfile.SERVER,
            ),
        ),
    )
    target = cast(
        Any,
        SimpleNamespace(
            object_type="AccountingRegister",
            name="Хозрасчетный",
            reference="AccountingRegister.Хозрасчетный",
        ),
    )

    await _prepare_task_environment(
        session,
        config,
        baseline.resolve(),
        "AccountingRegisters/Хозрасчетный/Ext/RecordSetModule.bsl",
        target,
    )

    assert calls == ["clone", "targeted-load", "update"]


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
    snapshot, reason = _snapshot_workspace(tmp_path / "missing-workspace", ())

    assert snapshot == {}
    assert reason == "workspace snapshot failed: RealisticTaskPackError"


def test_corrupt_plan_reporting_becomes_a_scored_failure() -> None:
    class BrokenStore:
        def load_plan(self) -> Any:
            raise OSError("corrupt")

    resources, reason = _load_discovered_resources(cast(Any, SimpleNamespace(store=BrokenStore())))

    assert resources == ()
    assert reason == "product plan report failed: OSError"


def test_missing_plan_reporting_becomes_a_scored_failure() -> None:
    resources, reason = _load_discovered_resources(
        cast(Any, SimpleNamespace(store=SimpleNamespace(load_plan=lambda: None)))
    )

    assert resources == ()
    assert reason == "product plan report is unavailable"
