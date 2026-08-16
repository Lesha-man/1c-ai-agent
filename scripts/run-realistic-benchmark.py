from __future__ import annotations

import argparse
import asyncio
import os
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from integrations.local_runtime_config import LocalRuntimeConfig, load_local_runtime_config
from tests.golden.benchmark.provenance import attest_product_checkout
from tests.golden.paid_budget import PaidModelBudget
from tests.realistic.pack import load_manifest, validate_pack
from tests.realistic.runner import run_realistic_benchmark

ROOT = Path(__file__).resolve().parents[1]
_TRUSTED_PRODUCT_SHA_ENV = "ONEC_REALISTIC_TRUSTED_PRODUCT_SHA"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run the separate post-Alpha realistic benchmark against the exact pinned "
            "sanitized 1C source checkout. This performs paid model calls and real local 1C work."
        )
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source-checkout", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--product-commit", required=True)
    parser.add_argument("--max-model-turns", type=int, required=True)
    parser.add_argument("--max-paid-input-tokens", type=int, required=True)
    parser.add_argument("--max-paid-output-tokens", type=int, required=True)
    parser.add_argument("--input-token-allowance-per-call", type=int, required=True)
    parser.add_argument("--output-token-allowance-per-call", type=int, required=True)
    parser.add_argument("--confirm-paid-live-run", action="store_true")
    return parser


def _budget(args: argparse.Namespace) -> PaidModelBudget:
    return PaidModelBudget(
        max_model_turns=args.max_model_turns,
        max_input_tokens=args.max_paid_input_tokens,
        max_output_tokens=args.max_paid_output_tokens,
        input_token_allowance_per_call=args.input_token_allowance_per_call,
        output_token_allowance_per_call=args.output_token_allowance_per_call,
    )


def _bind_pinned_source_identity(config: LocalRuntimeConfig) -> LocalRuntimeConfig:
    validate_pack()
    source = cast(dict[str, Any], load_manifest()["source"])
    repository = cast(str, source["repository"])
    revision = cast(str, source["revision"])
    return replace(
        config,
        source_origin=f"github:{repository}",
        source_revision=revision,
    )


def _attest_product_commit(expected_commit: str) -> str:
    expected = expected_commit.strip().casefold()
    if len(expected) != 40 or any(char not in "0123456789abcdef" for char in expected):
        raise SystemExit("product commit must be a full lowercase Git SHA")
    if (ROOT / ".git").exists() and shutil.which("git") is not None:
        return attest_product_checkout(ROOT, expected_commit=expected)
    trusted = os.environ.get(_TRUSTED_PRODUCT_SHA_ENV, "").strip().casefold()
    if trusted != expected:
        raise SystemExit(
            "cannot attest Product Alpha checkout without Git; use the protected workflow "
            "that supplies the trusted checkout SHA"
        )
    return expected


async def _run(args: argparse.Namespace) -> int:
    if not args.confirm_paid_live_run:
        raise SystemExit("refusing realistic live benchmark without --confirm-paid-live-run")
    commit = _attest_product_commit(args.product_commit)
    config = _bind_pinned_source_identity(load_local_runtime_config(args.config))
    result = await run_realistic_benchmark(
        config,
        args.source_checkout,
        args.output,
        paid_budget=_budget(args),
        product_commit=commit,
    )
    print(result.text_report.read_text(encoding="utf-8"), end="")
    print(f"Machine report: {result.json_report}")
    return 0 if result.report.harness_passed else 1


def main() -> int:
    return asyncio.run(_run(_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
