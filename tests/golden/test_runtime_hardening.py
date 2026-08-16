from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

import tests.golden.benchmark.dependencies as dependency_attestation
from integrations.cc_1c_skills import PINNED_REVISION as SKILL_PINNED_REVISION
from integrations.local_runtime import LocalRuntimeSession
from integrations.local_runtime_config import LocalRuntimeConfig
from integrations.onec_mcp import UPSTREAM_REVISION as MCP_PINNED_REVISION
from tests.golden.benchmark import BenchmarkError
from tests.golden.instrumentation import _enterprise_failure
from tests.golden.live_runner import (
    _cleanup_cancelled_task,
    _create_output_root,
    _required_string,
    _verify_enterprise,
)
from tests.golden.pack import ROOT
from tools.onec import (
    CapabilityName,
    Diagnostic,
    EvidenceKind,
    EvidenceRef,
    OperationResult,
    OperationScope,
    OperationStatus,
    TestObservation,
    TestScenarioId,
)


def test_dependency_attestation_compares_skill_bytes_to_fresh_pin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skills = tmp_path / "skills"
    mcp = tmp_path / "mcp"
    skills.mkdir()
    mcp.mkdir()
    (skills / "skill.md").write_text("pinned", encoding="utf-8")

    def fake_skills_materialize(destination: Path) -> Path:
        destination.mkdir()
        (destination / "skill.md").write_text("pinned", encoding="utf-8")
        return destination

    monkeypatch.setattr(
        dependency_attestation,
        "materialize_skills",
        fake_skills_materialize,
    )
    monkeypatch.setattr(
        dependency_attestation,
        "materialize_mcp",
        lambda destination: destination,
    )

    attested = dependency_attestation.attest_dependency_materializations(
        skills_root=skills,
        mcp_root=mcp,
    )

    assert attested.skill_revision == SKILL_PINNED_REVISION
    assert attested.mcp_revision == MCP_PINNED_REVISION

    (skills / "skill.md").write_text("locally edited", encoding="utf-8")
    with pytest.raises(BenchmarkError, match="does not match the pinned revision"):
        dependency_attestation.attest_dependency_materializations(
            skills_root=skills,
            mcp_root=mcp,
        )


def test_injected_enterprise_failure_drops_real_success_evidence() -> None:
    scenario = TestScenarioId("fixture.enterprise.pass")
    successful = OperationResult(
        CapabilityName.RUN_TEST,
        OperationStatus.SUCCEEDED,
        0.25,
        OperationScope.full(),
        value=TestObservation(scenario, True, "real pass"),
        evidence=(
            EvidenceRef(
                "real-success",
                EvidenceKind.TEST_RESULT,
                "evidence/real-success.json",
            ),
        ),
        diagnostics=(Diagnostic.bounded("enterprise.passed", "real pass"),),
    )

    injected = _enterprise_failure(successful)

    assert injected.status is OperationStatus.FAILED
    assert injected.value is None
    assert injected.evidence == ()
    assert [item.code for item in injected.diagnostics] == [
        "benchmark.injected-enterprise-assertion"
    ]
    assert injected.failure is not None
    assert injected.failure.message.startswith("declared benchmark fault")


def test_output_root_rejects_symlink_parent_that_resolves_into_repository(
    tmp_path: Path,
) -> None:
    alias = tmp_path / "repo-alias"
    try:
        alias.symlink_to(ROOT, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink_creation is unavailable: {exc}")

    with pytest.raises(BenchmarkError, match="outside the repository"):
        _create_output_root(alias / "benchmark-output")


def test_output_root_containment_race_never_deletes_resolved_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "race-output"
    real_resolve = Path.resolve

    def raced_resolve(path: Path, strict: bool = False) -> Path:
        if path == target and path.exists():
            return ROOT
        return real_resolve(path, strict=strict)

    def forbidden_rmtree(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError(
            "containment rejection must never recursively delete a resolved target"
        )

    monkeypatch.setattr(Path, "resolve", raced_resolve)
    monkeypatch.setattr(shutil, "rmtree", forbidden_rmtree)

    with pytest.raises(BenchmarkError, match="outside the repository"):
        _create_output_root(target)

    assert ROOT.is_dir()
    assert not target.exists()


def test_required_string_error_identifies_the_field() -> None:
    with pytest.raises(
        BenchmarkError,
        match="Golden field request must be a non-empty string",
    ):
        _required_string({"request": "   "}, "request")


class _FakeSession:
    def __init__(self, run_root: Path) -> None:
        self.closed = False
        self.environment_cleaned = False
        self.workspace_cleaned = False
        self.environment = SimpleNamespace(
            settings=SimpleNamespace(run_root=run_root),
            cleanup=self._cleanup_environment,
        )
        self.workspace = SimpleNamespace(cleanup=self._cleanup_workspace)

    async def close(self) -> None:
        self.closed = True

    def _cleanup_environment(self) -> None:
        self.environment_cleaned = True
        shutil.rmtree(self.environment.settings.run_root)

    def _cleanup_workspace(self) -> None:
        self.workspace_cleaned = True


@pytest.mark.asyncio
async def test_cancelled_task_cleanup_closes_session_and_removes_owned_resources(
    tmp_path: Path,
) -> None:
    run_root = tmp_path / "run"
    run_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".golden-run.json").write_text("{}", encoding="utf-8")
    (workspace / "source.bsl").write_text("test", encoding="utf-8")
    session = _FakeSession(run_root)

    await _cleanup_cancelled_task(
        cast(LocalRuntimeSession, session),
        workspace,
    )

    assert session.closed
    assert session.environment_cleaned
    assert session.workspace_cleaned
    assert not run_root.exists()
    assert not workspace.exists()


@pytest.mark.asyncio
async def test_retry_enterprise_verification_fails_closed_without_behavior_scenario(
    tmp_path: Path,
) -> None:
    verified = await _verify_enterprise(
        "retry-enterprise-failure",
        None,
        None,
        cast(LocalRuntimeConfig, SimpleNamespace()),
        cast(LocalRuntimeSession, SimpleNamespace()),
        tmp_path,
        tmp_path / "1cv8.exe",
    )

    assert not verified
