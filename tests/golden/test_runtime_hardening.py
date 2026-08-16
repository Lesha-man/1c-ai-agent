from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

import tests.golden.benchmark.dependencies as dependency_attestation
from integrations.cc_1c_skills import PINNED_REVISION as SKILL_PINNED_REVISION
from integrations.local_runtime import LocalRuntimeSession
from integrations.onec_mcp import UPSTREAM_REVISION as MCP_PINNED_REVISION
from tests.golden.benchmark import BenchmarkError
from tests.golden.instrumentation import _enterprise_failure
from tests.golden.live_runner import (
    _benchmark_enterprise_resolver,
    _cleanup_cancelled_task,
    _create_output_root,
    _install_benchmark_enterprise_resolver,
    _required_string,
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


def test_retry_enterprise_resolver_preserves_requested_scenario_id() -> None:
    scenario_id = TestScenarioId("model-generated-verification-id")

    scenario = _benchmark_enterprise_resolver(scenario_id)

    assert scenario is not None
    assert scenario.scenario_id == scenario_id
    assert [step.target for step in scenario.steps if step.target] == ["КРЛФ ПС"]


def test_retry_enterprise_wiring_is_scoped_to_declared_task() -> None:
    original = object()
    enterprise = SimpleNamespace(_scenario_resolver=original)
    session = cast(
        LocalRuntimeSession,
        SimpleNamespace(enterprise=enterprise),
    )

    _install_benchmark_enterprise_resolver(
        session,
        "code-business-rule",
    )
    assert enterprise._scenario_resolver is original

    _install_benchmark_enterprise_resolver(
        session,
        "retry-enterprise-failure",
    )
    assert enterprise._scenario_resolver is _benchmark_enterprise_resolver
