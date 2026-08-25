from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_FULL_PROFILE = "full"
_WORKFLOW_PROFILE = "workflow-policy"

WORKFLOW_POLICY_NODE_IDS = (
    "tests/integration/test_onec_fixture.py::test_onec_fixture_round_trip",
    "tests/realistic/test_private_cf_createinfobase_regression.py::test_private_cf_summary_persistence_failure_executes_owned_cleanup",
)

_WORKFLOW_POLICY_PATHS = frozenset(
    {
        ".github/workflows/realistic-benchmark.yml",
        ".github/workflows/realistic-preflight.yml",
        "docs/REALISTIC_BENCHMARK.md",
        "tests/realistic/test_local_runner_policy.py",
        "tests/realistic/test_paid_workflow_bootstrap_regression.py",
        "tests/realistic/test_private_cf_workflow_policy.py",
        "tests/realistic/test_private_effective_workflow_policy.py",
        "tests/realistic/test_private_realistic_workflow_policy.py",
    }
)
_WORKFLOW_ENTRYPOINTS = frozenset(
    {
        ".github/workflows/realistic-benchmark.yml",
        ".github/workflows/realistic-preflight.yml",
    }
)
_POLICY_SELF_PATHS = frozenset(
    {
        ".github/workflows/onec-smoke.yml",
        "scripts/ci/onec_smoke_selection.py",
        "tests/test_onec_smoke_selection.py",
    }
)


@dataclass(frozen=True, slots=True)
class OneCSmokeSelection:
    profile: str
    node_ids: tuple[str, ...]
    measure_workflow_profile: bool
    workflow_policy_node_ids: tuple[str, ...] = WORKFLOW_POLICY_NODE_IDS


def select_onec_smoke_profile(
    event_name: str,
    changed_files: tuple[str, ...],
) -> OneCSmokeSelection:
    event = event_name.strip()
    files = _normalize_paths(changed_files)
    measure = event == "pull_request" and any(path in _POLICY_SELF_PATHS for path in files)

    if event != "pull_request" or not files:
        return OneCSmokeSelection(_FULL_PROFILE, (), measure)

    if (
        files.issubset(_WORKFLOW_POLICY_PATHS)
        and bool(files & _WORKFLOW_ENTRYPOINTS)
    ):
        return OneCSmokeSelection(
            _WORKFLOW_PROFILE,
            WORKFLOW_POLICY_NODE_IDS,
            False,
        )

    return OneCSmokeSelection(_FULL_PROFILE, (), measure)


def _normalize_paths(paths: tuple[str, ...]) -> frozenset[str]:
    result: set[str] = set()
    for raw in paths:
        if not isinstance(raw, str):
            raise TypeError("changed-file entries must be strings")
        path = raw.strip()
        if (
            path != raw
            or not path
            or path.startswith("/")
            or "\\" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))
        ):
            raise ValueError("changed-file path is not a normalized repository path")
        result.add(path)
    return frozenset(result)


def _read_changed_files(path: Path) -> tuple[str, ...]:
    payload: Any = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, list) or any(not isinstance(item, str) for item in payload):
        raise ValueError("changed-files JSON must be an array of strings")
    return tuple(payload)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Resolve the repository-owned real-1C smoke profile."
    )
    parser.add_argument("--event", required=True)
    parser.add_argument("--changed-files-json", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    return parser


def main() -> int:
    args = _parser().parse_args()
    selection = select_onec_smoke_profile(
        args.event,
        _read_changed_files(args.changed_files_json),
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(asdict(selection), ensure_ascii=True, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
