from __future__ import annotations

import argparse
import asyncio
import os
import re
import shutil
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

CANARY_MODEL = "gpt-5.6-luna"
CANARY_REASONING_EFFORT = "low"
CANARY_TASK_SECONDS = 600.0
CANARY_MAX_MODEL_TURNS = 4
CANARY_MAX_INPUT_TOKENS = 1_000_000
CANARY_MAX_OUTPUT_TOKENS = 64_000
CANARY_INPUT_ALLOWANCE_PER_CALL = 250_000
CANARY_OUTPUT_ALLOWANCE_PER_CALL = 16_000
CANARY_MARKER = "BenchmarkLunaBroken"
CANARY_TASK_ID = "realistic-luna-localized-canary"

ROOT = Path(__file__).resolve().parents[1]
_SOURCE_PROFILE_ENV = "ONEC_REALISTIC_SOURCE_PROFILE"
_SOURCE_CF_SHA256_ENV = "ONEC_REALISTIC_CF_SHA256"
_GIT_SHA = re.compile(r"^[0-9a-f]{40}$")
_CATALOG_ROOT = re.compile(r"^Catalogs/(?P<name>[^/]+)\.xml$")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run one bounded easy code-repair task through the same realistic owner-CF "
            "preparation/runtime path used by the Terra benchmark, but with GPT-5.6 Luna."
        )
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source-checkout", type=Path, required=True)
    parser.add_argument("--baseline-infobase", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--product-commit", required=True)
    return parser


def _attest_product_commit(expected_commit: str) -> str:
    from tests.golden.benchmark.provenance import attest_product_checkout

    expected = expected_commit.strip().casefold()
    if _GIT_SHA.fullmatch(expected) is None:
        raise SystemExit("product commit must be a full lowercase Git SHA")
    if (ROOT / ".git").exists() and shutil.which("git") is not None:
        return attest_product_checkout(ROOT, expected_commit=expected)
    raise SystemExit("cannot attest Luna canary product checkout")


def _trusted_source_identity() -> tuple[str, str]:
    profile = os.environ.get(_SOURCE_PROFILE_ENV, "").strip()
    cf_sha256 = os.environ.get(_SOURCE_CF_SHA256_ENV, "").strip().casefold()
    if profile != "owner-real-cf":
        raise SystemExit("trusted realistic source profile is unavailable")
    if len(cf_sha256) != 64 or any(char not in "0123456789abcdef" for char in cf_sha256):
        raise SystemExit("trusted realistic CF SHA-256 is unavailable")
    return profile, cf_sha256


def _provider_result_is_confirmed(result: Any) -> bool:
    if getattr(result, "failure", None) is not None:
        return False
    request_id = getattr(result, "provider_request_id", None)
    usage = getattr(result, "usage", None)
    if not isinstance(request_id, str) or not request_id.strip() or usage is None:
        return False
    values = (
        getattr(usage, "input_tokens", None),
        getattr(usage, "output_tokens", None),
        getattr(usage, "total_tokens", None),
    )
    return all(
        isinstance(value, int) and not isinstance(value, bool) and value > 0 for value in values
    )


def _catalog_complexity(source: Any, name: str) -> tuple[bool, int, int]:
    files = getattr(source, "files", ())
    root = f"Catalogs/{name}.xml"
    folder = f"Catalogs/{name}/"
    selected = tuple(
        entry for entry in files if entry.relative == root or entry.relative.startswith(folder)
    )
    has_managed_forms = any(entry.relative.startswith(f"{folder}Forms/") for entry in selected)
    return (
        has_managed_forms,
        len(selected),
        sum(int(getattr(entry, "size", 0)) for entry in selected),
    )


def _select_catalog(source: Any) -> tuple[str, str]:
    """Keep the old simple-Catalog selector only for the unpaid native dump probe."""

    candidates: list[tuple[int, int, str, str, str]] = []
    for entry in source.metadata:
        match = _CATALOG_ROOT.fullmatch(entry.relative)
        if match is None:
            continue
        try:
            text = entry.path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            continue
        if "BenchmarkCanary".casefold() in text.casefold():
            continue
        name = match.group("name")
        has_managed_forms, file_count, total_size = _catalog_complexity(source, name)
        if has_managed_forms:
            continue
        candidates.append((file_count, total_size, name.casefold(), name, entry.relative))
    if candidates:
        _, _, _, name, path = min(candidates)
        return name, path
    raise ValueError("owner CF does not expose a simple form-free Catalog target")


def _enable_canary_response_storage(session: Any) -> None:
    from tests.realistic import shared_source_runner as shared

    enabled = 0
    for model in shared._provider_models(session):
        provenance_method = getattr(model, "provenance", None)
        provenance = provenance_method() if callable(provenance_method) else None
        if getattr(provenance, "provider", None) != "openai-responses":
            raise RuntimeError("Luna canary response storage requires OpenAI Responses")
        settings = getattr(model, "_settings", None)
        if settings is None or not hasattr(settings, "store"):
            raise RuntimeError("Luna canary model does not expose response storage policy")
        model._settings = replace(settings, store=True)
        enabled += 1
    if enabled < 1:
        raise RuntimeError("Luna canary did not expose an OpenAI Responses model")
    print("Luna provider storage: store=true", flush=True)


def _instrument_canary_runtime(
    session: Any,
    task_id: str,
    *,
    provider_counters: dict[str, int],
    discovery_counters: dict[str, int],
    base_instrument: Any,
) -> None:
    from tests.realistic import shared_source_runner as shared

    _enable_canary_response_storage(session)

    discovery_tools = session.runner._discovery._tools
    original_search = discovery_tools.search_code

    async def observed_search(*args: Any, **kwargs: Any) -> Any:
        discovery_counters["search_code"] = discovery_counters.get("search_code", 0) + 1
        return await original_search(*args, **kwargs)

    discovery_tools.search_code = observed_search

    for effective in shared._provider_models(session):
        original_invoke = effective.invoke

        async def observed_provider(
            *args: Any,
            _original: Any = original_invoke,
            **kwargs: Any,
        ) -> Any:
            result = await _original(*args, **kwargs)
            provider_counters["calls"] = provider_counters.get("calls", 0) + 1
            if _provider_result_is_confirmed(result):
                provider_counters["confirmed"] = provider_counters.get("confirmed", 0) + 1
            return result

        effective.invoke = observed_provider

    base_instrument(session, task_id)


def _select_luna_task(tasks: tuple[dict[str, Any], ...]) -> dict[str, Any]:
    marker = f"[{CANARY_MARKER}]"
    selected = next(
        (task for task in tasks if str(task.get("family", "")) == "localized-bug"),
        None,
    )
    if selected is None:
        raise RuntimeError("Terra realistic task pack does not expose localized-bug for Luna")

    task = deepcopy(selected)
    mutation = cast(dict[str, str], task["mutation"])
    seeded = mutation["after"].replace("[BenchmarkBroken]", marker, 1)
    if seeded == mutation["after"]:
        raise RuntimeError("localized realistic task does not expose the benchmark marker")
    mutation["after"] = seeded
    task["task_id"] = CANARY_TASK_ID
    task["request"] = (
        "В одном локализованном пользовательском тексте появился служебный "
        f"суффикс `[{CANARY_MARKER}]`. Уберите только этот суффикс и сохраните "
        "исходный текст и поведение модуля."
    )
    task["budget"] = {"max_attempts": 1, "max_seconds": CANARY_TASK_SECONDS}
    print(
        f"Luna canary task: source=terra-task-pack family=localized-bug marker={CANARY_MARKER}",
        flush=True,
    )
    return task


async def _run(args: argparse.Namespace) -> int:
    sys.dont_write_bytecode = True

    from agent.change_policy import ChangeMode
    from integrations.local_runtime_config import load_local_runtime_config
    from integrations.onec_cli import ConfigurationCheckProfile
    from tests.golden.live_runner import _require_product_platform
    from tests.golden.paid_budget import PaidBudgetLedger, PaidModelBudget
    from tests.golden.protection import snapshot_protected_repository
    from tests.realistic import shared_source_runner as shared
    from tests.realistic.private_tasks import (
        compare_snapshot,
        derive_tasks,
        prepare_source,
        snapshot_tree,
    )
    from tests.realistic.source_search_warmup import warm_realistic_source_search

    commit = _attest_product_commit(args.product_commit)
    profile, cf_sha256 = _trusted_source_identity()

    # This is intentionally the same expensive pre-model path as Terra. Luna is the
    # cheaper trailblazer: if owner-CF indexing/task derivation regresses, this canary
    # must fail before we spend a Terra call.
    await warm_realistic_source_search(args.source_checkout, cf_sha256)

    started = shared._phase_started("benchmark", "source-index")
    source = prepare_source(args.source_checkout)
    shared._phase_completed("benchmark", "source-index", started)

    started = shared._phase_started("benchmark", "derive-tasks")
    terra_tasks = derive_tasks(source)
    shared._phase_completed("benchmark", "derive-tasks", started)
    task = _select_luna_task(terra_tasks)
    content_paths = tuple(str(item["target_path"]) for item in terra_tasks)

    started = shared._phase_started("benchmark", "pristine-snapshot")
    pristine = snapshot_tree(source, content_paths=content_paths)
    shared._phase_completed("benchmark", "pristine-snapshot", started)

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    base = load_local_runtime_config(args.config)
    _require_product_platform(base, "8.3.27")
    config = replace(
        base,
        workspace_root=source.root,
        task_root=output / "runtime-root",
        provider="openai",
        model=CANARY_MODEL,
        api_key_env="OPENAI_API_KEY",
        reasoning_effort=CANARY_REASONING_EFFORT,
        model_profiles=(),
        source_origin=f"private-profile:{profile}",
        source_revision=cf_sha256,
        configuration_check_profile=ConfigurationCheckProfile.SERVER,
        max_attempts=1,
        max_cycles=1,
        change_mode=ChangeMode.DIRECT,
        allow_direct_fallback=False,
    )

    protected = (
        snapshot_protected_repository(),
        snapshot_protected_repository(
            paths=(
                "agent/",
                "tools/",
                "integrations/",
                "tests/realistic/",
                "scripts/run-realistic-benchmark.py",
                "scripts/run_realistic_luna_canary.py",
            )
        ),
    )
    ledger = PaidBudgetLedger(
        PaidModelBudget(
            CANARY_MAX_MODEL_TURNS,
            CANARY_MAX_INPUT_TOKENS,
            CANARY_MAX_OUTPUT_TOKENS,
            CANARY_INPUT_ALLOWANCE_PER_CALL,
            CANARY_OUTPUT_ALLOWANCE_PER_CALL,
        )
    )
    provider_counters: dict[str, int] = {}
    discovery_counters: dict[str, int] = {}
    original_instrument = shared._instrument_runtime

    def instrument(session: Any, task_id: str) -> None:
        _instrument_canary_runtime(
            session,
            task_id,
            provider_counters=provider_counters,
            discovery_counters=discovery_counters,
            base_instrument=original_instrument,
        )

    shared._instrument_runtime = instrument
    try:
        record, cleaned = await shared._run_task(
            task,
            config,
            source,
            args.baseline_infobase.resolve(strict=True),
            pristine,
            content_paths,
            output,
            ledger,
            protected,
        )
    finally:
        shared._instrument_runtime = original_instrument

    source_clean = compare_snapshot(pristine, source.root).exact
    dispatched = ledger.dispatched_calls
    confirmed = provider_counters.get("confirmed", 0)
    searches = discovery_counters.get("search_code", 0)
    base_record = record.base
    print(
        "Luna canary result: "
        f"terminal={base_record.terminal_state} verified={str(base_record.verified_pass).lower()} "
        f"search_code_calls={searches} model_calls={dispatched} "
        f"provider_confirmed={confirmed} dumps={base_record.dump_operations} "
        f"loads={base_record.load_operations} checks={base_record.designer_operations} "
        f"updates={base_record.database_update_operations} "
        f"cleanup={str(cleaned).lower()} source_clean={str(source_clean).lower()} "
        f"wall_seconds={base_record.wall_seconds:.3f}",
        flush=True,
    )

    succeeded = (
        base_record.verified_pass
        and searches >= 1
        and 1 <= dispatched <= CANARY_MAX_MODEL_TURNS
        and confirmed == dispatched
        and ledger.prevented_calls == 0
        and base_record.dump_operations >= 1
        and base_record.load_operations >= 1
        and base_record.designer_operations >= 1
        and base_record.database_update_operations >= 1
        and cleaned
        and source_clean
        and commit == args.product_commit.strip().casefold()
    )
    return 0 if succeeded else 1


def main() -> int:
    return asyncio.run(_run(_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
