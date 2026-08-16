from __future__ import annotations

import argparse
import json
from pathlib import Path

from tests.realistic.pack import validate_pack, validate_source_checkout


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate the separate post-Alpha realistic 1C benchmark manifest/source."
    )
    parser.add_argument(
        "--source-checkout",
        type=Path,
        help="optional checkout of the exact pinned upstream source repository",
    )
    return parser


def main() -> int:
    args = _parser().parse_args()
    report = validate_pack()
    if args.source_checkout is not None:
        source_root = validate_source_checkout(args.source_checkout)
        report = {**report, "source_root": str(source_root)}
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
