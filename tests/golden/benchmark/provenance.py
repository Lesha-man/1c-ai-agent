from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from pathlib import Path

from .models import BenchmarkError

_GIT_SHA = re.compile(r"^[0-9a-f]{40}$")
ProcessRunner = Callable[[tuple[str, ...], Path], subprocess.CompletedProcess[str]]


def attest_product_checkout(
    repository_root: Path,
    *,
    expected_commit: str | None = None,
    process_runner: ProcessRunner | None = None,
) -> str:
    """Return the exact clean tracked checkout commit or fail closed."""

    root = Path(repository_root).resolve()
    if not root.is_dir():
        raise BenchmarkError("Product Alpha repository root is unavailable")
    runner = process_runner or _run_process

    head_result = runner(("git", "rev-parse", "HEAD"), root)
    if head_result.returncode != 0:
        raise BenchmarkError("cannot resolve Product Alpha git commit")
    head = head_result.stdout.strip().casefold()
    if _GIT_SHA.fullmatch(head) is None:
        raise BenchmarkError("Product Alpha git HEAD is not a full lowercase SHA")

    status_result = runner(
        ("git", "status", "--porcelain=v1", "--untracked-files=no"),
        root,
    )
    if status_result.returncode != 0:
        raise BenchmarkError("cannot attest Product Alpha tracked checkout state")
    if status_result.stdout.strip():
        raise BenchmarkError(
            "Product Alpha tracked checkout is dirty; benchmark commit provenance is ambiguous"
        )

    if expected_commit is not None:
        expected = expected_commit.strip().casefold()
        if _GIT_SHA.fullmatch(expected) is None:
            raise BenchmarkError("expected Product Alpha commit must be a full lowercase Git SHA")
        if expected != head:
            raise BenchmarkError("expected Product Alpha commit does not match checkout HEAD")
    return head


def _run_process(
    command: tuple[str, ...],
    cwd: Path,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BenchmarkError("cannot execute git for Product Alpha provenance attestation") from exc


__all__ = ["ProcessRunner", "attest_product_checkout"]
