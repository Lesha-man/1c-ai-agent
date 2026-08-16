from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from integrations.local_runtime_config import load_local_runtime_config
from tests.golden.benchmark.provenance import attest_product_checkout
from tests.golden.paid_budget import PaidModelBudget
from tests.golden.paid_runner import (
    BenchmarkRunMode,
    BenchmarkSelection,
    benchmark_execution_succeeded,
    run_budgeted_product_alpha_benchmark,
)

ROOT = Path(__file__).resolve().parents[1]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run an explicitly selected paid/networked Product Alpha Golden benchmark "
            "against fresh disposable 1C TEST infobases. Ordinary PR CI never runs this."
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
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--task", help="run exactly one eligible Golden task")
    selection.add_argument(
        "--regression-task",
        action="append",
        help="run an explicit small regression subset; repeat for each task (maximum four)",
    )
    selection.add_argument(
        "--full-pack",
        action="store_true",
        help="explicitly authorize the complete release benchmark task set",
    )
    parser.add_argument("--max-model-turns", type=int, required=True)
    parser.add_argument("--max-paid-input-tokens", type=int, required=True)
    parser.add_argument("--max-paid-output-tokens", type=int, required=True)
    parser.add_argument("--input-token-allowance-per-call", type=int, required=True)
    parser.add_argument("--output-token-allowance-per-call", type=int, required=True)
    parser.add_argument(
        "--confirm-paid-live-run",
        action="store_true",
        help="confirm that real model/network calls and real local 1C execution are intended",
    )
    return parser


def _selection(args: argparse.Namespace) -> BenchmarkSelection:
    if args.task is not None:
        return BenchmarkSelection(BenchmarkRunMode.TARGETED, (args.task,))
    if args.regression_task is not None:
        return BenchmarkSelection(
            BenchmarkRunMode.REGRESSION_SUBSET,
            tuple(args.regression_task),
        )
    if args.full_pack:
        return BenchmarkSelection(BenchmarkRunMode.FULL_PACK)
    raise AssertionError("argparse selection group did not resolve a run mode")


def _budget(args: argparse.Namespace) -> PaidModelBudget:
    return PaidModelBudget(
        max_model_turns=args.max_model_turns,
        max_input_tokens=args.max_paid_input_tokens,
        max_output_tokens=args.max_paid_output_tokens,
        input_token_allowance_per_call=args.input_token_allowance_per_call,
        output_token_allowance_per_call=args.output_token_allowance_per_call,
    )


async def _run(args: argparse.Namespace) -> int:
    if not args.confirm_paid_live_run:
        raise SystemExit("refusing live benchmark without --confirm-paid-live-run")
    selection = _selection(args)
    budget = _budget(args)
    print(
        "Effective paid benchmark budget: "
        f"mode={selection.mode.value}, "
        f"turns={budget.max_model_turns}, "
        f"input={budget.max_input_tokens}, "
        f"output={budget.max_output_tokens}, "
        f"input-per-call={budget.input_token_allowance_per_call}, "
        f"output-per-call={budget.output_token_allowance_per_call}"
    )
    product_commit = attest_product_checkout(ROOT, expected_commit=args.product_commit)
    config = load_local_runtime_config(args.config)
    result = await run_budgeted_product_alpha_benchmark(
        config,
        args.output,
        selection=selection,
        paid_budget=budget,
        product_commit=product_commit,
    )
    print(result.text_report.read_text(encoding="utf-8"), end="")
    print(f"Machine report: {result.json_report}")
    return 0 if benchmark_execution_succeeded(result.report) else 1


def main() -> int:
    return asyncio.run(_run(_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
