from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.golden.pack import GoldenPackError, materialize_task, validate_pack


def _report_is_within_destination(report: Path, destination: Path) -> bool:
    resolved_destination = destination.expanduser().resolve()
    resolved_report = report.expanduser().resolve()
    return (
        resolved_report == resolved_destination or resolved_destination in resolved_report.parents
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate or materialize the Golden 1C pack.")
    parser.add_argument("--materialize", metavar="TASK_ID")
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    if (
        args.materialize is not None
        and args.destination is not None
        and args.report is not None
        and _report_is_within_destination(args.report, args.destination)
    ):
        parser.error("--report must be outside --destination for a materialized Golden task")

    try:
        if args.materialize is not None:
            if args.destination is None:
                parser.error("--destination is required with --materialize")
            result = materialize_task(args.materialize, args.destination)
        else:
            if args.destination is not None:
                parser.error("--destination requires --materialize")
            result = validate_pack()
    except GoldenPackError as exc:
        parser.exit(2, f"golden-pack: {exc}\n")

    payload = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.report is not None:
        args.report.write_text(payload, encoding="utf-8")
    print(payload, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
