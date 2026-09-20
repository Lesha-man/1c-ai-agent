from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

import cli
from agent.report import FinalReport
from agent.runtime import RuntimeRunResult
from agent.state import TaskState, TaskStatus
from integrations.local_runtime import LocalSessionFinalization
from integrations.local_runtime_config import LocalRuntimeConfig
from integrations.onec_standards import OneCOfficialStandardsProvider


@dataclass
class _FakeSession:
    task_id: str
    status: TaskStatus
    runtime_blocked: bool = False
    ambiguous_mutation: bool = False
    cleanup_error: bool = False
    close_error: bool = False
    closed: bool = False

    async def run(self, *, now: Callable[[], str]) -> RuntimeRunResult:
        del now
        state = cast(TaskState, SimpleNamespace(status=self.status))
        return RuntimeRunResult(
            state,
            "fake deterministic result",
            ambiguous_mutation=self.ambiguous_mutation,
            runtime_blocked=self.runtime_blocked,
        )

    def finalize(self, result: RuntimeRunResult) -> LocalSessionFinalization:
        del result
        report = FinalReport(
            {
                "schema_version": 1,
                "task_id": self.task_id,
                "goal": "fake goal",
                "outcome": self.status.value,
                "verified": self.status is TaskStatus.COMPLETED,
                "changed_resources": [],
                "attempts": [],
                "criteria": [],
                "evidence_refs": [],
                "blocker": None,
                "manual_action": None,
            }
        )
        return LocalSessionFinalization(report, Path("final-report.json"))

    def cleanup_terminal(self, result: RuntimeRunResult) -> None:
        del result
        if self.cleanup_error:
            raise RuntimeError("fake cleanup failure")

    async def close(self) -> None:
        self.closed = True
        if self.close_error:
            raise RuntimeError("fake close failure")


def _config(tmp_path: Path) -> LocalRuntimeConfig:
    workspace = tmp_path / "workspace"
    mcp = tmp_path / "mcp"
    skills = tmp_path / "skills"
    tasks = tmp_path / "tasks"
    onec = tmp_path / "1cv8.exe"
    for path in (workspace, mcp, skills):
        path.mkdir()
    onec.write_bytes(b"stub")
    return LocalRuntimeConfig(
        workspace,
        tasks,
        mcp,
        skills,
        Path(sys.executable),
        onec,
        "openai",
        "gpt-test",
        "OPENAI_API_KEY",
        "medium",
        "test-workspace",
        "rev-test",
    )


@pytest.mark.asyncio
async def test_cli_new_task_emits_machine_report_and_applies_explicit_overrides(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    captured: list[LocalRuntimeConfig] = []
    captured_kwargs: list[dict[str, object]] = []
    session = _FakeSession("a" * 32, TaskStatus.COMPLETED)

    def new_factory(runtime: LocalRuntimeConfig, **kwargs: object) -> _FakeSession:
        captured_kwargs.append(kwargs)
        captured.append(runtime)
        return session

    code = await cli.run_cli_async(
        [
            "Fix calculation",
            "--json",
            "--model",
            "gpt-override",
            "--max-attempts",
            "5",
            "--model-timeout",
            "30",
            "--operation-timeout",
            "60",
        ],
        config_loader=lambda _path: config,
        new_factory=new_factory,
    )

    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert code == cli.EXIT_SUCCESS
    assert payload["outcome"] == TaskStatus.COMPLETED.value
    assert captured[0].model == "gpt-override"
    assert captured[0].max_attempts == 5
    assert captured[0].model_timeout_seconds == 30
    assert captured[0].operation_timeout_seconds == 60
    standards = captured_kwargs[0]["standards_provider"]
    assert isinstance(standards, OneCOfficialStandardsProvider)
    assert standards._cache.path == config.task_root / "knowledge" / "v8std.sqlite"
    assert "phase=created" in output.err
    assert "phase=finished" in output.err
    assert session.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "runtime_blocked", "ambiguous", "expected"),
    [
        (TaskStatus.FAILED, False, False, cli.EXIT_TASK_FAILED),
        (TaskStatus.BLOCKED, False, False, cli.EXIT_BLOCKED),
        (TaskStatus.CANCELLED, False, False, cli.EXIT_CANCELLED),
        (TaskStatus.EXECUTING, True, False, cli.EXIT_RUNTIME),
        (TaskStatus.EXECUTING, True, True, cli.EXIT_RUNTIME),
    ],
)
async def test_cli_exit_codes_are_stable_for_terminal_and_runtime_results(
    tmp_path: Path,
    status: TaskStatus,
    runtime_blocked: bool,
    ambiguous: bool,
    expected: int,
) -> None:
    config = _config(tmp_path)
    session = _FakeSession(
        "b" * 32,
        status,
        runtime_blocked=runtime_blocked,
        ambiguous_mutation=ambiguous,
    )

    code = await cli.run_cli_async(
        ["Fake task", "--json"],
        config_loader=lambda _path: config,
        new_factory=lambda _config, **_kwargs: session,
    )

    assert code == expected
    assert session.closed


@pytest.mark.asyncio
async def test_cli_resume_uses_durable_task_id_and_runtime_close_failure_is_non_success(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    task_id = "c" * 32
    expected_path = config.task_paths(task_id).task_dir
    session = _FakeSession(task_id, TaskStatus.COMPLETED, close_error=True)
    received: list[Path] = []

    def resume_factory(
        runtime: LocalRuntimeConfig,
        path: Path,
        **kwargs: object,
    ) -> _FakeSession:
        assert runtime == config
        assert "standards_provider" in kwargs
        received.append(path)
        return session

    code = await cli.run_cli_async(
        ["--resume", task_id, "--json"],
        config_loader=lambda _path: config,
        resume_factory=resume_factory,
    )

    assert received == [expected_path]
    assert code == cli.EXIT_RUNTIME
    assert session.closed
