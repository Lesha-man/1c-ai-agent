from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from pathlib import Path

from .models import BenchmarkError

_GIT_SHA = re.compile(r"^[0-9a-f]{40}$")
_IGNORED_IMPORT_STATUS = (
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
_IMPORTABLE_SUFFIXES = frozenset({".py", ".pyc", ".pyo", ".pyd", ".so"})
ProcessRunner = Callable[[tuple[str, ...], Path], subprocess.CompletedProcess[str]]


def attest_product_checkout(
    repository_root: Path,
    *,
    expected_commit: str | None = None,
    process_runner: ProcessRunner | None = None,
) -> str:
    """Return the exact clean checkout commit or fail closed.

    Every tracked change, every non-ignored untracked path, and ignored executable or
    importable Python artifacts under repository code roots are rejected. Ignored local
    configuration and environments outside those code roots may remain present.
    """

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
        ("git", "status", "--porcelain=v1", "--untracked-files=all"),
        root,
    )
    if status_result.returncode != 0:
        raise BenchmarkError("cannot attest Product Alpha checkout state")
    if status_result.stdout.strip():
        raise BenchmarkError(
            "Product Alpha checkout has tracked or non-ignored untracked changes; "
            "benchmark commit provenance is ambiguous"
        )

    ignored_result = runner(_IGNORED_IMPORT_STATUS, root)
    if ignored_result.returncode != 0:
        raise BenchmarkError("cannot attest ignored Product Alpha executable artifacts")
    ignored_imports = _ignored_import_artifacts(ignored_result.stdout)
    if ignored_imports:
        raise BenchmarkError(
            "Product Alpha checkout has ignored executable or importable artifacts; "
            "benchmark commit provenance is ambiguous"
        )

    if expected_commit is not None:
        expected = expected_commit.strip().casefold()
        if _GIT_SHA.fullmatch(expected) is None:
            raise BenchmarkError("expected Product Alpha commit must be a full lowercase Git SHA")
        if expected != head:
            raise BenchmarkError("expected Product Alpha commit does not match checkout HEAD")
    return head


def _ignored_import_artifacts(raw: str) -> tuple[str, ...]:
    result: list[str] = []
    for value in raw.split("\x00"):
        path = value.strip()
        if not path:
            continue
        if Path(path).suffix.casefold() in _IMPORTABLE_SUFFIXES:
            result.append(path)
    return tuple(result)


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
