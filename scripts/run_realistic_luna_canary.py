from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from time import perf_counter
from typing import Any

CANARY_MODEL = "gpt-5.6-luna"
CANARY_REASONING_EFFORT = "low"
CANARY_TASK_SECONDS = 240.0
CANARY_MAX_MODEL_TURNS = 4
CANARY_MAX_INPUT_TOKENS = 1_000_000
CANARY_MAX_OUTPUT_TOKENS = 64_000
CANARY_INPUT_ALLOWANCE_PER_CALL = 250_000
CANARY_OUTPUT_ALLOWANCE_PER_CALL = 16_000

ROOT = Path(__file__).resolve().parents[1]
_SOURCE_PROFILE_ENV = "ONEC_REALISTIC_SOURCE_PROFILE"
_SOURCE_CF_SHA256_ENV = "ONEC_REALISTIC_CF_SHA256"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run one deliberately simple owner-CF task through the production runtime "
            "with GPT-5.6 Luna. This is a diagnostic canary, not realistic acceptance."
        )
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source-checkout", type=Path, required=True)
    parser.add_argument("--baseline-infobase", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--product-commit", required=True)
    return parser


def _attest_product_commit(expected_commit: str) -> str:
    expected = expected_commit.strip().casefold()
    if len(expected) != 40 or any(char not in "0123456789abcdef" for char in expected):
        raise SystemExit("product commit must be a full lowercase Git SHA")
    try:
        observed = subprocess.check_output(
            ("git", "rev-parse", "HEAD"),
            cwd=ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip().casefold()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit("cannot attest Luna canary checkout SHA") from exc
    if observed != expected:
        raise SystemExit("Luna canary checkout differs from requested product commit")
    return expected


def _trusted_source_identity() -> tuple[str, str]:
    profile = os.environ.get(_SOURCE_PROFILE_ENV, "").strip()
    cf_sha256 = os.environ.get(_SOURCE_CF_SHA256_ENV, "").strip().casefold()
    if profile != "owner-real-cf":
        raise SystemExit("trusted realistic source profile is unavailable")
    if len(cf_sha256) != 64 or any(char not in "0123456789abcdef" for char in cf_sha256):
        raise SystemExit("trusted realistic CF SHA-256 is unavailable")
    return profile, cf_sha256


def _simplify_task(task: dict[str, Any]) -> dict[str, Any]:
    if task.get("family") != "localized-bug":
        raise ValueError("Luna canary requires the deterministic localized-bug seed")
    target = task.get("target_path")
    mutation = task.get("mutation")
    if not isinstance(target, str) or not target:
        raise ValueError("Luna canary target path is unavailable")
    if not isinstance(mutation, dict) or "[BenchmarkBroken]" not in str(mutation.get("after", "")):
        raise ValueError("Luna canary seed does not contain the expected marker")
    result = dict(task)
    result.update(
        {
            "task_id": "rt-canary-luna",
            "family": "luna-canary",
            "request": (
                f"Исправьте только файл `{target}`. В единственной повреждённой "
                "пользовательской строке удалите служебный суффикс `[BenchmarkBroken]`. "
                "Исходный текст до суффикса сохраните без изменений. Никаких других "
                "файлов или строк не меняйте."
            ),
            "allowed_paths": [target],
            "budget": {
                "max_attempts": 1,
                "max_seconds": CANARY_TASK_SECONDS,
            },
        }
    )
    return result


def _phase_started(name: str) -> float:
    print(f"Luna canary phase: phase={name} state=started", flush=True)
    return perf_counter()


def _phase_completed(name: str, started: float) -> None:
    elapsed = max(0.0, perf_counter() - started)
    print(
        f"Luna canary phase: phase={name} state=completed elapsed_seconds={elapsed:.3f}",
        flush=True,
    )


def _wrap_async_method(owner: Any, attribute: str, phase: str) -> None:
    original = getattr(owner, attribute)

    async def observed(*args: Any, **kwargs: Any) -> Any:
        started = _phase_started(phase)
        try:
            return await original(*args, **kwargs)
        finally:
            _phase_completed(phase, started)

    setattr(owner, attribute, observed)


def _instrument_session(session: Any) -> None:
    _wrap_async_method(session, "ensure_environment", "runtime-ensure-environment")
    _wrap_async_method(session, "run", "runtime-session")
    _wrap_async_method(session.runner, "preflight_resume", "runtime-preflight")
    _wrap_async_method(session.runner, "_prepare_resume", "runtime-resume-preparation")
    discovery = getattr(session.runner, "_discovery")
    planner = getattr(session.runner, "_planner")
    _wrap_async_method(discovery, "discover", "discovery")
    _wrap_async_method(planner, "plan", "planner")
    model = getattr(planner, "_model", None)
    if model is not None and hasattr(model, "invoke"):
        _wrap_async_method(model, "invoke", "model-invoke")


async def _run(args: argparse.Namespace) -> int:
    sys.dont_write_bytecode = True

    from integrations.local_runtime_config import load_local_runtime_config
    from integrations.onec_cli import ConfigurationCheckProfile
    from tests.golden.paid_budget import PaidModelBudget
    from tests.realistic import runner as realistic_runner
    from tests.realistic.private_tasks import (
        _localized_bug_candidate,
        _read_source_text,
        prepare_source,
    )

    commit = _attest_product_commit(args.product_commit)
    profile, cf_sha256 = _trusted_source_identity()
    config = load_local_runtime_config(args.config)
    config = replace(
        config,
        provider="openai",
        model=CANARY_MODEL,
        api_key_env="OPENAI_API_KEY",
        reasoning_effort=CANARY_REASONING_EFFORT,
        source_origin=f"private-profile:{profile}",
        source_revision=cf_sha256,
        configuration_check_profile=ConfigurationCheckProfile.SERVER,
        max_attempts=1,
        model_timeout_seconds=min(config.model_timeout_seconds, 90.0),
        operation_timeout_seconds=min(config.operation_timeout_seconds, 180.0),
        max_cycles=1,
    )

    started = _phase_started("source-index")
    source = prepare_source(args.source_checkout)
    _phase_completed("source-index", started)

    started = _phase_started("canary-task-derivation")
    localized: dict[str, Any] | None = None
    for entry in source.modules:
        try:
            text = _read_source_text(entry.path)
        except (OSError, UnicodeError):
            continue
        if not text.strip():
            continue
        candidate = _localized_bug_candidate(entry.relative, text)
        if candidate is not None:
            localized = candidate
            break
    _phase_completed("canary-task-derivation", started)
    if localized is None:
        raise SystemExit("realistic source does not expose the Luna canary seed")
    canary_task = _simplify_task(localized)

    original_derive_tasks = realistic_runner.derive_tasks
    original_create_session = realistic_runner.create_new_local_session
    original_materialize = realistic_runner.materialize_seeded_task
    original_prepare_environment = realistic_runner._prepare_task_environment

    def derive_one_task(_source: Any) -> tuple[dict[str, Any], ...]:
        return (canary_task,)

    def create_observed_session(*create_args: Any, **create_kwargs: Any) -> Any:
        started = _phase_started("session-construction")
        try:
            session = original_create_session(*create_args, **create_kwargs)
        finally:
            _phase_completed("session-construction", started)
        _instrument_session(session)
        return session

    def materialize_observed(*materialize_args: Any, **materialize_kwargs: Any) -> str:
        started = _phase_started("source-materialization")
        try:
            return original_materialize(*materialize_args, **materialize_kwargs)
        finally:
            _phase_completed("source-materialization", started)

    async def prepare_observed(*prepare_args: Any, **prepare_kwargs: Any) -> None:
        started = _phase_started("task-environment-preparation")
        try:
            await original_prepare_environment(*prepare_args, **prepare_kwargs)
        finally:
            _phase_completed("task-environment-preparation", started)

    setattr(realistic_runner, "derive_tasks", derive_one_task)
    setattr(realistic_runner, "create_new_local_session", create_observed_session)
    setattr(realistic_runner, "materialize_seeded_task", materialize_observed)
    setattr(realistic_runner, "_prepare_task_environment", prepare_observed)
    try:
        result = await realistic_runner.run_realistic_benchmark(
            config,
            args.source_checkout,
            args.baseline_infobase,
            args.output,
            paid_budget=PaidModelBudget(
                max_model_turns=CANARY_MAX_MODEL_TURNS,
                max_input_tokens=CANARY_MAX_INPUT_TOKENS,
                max_output_tokens=CANARY_MAX_OUTPUT_TOKENS,
                input_token_allowance_per_call=CANARY_INPUT_ALLOWANCE_PER_CALL,
                output_token_allowance_per_call=CANARY_OUTPUT_ALLOWANCE_PER_CALL,
            ),
            product_commit=commit,
            source_profile=profile,
            source_cf_sha256=cf_sha256,
        )
    finally:
        setattr(realistic_runner, "derive_tasks", original_derive_tasks)
        setattr(realistic_runner, "create_new_local_session", original_create_session)
        setattr(realistic_runner, "materialize_seeded_task", original_materialize)
        setattr(realistic_runner, "_prepare_task_environment", original_prepare_environment)

    if len(result.report.tasks) != 1:
        raise SystemExit("Luna canary did not produce exactly one task record")
    record = result.report.tasks[0]
    budget = result.report.controls.get("paid_budget")
    dispatched_calls = (
        int(budget.get("dispatched_calls", 0)) if isinstance(budget, dict) else 0
    )
    print(
        "Luna canary result: "
        f"outcome={record.base.outcome} "
        f"category={record.base.failure_category} "
        f"attempts={record.base.attempts} "
        f"planner_turns={record.base.planner_model_turns} "
        f"model_turns={record.base.model_turns} "
        f"context_bytes={record.discovery.context_bytes} "
        f"model_calls={dispatched_calls} "
        f"wall_seconds={record.base.wall_seconds:.3f}",
        flush=True,
    )
    succeeded = record.base.verified_pass and record.base.attempts == 1 and dispatched_calls > 0
    return 0 if succeeded else 1


def main() -> int:
    return asyncio.run(_run(_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
