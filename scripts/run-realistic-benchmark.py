from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from integrations.local_runtime_config import LocalRuntimeConfig
    from tests.golden.paid_budget import PaidModelBudget

ROOT = Path(__file__).resolve().parents[1]
_TRUSTED_PRODUCT_SHA_ENV = "ONEC_REALISTIC_TRUSTED_PRODUCT_SHA"
_SOURCE_PROFILE_ENV = "ONEC_REALISTIC_SOURCE_PROFILE"
_SOURCE_CF_SHA256_ENV = "ONEC_REALISTIC_CF_SHA256"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run the separate post-Alpha realistic benchmark against a trusted runner-local "
            "private 1C source prepared by the protected main workflow."
        )
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source-checkout", type=Path, required=True)
    parser.add_argument("--baseline-infobase", type=Path)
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
    from tests.golden.paid_budget import PaidModelBudget

    return PaidModelBudget(
        max_model_turns=args.max_model_turns,
        max_input_tokens=args.max_paid_input_tokens,
        max_output_tokens=args.max_paid_output_tokens,
        input_token_allowance_per_call=args.input_token_allowance_per_call,
        output_token_allowance_per_call=args.output_token_allowance_per_call,
    )


def _trusted_source_identity() -> tuple[str, str]:
    profile = os.environ.get(_SOURCE_PROFILE_ENV, "").strip()
    cf_sha256 = os.environ.get(_SOURCE_CF_SHA256_ENV, "").strip().casefold()
    if profile != "owner-real-cf":
        raise SystemExit("trusted realistic source profile is unavailable")
    if len(cf_sha256) != 64 or any(char not in "0123456789abcdef" for char in cf_sha256):
        raise SystemExit("trusted realistic CF SHA-256 is unavailable")
    return profile, cf_sha256


def _bind_source_identity(
    config: LocalRuntimeConfig,
    profile: str,
    cf_sha256: str,
) -> LocalRuntimeConfig:
    from integrations.onec_cli import ConfigurationCheckProfile

    return replace(
        config,
        source_origin=f"private-profile:{profile}",
        source_revision=cf_sha256,
        configuration_check_profile=ConfigurationCheckProfile.SERVER,
    )


def _attest_product_commit(expected_commit: str) -> str:
    from tests.golden.benchmark.provenance import attest_product_checkout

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
    # The checkout provenance gate rejects ignored importable artifacts, including .pyc.
    # Disable bytecode before the first runtime import from this repository so the
    # benchmark process cannot invalidate its own clean-checkout attestation.
    sys.dont_write_bytecode = True

    from integrations.local_runtime_config import load_local_runtime_config
    from tests.realistic.shared_source_runner import run_realistic_benchmark
    from tests.realistic.source_search_warmup import warm_realistic_source_search

    if not args.confirm_paid_live_run:
        raise SystemExit("refusing realistic live benchmark without --confirm-paid-live-run")
    commit = _attest_product_commit(args.product_commit)
    profile, cf_sha256 = _trusted_source_identity()
    config = _bind_source_identity(
        load_local_runtime_config(args.config),
        profile,
        cf_sha256,
    )
    baseline = args.baseline_infobase or (args.source_checkout.parent / "infobase")

    # Build/reuse the exact production files_search cache before the first scored
    # task. Seed mutations still force the normal incremental refresh inside the
    # production IndexedSourceMcpTransport, but the first planner-facing search no
    # longer pays the cold full-source SQLite/FTS construction cost.
    await warm_realistic_source_search(args.source_checkout, cf_sha256)

    result = await run_realistic_benchmark(
        config,
        args.source_checkout,
        baseline,
        args.output,
        paid_budget=_budget(args),
        product_commit=commit,
        source_profile=profile,
        source_cf_sha256=cf_sha256,
    )
    print(result.text_report.read_text(encoding="utf-8"), end="")
    print(f"Machine report: {result.json_report}")
    return 0 if result.report.harness_passed else 1


def main() -> int:
    return asyncio.run(_run(_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
