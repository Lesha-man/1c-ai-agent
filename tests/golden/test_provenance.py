from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from tests.golden.benchmark import BenchmarkError
from tests.golden.benchmark import provenance as provenance_module
from tests.golden.benchmark.provenance import (
    attest_product_checkout,
    diagnose_product_checkout,
)

_HEAD = "a" * 40
_STATUS = ("git", "status", "--porcelain=v1", "--untracked-files=all")
_IGNORED = (
    "git",
    "ls-files",
    "--others",
    "--ignored",
    "--exclude-standard",
    "-z",
    "--",
    ":(top,glob)agent/**",
    ":(top,glob)tools/**",
    ":(top,glob)integrations/**",
    ":(top,glob)tests/**",
    ":(top,glob)scripts/**",
    ":(top,glob)*.py",
    ":(top,glob)*.pyc",
    ":(top,glob)*.pyo",
    ":(top,glob)*.pyd",
    ":(top,glob)*.so",
)


def _runner(
    replies: Mapping[tuple[str, ...], tuple[int, str]],
) -> Callable[[tuple[str, ...], Path], subprocess.CompletedProcess[str]]:
    def run(command: tuple[str, ...], cwd: Path) -> subprocess.CompletedProcess[str]:
        assert cwd.is_absolute()
        returncode, stdout = replies[command]
        return subprocess.CompletedProcess(command, returncode, stdout, "")

    return run


def test_default_process_runner_scopes_safe_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run(
        command: tuple[str, ...],
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        captured["command"] = command
        captured["cwd"] = kwargs.get("cwd")
        return subprocess.CompletedProcess(command, 0, _HEAD + "\n", "")

    monkeypatch.setattr(getattr(provenance_module, "subprocess"), "run", fake_run)

    completed = provenance_module._run_process(("git", "rev-parse", "HEAD"), tmp_path)

    assert completed.returncode == 0
    assert captured["command"] == (
        "git",
        "-c",
        f"safe.directory={tmp_path}",
        "rev-parse",
        "HEAD",
    )
    assert captured["cwd"] == tmp_path


def test_product_checkout_diagnostic_reports_only_aggregate_shape(tmp_path: Path) -> None:
    diagnostic = diagnose_product_checkout(
        tmp_path,
        expected_commit=_HEAD,
        process_runner=_runner(
            {
                ("git", "rev-parse", "HEAD"): (0, _HEAD + "\n"),
                _STATUS: (0, " M secret.py\n?? private.txt\n"),
                _IGNORED: (0, "tests/__pycache__/secret.pyc\x00tests/report.json\x00"),
            }
        ),
    )

    assert diagnostic.root_available
    assert diagnostic.head_command_ok
    assert diagnostic.head_valid
    assert diagnostic.expected_head_matches is True
    assert diagnostic.status_command_ok
    assert diagnostic.dirty_entries == 2
    assert diagnostic.ignored_command_ok
    assert diagnostic.ignored_importable_entries == 1
    assert "secret" not in repr(diagnostic)


def test_product_checkout_attestation_accepts_clean_matching_head(tmp_path: Path) -> None:
    commit = attest_product_checkout(
        tmp_path,
        expected_commit=_HEAD.upper(),
        process_runner=_runner(
            {
                ("git", "rev-parse", "HEAD"): (0, _HEAD + "\n"),
                _STATUS: (0, ""),
                _IGNORED: (0, ""),
            }
        ),
    )

    assert commit == _HEAD


def test_product_checkout_attestation_rejects_expected_commit_mismatch(tmp_path: Path) -> None:
    with pytest.raises(BenchmarkError, match="does not match checkout HEAD"):
        attest_product_checkout(
            tmp_path,
            expected_commit="b" * 40,
            process_runner=_runner(
                {
                    ("git", "rev-parse", "HEAD"): (0, _HEAD + "\n"),
                    _STATUS: (0, ""),
                    _IGNORED: (0, ""),
                }
            ),
        )


def test_product_checkout_attestation_rejects_dirty_tracked_checkout(tmp_path: Path) -> None:
    with pytest.raises(BenchmarkError, match="tracked or non-ignored untracked"):
        attest_product_checkout(
            tmp_path,
            process_runner=_runner(
                {
                    ("git", "rev-parse", "HEAD"): (0, _HEAD + "\n"),
                    _STATUS: (
                        0,
                        " M tests/golden/live_runner.py\n",
                    ),
                }
            ),
        )


def test_product_checkout_attestation_rejects_untracked_import_shadow(tmp_path: Path) -> None:
    with pytest.raises(BenchmarkError, match="tracked or non-ignored untracked"):
        attest_product_checkout(
            tmp_path,
            process_runner=_runner(
                {
                    ("git", "rev-parse", "HEAD"): (0, _HEAD + "\n"),
                    _STATUS: (
                        0,
                        "?? scripts/openai.py\n",
                    ),
                }
            ),
        )


def test_product_checkout_attestation_rejects_ignored_bytecode(tmp_path: Path) -> None:
    with pytest.raises(BenchmarkError, match="ignored executable or importable"):
        attest_product_checkout(
            tmp_path,
            process_runner=_runner(
                {
                    ("git", "rev-parse", "HEAD"): (0, _HEAD + "\n"),
                    _STATUS: (0, ""),
                    _IGNORED: (
                        0,
                        "tests/golden/benchmark/__pycache__/grading.cpython-313.pyc\x00",
                    ),
                }
            ),
        )


def test_product_checkout_attestation_allows_ignored_non_executable_config(
    tmp_path: Path,
) -> None:
    commit = attest_product_checkout(
        tmp_path,
        process_runner=_runner(
            {
                ("git", "rev-parse", "HEAD"): (0, _HEAD + "\n"),
                _STATUS: (0, ""),
                _IGNORED: (0, "runtime.local.json\x00tests/golden/report.json\x00"),
            }
        ),
    )

    assert commit == _HEAD


def test_product_checkout_attestation_rejects_malformed_git_head(tmp_path: Path) -> None:
    with pytest.raises(BenchmarkError, match="git HEAD"):
        attest_product_checkout(
            tmp_path,
            process_runner=_runner(
                {
                    ("git", "rev-parse", "HEAD"): (0, "not-a-sha\n"),
                }
            ),
        )
