from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from integrations.local_runtime_config import load_local_runtime_config
from tests.golden.benchmark.provenance import attest_product_checkout
from tests.golden.live_runner import run_product_alpha_benchmark

ROOT = Path(__file__).resolve().parents[1]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run the paid/networked Product Alpha Golden benchmark against fresh disposable "
            "1C TEST infobases. This command is intentionally opt-in and is never run by "
            "ordinary PR CI."
        )
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--product-commit",
        help=(
            "optional expected 40-character HEAD SHA; the run fails if it does not match "
            "the clean checkout with no non-ignored untracked paths"
        ),
    )
    parser.add_argument(
        "--confirm-paid-live-run",
        action="store_true",
        help="confirm that real model/network calls and real local 1C execution are intended",
    )
    return parser


async def _run(args: argparse.Namespace) -> int:
    if not args.confirm_paid_live_run:
        raise SystemExit("refusing live benchmark without --confirm-paid-live-run")
    product_commit = attest_product_checkout(ROOT, expected_commit=args.product_commit)
    config = load_local_runtime_config(args.config)
    result = await run_product_alpha_benchmark(
        config,
        args.output,
        product_commit=product_commit,
    )
    print(result.text_report.read_text(encoding="utf-8"), end="")
    print(f"Machine report: {result.json_report}")
    return 0 if result.report.passed else 1


def main() -> int:
    return asyncio.run(_run(_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
