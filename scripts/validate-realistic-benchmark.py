from __future__ import annotations

import argparse
import json
from pathlib import Path

from tests.realistic.pack import validate_pack
from tests.realistic.provenance import attest_source_checkout, validate_sanitization_manifest


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate the separate post-Alpha realistic 1C benchmark manifest/source."
    )
    parser.add_argument(
        "--source-checkout",
        type=Path,
        help="optional fetched and attested sanitized realistic source checkout",
    )
    return parser


def main() -> int:
    args = _parser().parse_args()
    report = validate_pack()
    validate_sanitization_manifest()
    if args.source_checkout is not None:
        source_root = attest_source_checkout(args.source_checkout)
        report = {**report, "source_root": str(source_root)}
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
