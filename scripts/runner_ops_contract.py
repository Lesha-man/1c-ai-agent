"""Fail-closed preparation for the audited Windows runner operations channel."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path

TASK_PATH = "runner-ops/task.ps1"
RESULTS_PATH = Path("runner-ops/results")
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")


class ContractError(RuntimeError):
    """Raised when the runner-operations invocation violates its contract."""


def _git(repository: Path, *arguments: str) -> bytes:
    trusted_repository = repository.resolve(strict=True)
    completed = subprocess.run(
        [
            "git",
            "-c",
            f"safe.directory={trusted_repository.as_posix()}",
            "-C",
            str(trusted_repository),
            *arguments,
        ],
        check=False,
        capture_output=True,
    )
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise ContractError(f"git {' '.join(arguments)} failed: {detail}")
    return completed.stdout


def prepare_task(
    *,
    repository: Path,
    results: Path,
    expected_sha: str,
    actual_ref: str,
    expected_ref: str,
    actor: str,
    expected_actor: str,
    triggering_actor: str,
    runner_name: str,
) -> dict[str, str]:
    """Extract the fixed task blob at the exact triggering commit and record evidence."""
    if SHA_PATTERN.fullmatch(expected_sha) is None:
        raise ContractError("expected SHA must be a lowercase 40-character commit SHA")
    if actual_ref != expected_ref:
        raise ContractError(f"unexpected ref: {actual_ref!r}")
    if actor != expected_actor:
        raise ContractError(f"unexpected actor: {actor!r}")
    if triggering_actor != expected_actor:
        raise ContractError(f"unexpected triggering actor: {triggering_actor!r}")

    repository = repository.resolve(strict=True)
    expected_results = repository / RESULTS_PATH
    if results.resolve(strict=False) != expected_results:
        raise ContractError(f"unexpected results directory: {results}")
    actual_sha = _git(repository, "rev-parse", "HEAD").decode("ascii").strip()
    if actual_sha != expected_sha:
        raise ContractError(f"checkout SHA {actual_sha!r} does not match event SHA")

    object_spec = f"{expected_sha}:{TASK_PATH}"
    object_type = _git(repository, "cat-file", "-t", object_spec).decode("ascii").strip()
    if object_type != "blob":
        raise ContractError(f"task object is {object_type!r}, not a blob")
    task_bytes = _git(repository, "cat-file", "blob", object_spec)
    if not task_bytes:
        raise ContractError("task blob is empty")

    if results.exists():
        raise ContractError(f"results directory already exists: {results}")
    results.mkdir(parents=False)
    prepared_task = results / "task.ps1"
    prepared_task.write_bytes(task_bytes)

    metadata = {
        "actor": actor,
        "commit_sha": expected_sha,
        "ref": actual_ref,
        "runner_name": runner_name,
        "task_path": TASK_PATH,
        "task_sha256": hashlib.sha256(task_bytes).hexdigest(),
        "triggering_actor": triggering_actor,
    }
    (results / "metadata.json").write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(metadata, sort_keys=True))
    return metadata


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    prepare = subparsers.add_parser("prepare")
    prepare.add_argument("--repository", type=Path, required=True)
    prepare.add_argument("--results", type=Path, required=True)
    prepare.add_argument("--expected-sha", required=True)
    prepare.add_argument("--actual-ref", required=True)
    prepare.add_argument("--expected-ref", required=True)
    prepare.add_argument("--actor", required=True)
    prepare.add_argument("--expected-actor", required=True)
    prepare.add_argument("--triggering-actor", required=True)
    prepare.add_argument("--runner-name", required=True)
    return parser


def main() -> int:
    args = _parser().parse_args()
    if args.command == "prepare":
        prepare_task(
            repository=args.repository,
            results=args.results,
            expected_sha=args.expected_sha,
            actual_ref=args.actual_ref,
            expected_ref=args.expected_ref,
            actor=args.actor,
            expected_actor=args.expected_actor,
            triggering_actor=args.triggering_actor,
            runner_name=args.runner_name,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
