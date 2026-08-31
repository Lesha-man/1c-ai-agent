from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from time import perf_counter
from typing import Any

CANARY_MODEL = "gpt-5.6-luna"
CANARY_REASONING_EFFORT = "low"
CANARY_TASK_SECONDS = 240.0
CANARY_MAX_MODEL_TURNS = 1
CANARY_MAX_INPUT_TOKENS = 250_000
CANARY_MAX_OUTPUT_TOKENS = 16_000
CANARY_INPUT_ALLOWANCE_PER_CALL = 250_000
CANARY_OUTPUT_ALLOWANCE_PER_CALL = 16_000
CANARY_ATTRIBUTE = "BenchmarkCanary"
CANARY_STRING_LENGTH = 20
CANARY_TASK_ID = "realistic-luna-metadata-canary"

ROOT = Path(__file__).resolve().parents[1]
_SOURCE_PROFILE_ENV = "ONEC_REALISTIC_SOURCE_PROFILE"
_SOURCE_CF_SHA256_ENV = "ONEC_REALISTIC_CF_SHA256"
_CATALOG_ROOT = re.compile(r"^Catalogs/(?P<name>[^/]+)\.xml$")
_GIT_SHA = re.compile(r"^[0-9a-f]{40}$")


class _ModelDispatchReached(BaseException):
    """Diagnostic stop after one real planner model response."""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run one bounded first-model-dispatch canary against the owner CF and "
            "a disposable real 1C baseline with GPT-5.6 Luna. This is diagnostic, "
            "not acceptance."
        )
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source-checkout", type=Path, required=True)
    parser.add_argument("--baseline-infobase", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--product-commit", required=True)
    return parser


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _attest_product_commit(
    expected_commit: str,
    *,
    repository_root: Path = ROOT,
) -> str:
    expected = expected_commit.strip().casefold()
    if _GIT_SHA.fullmatch(expected) is None:
        raise SystemExit("product commit must be a full lowercase Git SHA")

    root = repository_root.resolve()
    git_marker = root / ".git"
    try:
        if git_marker.is_dir():
            git_dir = git_marker
        elif git_marker.is_file():
            marker = git_marker.read_text(encoding="utf-8").strip()
            prefix = "gitdir:"
            if not marker.casefold().startswith(prefix):
                raise SystemExit("cannot attest Luna canary checkout SHA")
            target = marker[len(prefix) :].strip()
            if not target:
                raise SystemExit("cannot attest Luna canary checkout SHA")
            git_dir = (root / target).resolve()
        else:
            raise SystemExit("cannot attest Luna canary checkout SHA")

        observed = (git_dir / "HEAD").read_text(encoding="ascii").strip().casefold()
    except (OSError, UnicodeError) as exc:
        raise SystemExit("cannot attest Luna canary checkout SHA") from exc

    if _GIT_SHA.fullmatch(observed) is None:
        raise SystemExit("Luna canary checkout is not detached at an exact commit")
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


def _phase_started(name: str) -> float:
    print(f"Luna canary phase: phase={name} state=started", flush=True)
    return perf_counter()


def _phase_completed(name: str, started: float) -> None:
    print(
        f"Luna canary phase: phase={name} state=completed "
        f"elapsed_seconds={max(0.0, perf_counter() - started):.3f}",
        flush=True,
    )


def _remaining(deadline: float, phase: str) -> float:
    value = deadline - perf_counter()
    if value <= 0:
        raise TimeoutError(f"Luna canary wall-time budget exhausted before {phase}")
    return value


def _wrap_async_method(
    owner: Any,
    attribute: str,
    phase: str,
    *,
    stop_after: bool = False,
) -> None:
    original = getattr(owner, attribute)

    async def observed(*args: Any, **kwargs: Any) -> Any:
        started = _phase_started(phase)
        try:
            result = await original(*args, **kwargs)
            if stop_after:
                raise _ModelDispatchReached
            return result
        finally:
            _phase_completed(phase, started)

    setattr(owner, attribute, observed)


def _instrument_phases(session: Any) -> None:
    _wrap_async_method(session.runner, "preflight_resume", "runtime-preflight")
    discovery = session.runner._discovery
    planner = session.runner._planner
    _wrap_async_method(discovery, "discover", "discovery")
    _wrap_async_method(planner, "plan", "planner")
    _wrap_async_method(planner._model, "invoke", "planner-model-invoke", stop_after=True)


def _select_catalog(source: Any) -> tuple[str, str]:
    for entry in source.metadata:
        match = _CATALOG_ROOT.fullmatch(entry.relative)
        if match is None:
            continue
        try:
            text = entry.path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            continue
        if CANARY_ATTRIBUTE.casefold() in text.casefold():
            continue
        return match.group("name"), entry.relative
    raise ValueError("owner CF does not expose a clean Catalog target for the Luna canary")


def _goal(catalog_name: str) -> str:
    return (
        f"В существующий справочник `{catalog_name}` добавьте новый реквизит "
        f"`{CANARY_ATTRIBUTE}` типа Строка({CANARY_STRING_LENGTH}). "
        "Других изменений не вносите."
    )


def _materialize_dispatch_workspace(
    source: Any,
    catalog_path: str,
    destination: Path,
) -> tuple[str, ...]:
    """Copy the minimum exact real-CF source needed to reach planner dispatch."""

    if _CATALOG_ROOT.fullmatch(catalog_path) is None:
        raise ValueError("Luna canary catalog path is not a root Catalog XML")
    if destination.exists() or destination.is_symlink():
        raise ValueError("Luna canary dispatch workspace must not already exist")

    entries = {entry.relative: entry for entry in source.files}
    selected = ("Configuration.xml", catalog_path)
    destination.mkdir(parents=True)
    for relative in selected:
        entry = entries.get(relative)
        if entry is None:
            raise ValueError(f"Luna canary source is missing required path: {relative}")
        try:
            content = entry.path.read_bytes()
        except OSError as exc:
            raise ValueError(f"Luna canary cannot read required source path: {relative}") from exc
        if len(content) != entry.size:
            raise ValueError(f"Luna canary source changed during materialization: {relative}")
        target = destination.joinpath(*PurePosixPath(relative).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        try:
            if target.read_bytes() != content:
                raise ValueError(f"Luna canary sparse source readback failed: {relative}")
        except OSError as exc:
            raise ValueError(f"Luna canary cannot attest sparse source path: {relative}") from exc
    return selected


async def _run(args: argparse.Namespace) -> int:
    sys.dont_write_bytecode = True

    from agent.change_policy import ChangeMode
    from integrations.local_runtime import create_new_local_session
    from integrations.local_runtime_config import load_local_runtime_config
    from integrations.onec_cli import ConfigurationCheckProfile
    from tests.golden.instrumentation import SessionTelemetry, instrument_local_session
    from tests.golden.paid_budget import PaidBudgetLedger, PaidModelBudget, activate_paid_budget
    from tests.realistic.private_tasks import prepare_source
    from tools.onec import CapabilityName, OperationControls

    _attest_product_commit(args.product_commit)
    profile, cf_sha256 = _trusted_source_identity()
    deadline = perf_counter() + CANARY_TASK_SECONDS

    started = _phase_started("source-index")
    source = prepare_source(args.source_checkout)
    catalog_name, catalog_path = _select_catalog(source)
    _phase_completed("source-index", started)
    print(f"Luna canary target: type=Catalog name={catalog_name} path={catalog_path}", flush=True)

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    workspace_root = output / "workspace"
    task_root = output / "tasks"
    task_root.mkdir()

    started = _phase_started("source-materialization")
    selected_paths = _materialize_dispatch_workspace(source, catalog_path, workspace_root)
    _phase_completed("source-materialization", started)
    print(
        "Luna canary diagnostic source: "
        f"files={len(selected_paths)} full_owner_cf=false mutation_enabled=false",
        flush=True,
    )

    base = load_local_runtime_config(args.config)
    config = replace(
        base,
        workspace_root=workspace_root,
        task_root=task_root,
        provider="openai",
        model=CANARY_MODEL,
        api_key_env="OPENAI_API_KEY",
        reasoning_effort=CANARY_REASONING_EFFORT,
        model_profiles=(),
        source_origin=f"private-profile:{profile}",
        source_revision=cf_sha256,
        configuration_check_profile=ConfigurationCheckProfile.SERVER,
        max_attempts=1,
        model_timeout_seconds=min(base.model_timeout_seconds, 90.0),
        operation_timeout_seconds=min(base.operation_timeout_seconds, 120.0),
        max_cycles=1,
        change_mode=ChangeMode.DIRECT,
        allow_direct_fallback=False,
    )

    started = _phase_started("session-construction")
    session = create_new_local_session(
        config,
        task_id=CANARY_TASK_ID,
        goal=_goal(catalog_name),
        now=_utc_now(),
    )
    _phase_completed("session-construction", started)

    ledger = PaidBudgetLedger(
        PaidModelBudget(
            CANARY_MAX_MODEL_TURNS,
            CANARY_MAX_INPUT_TOKENS,
            CANARY_MAX_OUTPUT_TOKENS,
            CANARY_INPUT_ALLOWANCE_PER_CALL,
            CANARY_OUTPUT_ALLOWANCE_PER_CALL,
        )
    )
    telemetry: SessionTelemetry | None = None
    dispatch_reached = False
    close_error: str | None = None
    cleanup_error: str | None = None
    try:
        started = _phase_started("baseline-clone")
        clone_timeout = min(
            config.operation_timeout_seconds,
            _remaining(deadline, "baseline clone"),
        )
        created = await session.environment.clone_from_baseline(
            args.baseline_infobase,
            OperationControls(timeout_seconds=clone_timeout),
        )
        _phase_completed("baseline-clone", started)
        if not created:
            raise RuntimeError("Luna canary baseline clone did not create a fresh TEST")

        with activate_paid_budget(ledger, CANARY_TASK_ID):
            telemetry = instrument_local_session(session)
            _instrument_phases(session)
            started = _phase_started("runtime-session")
            try:
                async with asyncio.timeout(_remaining(deadline, "runtime session")):
                    await session.run(now=_utc_now)
            except _ModelDispatchReached:
                dispatch_reached = True
            finally:
                _phase_completed("runtime-session", started)
    finally:
        try:
            await session.close()
        except Exception as exc:  # noqa: BLE001
            close_error = type(exc).__name__
        try:
            if session.environment.settings.run_root.exists():
                session.environment.cleanup()
        except Exception as exc:  # noqa: BLE001
            cleanup_error = type(exc).__name__

    if telemetry is None:
        raise RuntimeError("Luna canary runtime did not expose telemetry")

    calls = ledger.dispatched_calls
    dumps = telemetry.tools.count(CapabilityName.DUMP_OBJECTS)
    loads = telemetry.tools.count(CapabilityName.LOAD_CHANGES)
    checks = telemetry.tools.count(CapabilityName.CHECK_CONFIGURATION)
    updates = telemetry.tools.count(CapabilityName.UPDATE_DATABASE)
    wall = max(0.0, CANARY_TASK_SECONDS - max(0.0, deadline - perf_counter()))
    print(
        "Luna canary result: "
        f"dispatch_reached={str(dispatch_reached).lower()} model_calls={calls} "
        f"planner_turns={telemetry.planner_model_turns} model_turns={telemetry.model.turns} "
        f"dumps={dumps} loads={loads} checks={checks} updates={updates} "
        f"wall_seconds={wall:.3f}",
        flush=True,
    )
    for label, value in (
        ("close_error", close_error),
        ("cleanup_error", cleanup_error),
    ):
        if value is not None:
            print(f"Luna canary {label}={value}", flush=True)

    succeeded = dispatch_reached and calls == 1 and close_error is None and cleanup_error is None
    return 0 if succeeded else 1


def main() -> int:
    return asyncio.run(_run(_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
