from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.realistic.pack import load_manifest
from tests.realistic.provenance import attest_source_checkout


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify the pinned realistic source content without requiring a Git executable."
    )
    parser.add_argument("--source-checkout", type=Path, required=True)
    return parser


def main() -> int:
    args = _parser().parse_args()
    source_root = attest_source_checkout(args.source_checkout)
    source = load_manifest()["source"]
    sanitization = source.get("sanitization", {})
    replaced = sanitization.get("replaced_source_blobs", {})
    print(
        json.dumps(
            {
                "source_root": str(source_root),
                "revision": source["revision"],
                "source_tree": source["source_tree"],
                "license_blob": source["license_blob"],
                "replaced_source_blobs": sorted(replaced),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
