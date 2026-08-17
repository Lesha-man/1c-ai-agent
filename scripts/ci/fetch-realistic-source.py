from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.realistic.pack import load_manifest, safe_relative_path
from tests.realistic.source_fetch import fetch_pinned_source


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch and sanitize the pinned realistic source archive."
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

    sanitization = _mapping(source.get("sanitization"), "source.sanitization")
    omitted = _paths(
        sanitization.get("omitted_source_paths"),
        "source.sanitization.omitted_source_paths",
    )
    blobs = _blob_map(
        sanitization.get("omitted_archive_blobs"),
        "source.sanitization.omitted_archive_blobs",
    )
    checkout = fetch_pinned_source(
        repository,
        revision,
        args.destination,
        source_subdir=safe_relative_path(source.get("source_subdir"), "source.source_subdir"),
        omitted_source_paths=omitted,
        omitted_archive_blobs=blobs,
    )
    print(
        json.dumps(
            {
                "repository": repository,
                "revision": revision,
                "checkout": str(checkout),
                "omitted_source_paths": list(omitted),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


def _mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError(f"{label} must be an object")
    return cast(dict[str, Any], value)


def _string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _paths(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{label} must be a non-empty array")
    return tuple(safe_relative_path(item, label) for item in value)


def _blob_map(value: object, label: str) -> dict[str, str]:
    mapping = _mapping(value, label)
    if not mapping:
        raise ValueError(f"{label} must not be empty")
    return {
        safe_relative_path(path, label): _string(sha, label)
        for path, sha in mapping.items()
    }


if __name__ == "__main__":
    raise SystemExit(main())
