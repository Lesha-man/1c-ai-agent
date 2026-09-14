from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "runner-ops.yml"
MODULE_PATH = ROOT / "scripts" / "runner_ops_contract.py"
SPEC = importlib.util.spec_from_file_location("runner_ops_contract", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
runner_ops_contract = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner_ops_contract)


def _git(repository: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _git_bytes(repository: Path, *arguments: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=True,
        capture_output=True,
    ).stdout


def _task_repository(tmp_path: Path, task: bytes = b"Write-Output 'ok'\n") -> tuple[Path, str]:
    repository = tmp_path / "repo"
    repository.mkdir()
    _git(repository, "init")
    _git(repository, "config", "user.email", "runner-ops@example.invalid")
    _git(repository, "config", "user.name", "Runner Ops Test")
    task_path = repository / "runner-ops" / "task.ps1"
    task_path.parent.mkdir()
    task_path.write_bytes(task)
    _git(repository, "add", "runner-ops/task.ps1")
    _git(repository, "commit", "-m", "task")
    return repository, _git(repository, "rev-parse", "HEAD")


def test_workflow_is_pinned_to_the_audited_channel() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "chatgpt-code-agent-1/runner-ops" in workflow
    assert "- runner-ops/task.ps1" in workflow
    assert "workflow_dispatch:" not in workflow
    assert "pull_request:" not in workflow
    assert "issue_comment:" not in workflow
    assert "contents: read" in workflow
    assert "group: onec-integration-${{ github.repository }}" in workflow
    assert "cancel-in-progress: false" in workflow
    assert "if: github.actor == 'Lesha-man' && github.triggering_actor == 'Lesha-man'" in workflow
    assert "runs-on: [self-hosted, Windows, X64, onec, integration]" in workflow
    assert "timeout-minutes: 15" in workflow
    assert "timeout-minutes: 10" in workflow
    assert "ref: ${{ github.sha }}" in workflow
    assert "persist-credentials: false" in workflow
    assert "if: always()" in workflow
    assert "actions/upload-artifact@v4" in workflow
    assert "secrets." not in workflow


def test_bootstrap_does_not_contain_an_operational_task() -> None:
    assert not (ROOT / "runner-ops" / "task.ps1").exists()


def test_git_scopes_safe_directory_to_exact_resolved_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = tmp_path / "repo"
    repository.mkdir()
    calls: list[list[str]] = []

    def fake_run(
        command: list[str], *, check: bool, capture_output: bool
    ) -> subprocess.CompletedProcess[bytes]:
        assert check is False
        assert capture_output is True
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=b"head\n", stderr=b"")

    monkeypatch.setattr(runner_ops_contract.subprocess, "run", fake_run)

    output = runner_ops_contract._git(repository, "rev-parse", "HEAD")
    resolved = repository.resolve(strict=True)

    assert output == b"head\n"
    assert calls == [
        [
            "git",
            "-c",
            f"safe.directory={resolved.as_posix()}",
            "-C",
            str(resolved),
            "rev-parse",
            "HEAD",
        ]
    ]


def test_git_reads_current_checkout_with_scoped_safe_directory() -> None:
    actual_root = Path(
        runner_ops_contract._git(ROOT, "rev-parse", "--show-toplevel")
        .decode("utf-8")
        .strip()
    ).resolve()

    assert actual_root == ROOT.resolve()


