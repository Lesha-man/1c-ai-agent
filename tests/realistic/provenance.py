from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .pack import RealisticPackError, load_manifest, validate_source_checkout

_GIT_SHA = re.compile(r"^[0-9a-f]{40}$")
ProcessRunner = Callable[[tuple[str, ...], Path], subprocess.CompletedProcess[str]]


def attest_source_checkout(
    checkout_root: Path,
    *,
    process_runner: ProcessRunner | None = None,
) -> Path:
    manifest = load_manifest()
    source = _mapping(manifest.get("source"), "source")
    expected_revision = _sha(source.get("revision"), "source.revision")
    expected_tree = _sha(source.get("source_tree"), "source.source_tree")
    source_subdir = _string(source.get("source_subdir"), "source.source_subdir")
    root = Path(checkout_root).resolve()
    if not root.is_dir():
        raise RealisticPackError("realistic source checkout is unavailable")
    runner = process_runner or _run_process

    head = _git_sha(runner(("git", "rev-parse", "HEAD"), root), "source checkout HEAD")
    if head != expected_revision:
        raise RealisticPackError("realistic source checkout HEAD disagrees with pinned revision")
    tree = _git_sha(
        runner(("git", "rev-parse", f"HEAD:{source_subdir}"), root),
        "source subtree",
    )
    if tree != expected_tree:
        raise RealisticPackError("realistic source subtree disagrees with pinned tree")
    status = runner(("git", "status", "--porcelain=v1", "--untracked-files=all"), root)
    if status.returncode != 0:
        raise RealisticPackError("cannot attest realistic source checkout status")
    if status.stdout.strip():
        raise RealisticPackError("realistic source checkout must remain clean")
    return validate_source_checkout(root)


def _mapping(value: object, label: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise RealisticPackError(f"{label} must be an object")
    return value


def _string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RealisticPackError(f"{label} must be a non-empty string")
    return value.strip()


def _sha(value: object, label: str) -> str:
    text = _string(value, label).casefold()
    if _GIT_SHA.fullmatch(text) is None:
        raise RealisticPackError(f"{label} must be a full lowercase Git SHA")
    return text


def _git_sha(result: subprocess.CompletedProcess[str], label: str) -> str:
    if result.returncode != 0:
        raise RealisticPackError(f"cannot resolve {label}")
    value = result.stdout.strip().casefold()
    if _GIT_SHA.fullmatch(value) is None:
        raise RealisticPackError(f"{label} is not a full lowercase Git SHA")
    return value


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
        raise RealisticPackError("cannot execute git for realistic source attestation") from exc


__all__ = ["ProcessRunner", "attest_source_checkout"]
