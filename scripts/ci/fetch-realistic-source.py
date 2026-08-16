from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.realistic.pack import load_manifest
from tests.realistic.source_fetch import fetch_pinned_source


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch the pinned realistic source with Unicode-safe ZIP extraction."
    )
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--expected-repository", required=True)
    parser.add_argument("--expected-revision", required=True)
    return parser


def main() -> int:
    args = _parser().parse_args()
    source = _mapping(load_manifest().get("source"), "source")
    repository = _string(source.get("repository"), "source.repository")
    revision = _string(source.get("revision"), "source.revision")
    if repository != args.expected_repository:
        raise ValueError("workflow source repository disagrees with realistic manifest")
    if revision != args.expected_revision:
        raise ValueError("workflow source revision disagrees with realistic manifest")

    checkout = fetch_pinned_source(repository, revision, args.destination)
    print(
        json.dumps(
            {"repository": repository, "revision": revision, "checkout": str(checkout)},
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


def _mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return cast(dict[str, Any], value)


def _string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty string")
    return value


if __name__ == "__main__":
    raise SystemExit(main())