def test_prepare_extracts_exact_committed_bytes_and_records_evidence(tmp_path: Path) -> None:
    task = b"Write-Output 'exact bytes'\r\n"
    repository, sha = _task_repository(tmp_path, task)
    results = repository / "runner-ops" / "results"
    committed_task = _git_bytes(repository, "cat-file", "blob", f"{sha}:runner-ops/task.ps1")
    (repository / "runner-ops" / "task.ps1").write_bytes(b"uncommitted replacement\n")

    metadata = runner_ops_contract.prepare_task(
        repository=repository,
        results=results,
        expected_sha=sha,
        actual_ref="refs/heads/chatgpt-code-agent-1/runner-ops",
        expected_ref="refs/heads/chatgpt-code-agent-1/runner-ops",
        actor="Lesha-man",
        expected_actor="Lesha-man",
        triggering_actor="Lesha-man",
        runner_name="onec-runner",
    )

    assert (results / "task.ps1").read_bytes() == committed_task
    assert metadata["task_sha256"] == hashlib.sha256(committed_task).hexdigest()
    assert json.loads((results / "metadata.json").read_text(encoding="utf-8")) == metadata


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"expected_sha": "not-a-sha"}, "expected SHA"),
        ({"actual_ref": "refs/heads/main"}, "unexpected ref"),
        ({"actor": "somebody-else"}, "unexpected actor"),
        ({"triggering_actor": "somebody-else"}, "unexpected triggering actor"),
    ],
)
def test_prepare_rejects_untrusted_invocation(
    tmp_path: Path, override: dict[str, str], message: str
) -> None:
    repository, sha = _task_repository(tmp_path)
    arguments: dict[str, Any] = {
        "repository": repository,
        "results": repository / "runner-ops" / "results",
        "expected_sha": sha,
        "actual_ref": "refs/heads/chatgpt-code-agent-1/runner-ops",
        "expected_ref": "refs/heads/chatgpt-code-agent-1/runner-ops",
        "actor": "Lesha-man",
        "expected_actor": "Lesha-man",
        "triggering_actor": "Lesha-man",
        "runner_name": "onec-runner",
    }
    arguments.update(override)

    with pytest.raises(runner_ops_contract.ContractError, match=message):
        runner_ops_contract.prepare_task(**arguments)


def test_prepare_rejects_checkout_drift(tmp_path: Path) -> None:
    repository, sha = _task_repository(tmp_path)
    task_path = repository / "runner-ops" / "task.ps1"
    task_path.write_text("Write-Output 'new commit'\n", encoding="utf-8")
    _git(repository, "add", "runner-ops/task.ps1")
    _git(repository, "commit", "-m", "new task")

    with pytest.raises(runner_ops_contract.ContractError, match="does not match event SHA"):
        runner_ops_contract.prepare_task(
            repository=repository,
            results=repository / "runner-ops" / "results",
            expected_sha=sha,
            actual_ref="refs/heads/chatgpt-code-agent-1/runner-ops",
            expected_ref="refs/heads/chatgpt-code-agent-1/runner-ops",
            actor="Lesha-man",
            expected_actor="Lesha-man",
            triggering_actor="Lesha-man",
            runner_name="onec-runner",
        )


def test_prepare_fails_closed_if_results_path_already_exists(tmp_path: Path) -> None:
    repository, sha = _task_repository(tmp_path)
    results = repository / "runner-ops" / "results"
    results.mkdir()

    with pytest.raises(runner_ops_contract.ContractError, match="already exists"):
        runner_ops_contract.prepare_task(
            repository=repository,
            results=results,
            expected_sha=sha,
            actual_ref="refs/heads/chatgpt-code-agent-1/runner-ops",
            expected_ref="refs/heads/chatgpt-code-agent-1/runner-ops",
            actor="Lesha-man",
            expected_actor="Lesha-man",
            triggering_actor="Lesha-man",
            runner_name="onec-runner",
        )


def test_prepare_rejects_a_different_results_path(tmp_path: Path) -> None:
    repository, sha = _task_repository(tmp_path)

    with pytest.raises(runner_ops_contract.ContractError, match="unexpected results directory"):
        runner_ops_contract.prepare_task(
            repository=repository,
            results=tmp_path / "somewhere-else",
            expected_sha=sha,
            actual_ref="refs/heads/chatgpt-code-agent-1/runner-ops",
            expected_ref="refs/heads/chatgpt-code-agent-1/runner-ops",
            actor="Lesha-man",
            expected_actor="Lesha-man",
            triggering_actor="Lesha-man",
            runner_name="onec-runner",
        )
