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
    if set(sanitization) != {
        "replacement_payload",
        "replaced_source_blobs",
        "text_replacements",
        "reason",
    }:
        raise ValueError("source.sanitization has unexpected keys")
    _string(sanitization.get("reason"), "source.sanitization.reason")
    payload = _string(
        sanitization.get("replacement_payload"),
        "source.sanitization.replacement_payload",
    ).encode("utf-8")
    replacements = _replacement_map(
        sanitization.get("replaced_source_blobs"),
        "source.sanitization.replaced_source_blobs",
    )
    text_replacements = _text_replacement_map(
        sanitization.get("text_replacements"),
        "source.sanitization.text_replacements",
    )
    checkout = fetch_pinned_source(
        repository,
        revision,
        args.destination,
        source_subdir=safe_relative_path(source.get("source_subdir"), "source.source_subdir"),
        replaced_source_blobs=replacements,
        replacement_payload=payload,
        text_replacements=text_replacements,
    )
    print(
        json.dumps(
            {
                "repository": repository,
                "revision": revision,
                "checkout": str(checkout),
                "replaced_source_blobs": sorted(replacements),
                "text_replacements": sorted(text_replacements),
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


def _replacement_map(value: object, label: str) -> dict[str, tuple[str, str]]:
    mapping = _mapping(value, label)
    if not mapping:
        raise ValueError(f"{label} must not be empty")
    replacements: dict[str, tuple[str, str]] = {}
    for raw_path, raw_spec in mapping.items():
        path = safe_relative_path(raw_path, label)
        spec = _mapping(raw_spec, f"{label}[{path}]")
        if set(spec) != {"upstream_blob", "replacement_blob"}:
            raise ValueError(f"{label}[{path}] has unexpected keys")
        replacements[path] = (
            _string(spec.get("upstream_blob"), f"{label}[{path}].upstream_blob"),
            _string(spec.get("replacement_blob"), f"{label}[{path}].replacement_blob"),
        )
    return replacements


def _text_replacement_map(value: object, label: str) -> dict[str, tuple[str, str, str]]:
    mapping = _mapping(value, label)
    if not mapping:
        raise ValueError(f"{label} must not be empty")
    replacements: dict[str, tuple[str, str, str]] = {}
    for raw_path, raw_spec in mapping.items():
        path = safe_relative_path(raw_path, label)
        spec = _mapping(raw_spec, f"{label}[{path}]")
        if set(spec) != {"upstream_blob", "before", "after"}:
            raise ValueError(f"{label}[{path}] has unexpected keys")
        replacements[path] = (
            _string(spec.get("upstream_blob"), f"{label}[{path}].upstream_blob"),
            _string(spec.get("before"), f"{label}[{path}].before"),
            _string(spec.get("after"), f"{label}[{path}].after"),
        )
    return replacements


if __name__ == "__main__":
    raise SystemExit(main())
