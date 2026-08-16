from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from tests.golden.benchmark import BenchmarkError
from tests.golden.benchmark.provenance import attest_product_checkout

_HEAD = "a" * 40
_STATUS = ("git", "status", "--porcelain=v1", "--untracked-files=all")


def _runner(
    replies: Mapping[tuple[str, ...], tuple[int, str]],
) -> Callable[[tuple[str, ...], Path], subprocess.CompletedProcess[str]]:
    def run(command: tuple[str, ...], cwd: Path) -> subprocess.CompletedProcess[str]:
        assert cwd.is_absolute()
        returncode, stdout = replies[command]
        return subprocess.CompletedProcess(command, returncode, stdout, "")

    return run


def test_product_checkout_attestation_accepts_clean_matching_head(tmp_path: Path) -> None:
    commit = attest_product_checkout(
        tmp_path,
        expected_commit=_HEAD.upper(),
        process_runner=_runner(
            {
                ("git", "rev-parse", "HEAD"): (0, _HEAD + "\n"),
                _STATUS: (0, ""),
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
