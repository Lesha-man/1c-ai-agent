from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit

CANARY_MODEL = "gpt-5.6-luna"
CANARY_REASONING_EFFORT = "low"
CANARY_TASK_SECONDS = 900.0
CANARY_MAX_MODEL_TURNS = 4
CANARY_MAX_INPUT_TOKENS = 1_000_000
CANARY_MAX_OUTPUT_TOKENS = 64_000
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
_SAFE_MCP_DIAGNOSTIC_CODE = re.compile(
    r"\bmcp\.(?:startup|protocol|timeout|cancelled|crash|missing-tool|closed|"
    r"native\.(?:forms-incomplete|configuration-ext-incomplete|storage-required|"
    r"refuse-dev-merge|storage-access-error|storage-error|storage-offline|operation-failed))\b"
)
_SAFE_PROVIDER_EXCEPTION_MODULES = frozenset(
    {"anyio", "builtins", "httpcore", "httpx", "openai", "ssl"}
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run one bounded full metadata task against the owner CF and a disposable "
            "real 1C baseline with GPT-5.6 Luna. This is diagnostic, not acceptance."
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


def _wrap_async_method(owner: Any, attribute: str, phase: str) -> None:
    original = getattr(owner, attribute)

    async def observed(*args: Any, **kwargs: Any) -> Any:
        started = _phase_started(phase)
        try:
            return await original(*args, **kwargs)
        finally:
            _phase_completed(phase, started)

    setattr(owner, attribute, observed)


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


def _safe_proxy_scheme(value: str | None) -> str:
    if value is None or not value.strip():
        return "none"
    try:
        scheme = urlsplit(value.strip()).scheme.casefold()
    except ValueError:
        return "invalid"
    return scheme if scheme in {"http", "https"} else "invalid"


def _safe_last_mcp_diagnostic_code(state: Any) -> str:
    attempts = getattr(state, "attempts", ())
    if not isinstance(attempts, (list, tuple)):
        return "none"
    for attempt in reversed(attempts):
        outcomes = getattr(attempt, "tool_outcomes", ())
        if not isinstance(outcomes, (list, tuple)):
            continue
        for outcome in reversed(outcomes):
            diagnostic = getattr(outcome, "diagnostic", None)
            if not isinstance(diagnostic, str):
                continue
            match = _SAFE_MCP_DIAGNOSTIC_CODE.search(diagnostic)
            if match is not None:
                return match.group(0)
    return "none"


def _safe_exception_class_chain(exc: BaseException) -> str:
    result: list[str] = []
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and len(result) < 4 and id(current) not in seen:
        seen.add(id(current))
        root_module = type(current).__module__.split(".", 1)[0]
        result.append(
            type(current).__name__
            if root_module in _SAFE_PROVIDER_EXCEPTION_MODULES
            else "OtherError"
        )
        current = current.__cause__ or current.__context__
    return ">".join(result) or "OtherError"


def _wrap_provider_transport(model: Any) -> None:
    pool = getattr(model, "_pool", None)
    stage = getattr(model, "stage", None)
    runtime_model = getattr(pool, "runtime_model", None)
    if stage is not None and callable(runtime_model):
        model = runtime_model(stage)

    try:
        responses = model._client.responses
        original = responses.create
    except AttributeError:
        return
    if not callable(original):
        return

    async def observed(*args: Any, **kwargs: Any) -> Any:
        try:
            return await original(*args, **kwargs)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            safe_status = (
                status
                if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599
                else "none"
            )
            request_id = getattr(exc, "request_id", None)
            print(
                "Luna provider transport error: "
                f"class_chain={_safe_exception_class_chain(exc)} "
                f"status={safe_status} "
                f"request_id_present={str(isinstance(request_id, str) and bool(request_id)).lower()}",
                flush=True,
            )
            raise

    try:
        responses.create = observed
    except (AttributeError, TypeError):
        print("Luna provider transport instrumentation: unavailable", flush=True)


def _wrap_provider_model(model: Any, counters: dict[str, int]) -> None:
    original = model.invoke

    async def observed(*args: Any, **kwargs: Any) -> Any:
        result = await original(*args, **kwargs)
        counters["calls"] = counters.get("calls", 0) + 1
        confirmed = _provider_result_is_confirmed(result)
        if confirmed:
            counters["confirmed"] = counters.get("confirmed", 0) + 1
        failure = getattr(result, "failure", None)
        failure_kind = getattr(getattr(failure, "kind", None), "value", "none")
        request_id = getattr(result, "provider_request_id", None)
        usage = getattr(result, "usage", None)
        print(
            "Luna provider result: "
            f"call={counters['calls']} confirmed={str(confirmed).lower()} "
            f"request_id_present={str(isinstance(request_id, str) and bool(request_id.strip())).lower()} "
            f"usage_present={str(usage is not None).lower()} failure={failure_kind}",
            flush=True,
        )
        return result

    model.invoke = observed


def _provider_gateways(session: Any) -> tuple[Any, ...]:
    pool = getattr(session, "models", None)
    stage_gateways = getattr(pool, "stage_gateways", None)
    if callable(stage_gateways):
        gateways = tuple(stage_gateways())
        if gateways:
            return gateways
    return (session.model,)


def _enable_canary_response_storage(session: Any) -> None:
    seen: set[int] = set()
    enabled = 0
    for gateway in _provider_gateways(session):
        pool = getattr(gateway, "_pool", None)
        stage = getattr(gateway, "stage", None)
        runtime_model = getattr(pool, "runtime_model", None)
        model = runtime_model(stage) if stage is not None and callable(runtime_model) else gateway
        identity = id(model)
        if identity in seen:
            continue
        seen.add(identity)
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


def _wrap_discovery_tool(
    tools: Any,
    attribute: str,
    counters: dict[str, int],
) -> None:
    original = getattr(tools, attribute)

    async def observed(*args: Any, **kwargs: Any) -> Any:
        counters[attribute] = counters.get(attribute, 0) + 1
        call = counters[attribute]
        started = perf_counter()
        try:
            result = await original(*args, **kwargs)
        except asyncio.CancelledError:
            print(
                f"Luna discovery tool: method={attribute} call={call} "
                f"outcome=cancelled elapsed_seconds={perf_counter() - started:.3f}",
                flush=True,
            )
            raise
        except Exception:
            print(
                f"Luna discovery tool: method={attribute} call={call} "
                f"outcome=raised elapsed_seconds={perf_counter() - started:.3f}",
                flush=True,
            )
            raise

        status = getattr(getattr(result, "status", None), "value", "unknown")
        value = getattr(result, "value", None)
        items = len(value) if isinstance(value, (list, tuple)) else int(value is not None)
        print(
            f"Luna discovery tool: method={attribute} call={call} status={status} "
            f"items={items} elapsed_seconds={perf_counter() - started:.3f}",
            flush=True,
        )
        return result

    setattr(tools, attribute, observed)


def _instrument_phases(session: Any, provider_counters: dict[str, int]) -> None:
    _wrap_async_method(session.runner, "preflight_resume", "runtime-preflight")
    _wrap_async_method(session.runner, "_prepare_resume", "runtime-prepare-resume")
    _wrap_async_method(
        session.runner,
        "_persist_read_only_state",
        "runtime-persist-read-only",
    )
    discovery = session.runner._discovery
    planner = session.runner._planner
    _wrap_async_method(discovery, "discover", "discovery")
    _wrap_async_method(planner, "plan", "planner")
    for gateway in _provider_gateways(session):
        _wrap_provider_transport(gateway)
        _wrap_provider_model(gateway, provider_counters)
    _wrap_async_method(planner._model, "invoke", "planner-model-invoke")

    from agent.discovery import engine as discovery_engine

    selected_terms = discovery_engine._selected_search_terms(session.request)
    print(
        "Luna discovery request: "
        f"configured_terms={len(session.request.search_terms)} "
        f"selected_terms={len(selected_terms)}",
        flush=True,
    )
    counters: dict[str, int] = {}
    _wrap_discovery_tool(discovery._tools, "search_code", counters)
    _wrap_discovery_tool(discovery._tools, "read_text", counters)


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
    candidates: list[tuple[int, int, str, str, str]] = []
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
        name = match.group("name")
        has_managed_forms, file_count, total_size = _catalog_complexity(source, name)
        if has_managed_forms:
            continue
        candidates.append((file_count, total_size, name.casefold(), name, entry.relative))
    if candidates:
        _, _, _, name, path = min(candidates)
        return name, path
    raise ValueError(
        "owner CF does not expose a simple form-free Catalog target for the Luna canary"
    )


def _goal(catalog_name: str) -> str:
    return (
        f"В существующий справочник `{catalog_name}` добавьте новый реквизит "
        f"`{CANARY_ATTRIBUTE}` типа Строка({CANARY_STRING_LENGTH}). "
        "Других изменений не вносите."
    )


async def _run(args: argparse.Namespace) -> int:
    sys.dont_write_bytecode = True

    from agent.change_policy import ChangeMode
    from agent.state import TaskStatus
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
    proxy_scheme = _safe_proxy_scheme(os.environ.get("OPENAI_PROXY_URL"))
    print(
        "Luna provider route: "
        f"explicit_proxy={str(proxy_scheme != 'none').lower()} proxy_scheme={proxy_scheme}",
        flush=True,
    )

    started = _phase_started("source-index")
    source = prepare_source(args.source_checkout)
    catalog_name, catalog_path = _select_catalog(source)
    _phase_completed("source-index", started)
    print(f"Luna canary target: type=Catalog name={catalog_name} path={catalog_path}", flush=True)

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    task_root = output / "tasks"
    task_root.mkdir()

    base = load_local_runtime_config(args.config)
    config = replace(
        base,
        workspace_root=source.root,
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
        operation_timeout_seconds=360.0,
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
    _enable_canary_response_storage(session)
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
    provider_counters: dict[str, int] = {}
    result = None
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
            _instrument_phases(session, provider_counters)
            started = _phase_started("runtime-session")
            try:
                async with asyncio.timeout(_remaining(deadline, "runtime session")):
                    result = await session.run(now=_utc_now)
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

    if telemetry is None or result is None:
        raise RuntimeError("Luna canary runtime did not expose a completed run result")

    calls = ledger.dispatched_calls
    provider_calls = provider_counters.get("calls", 0)
    provider_confirmed = provider_counters.get("confirmed", 0)
    dumps = telemetry.tools.count(CapabilityName.DUMP_OBJECTS)
    loads = telemetry.tools.count(CapabilityName.LOAD_CHANGES)
    checks = telemetry.tools.count(CapabilityName.CHECK_CONFIGURATION)
    updates = telemetry.tools.count(CapabilityName.UPDATE_DATABASE)
    last_mcp_diagnostic = _safe_last_mcp_diagnostic_code(result.state)
    budget_stop = ledger.stop_reason or "none"
    wall = max(0.0, CANARY_TASK_SECONDS - max(0.0, deadline - perf_counter()))
    print(
        "Luna canary result: "
        f"terminal={result.state.status.value} "
        f"runtime_blocked={str(result.runtime_blocked).lower()} "
        f"model_calls={calls} provider_calls={provider_calls} "
        f"provider_confirmed={provider_confirmed} prevented_calls={ledger.prevented_calls} "
        f"budget_stop={budget_stop} "
        f"planner_turns={telemetry.planner_model_turns} "
        f"model_turns={telemetry.model.turns} dumps={dumps} loads={loads} "
        f"checks={checks} updates={updates} last_mcp_diagnostic={last_mcp_diagnostic} "
        f"wall_seconds={wall:.3f}",
        flush=True,
    )
    for label, value in (
        ("close_error", close_error),
        ("cleanup_error", cleanup_error),
    ):
        if value is not None:
            print(f"Luna canary {label}={value}", flush=True)

    succeeded = (
        result.state.status is TaskStatus.COMPLETED
        and not result.runtime_blocked
        and 1 <= calls <= CANARY_MAX_MODEL_TURNS
        and provider_calls == calls
        and provider_confirmed == calls
        and ledger.prevented_calls == 0
        and dumps >= 1
        and loads >= 1
        and checks >= 1
        and updates >= 1
        and close_error is None
        and cleanup_error is None
    )
    return 0 if succeeded else 1


def main() -> int:
    return asyncio.run(_run(_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
