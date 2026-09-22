from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Any, cast

from agent.change_policy import ChangeMode
from integrations.enterprise.local_backend import (
    _BOOTSTRAP_MARKER_NAME,
    _bootstrap_complete,
)
from integrations.local_runtime import LocalRuntimeSession, create_new_local_session
from integrations.local_runtime_config import LocalRuntimeConfig
from integrations.onec_cli import (
    OneCCliAdapter,
    OneCCliSettings,
    configuration_check_profile_for_source_origin,
)
from tests.golden.paid_budget import (
    PaidBudgetLedger,
    PaidModelBudget,
    activate_paid_budget,
)
from tests.golden.protection import ProtectedRepositorySnapshot
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)

from . import runner as legacy
from .instrumentation import DiscoveryTelemetry, instrument_realistic_discovery
from .private_tasks import (
    PrivateSourceIndex,
    RealisticTaskPackError,
    compare_snapshot,
    derive_tasks,
    prepare_source,
    snapshot_tree,
)
from .verification import (
    configuration_target,
    verify_task_extension_infobase,
    verify_task_infobase,
)

_LUNA_CANARY_ROOT_ENV = "LUNA_CANARY_ROOT"
_LUNA_ENTERPRISE_BOOTSTRAP_CACHE = "enterprise-bootstrap-cache"
_LUNA_ENTERPRISE_BOOTSTRAP_COMPONENTS = (
    "cc-1c-skills",
    "enterprise-runtime",
    _BOOTSTRAP_MARKER_NAME,
)


@dataclass(frozen=True, slots=True)
class _SeedMutation:
    target: Path
    original: bytes
    seeded_snapshot: str


def _luna_enterprise_cache_paths() -> tuple[Path, Path] | None:
    raw_canary_root = os.environ.get(_LUNA_CANARY_ROOT_ENV, "").strip()
    if not raw_canary_root:
        return None
    raw_runner_temp = os.environ.get("RUNNER_TEMP", "").strip()
    if not raw_runner_temp:
        raise RuntimeError("Luna Enterprise bootstrap cache requires runner temp")
    canary_root = Path(raw_canary_root).resolve(strict=True)
    runner_temp = Path(raw_runner_temp).resolve(strict=True)
    if canary_root == runner_temp:
        raise RuntimeError("Luna canary root must be below runner temp")
    try:
        canary_root.relative_to(runner_temp)
    except ValueError as exc:
        raise RuntimeError("Luna canary root is outside runner temp") from exc
    return canary_root, canary_root / _LUNA_ENTERPRISE_BOOTSTRAP_CACHE


def _luna_session_run_root(run_root: Path, canary_root: Path) -> Path:
    resolved = run_root.resolve(strict=True)
    if resolved == canary_root:
        raise RuntimeError("Luna Enterprise session root must be below canary root")
    try:
        resolved.relative_to(canary_root)
    except ValueError as exc:
        raise RuntimeError("Luna Enterprise session root escaped the canary root") from exc
    return resolved


def _luna_bootstrap_components(root: Path) -> tuple[Path, ...]:
    if not _bootstrap_complete(root):
        raise RuntimeError("Luna Enterprise bootstrap is incomplete")
    components: list[Path] = []
    for name in _LUNA_ENTERPRISE_BOOTSTRAP_COMPONENTS:
        component = root / name
        resolved = component.resolve(strict=True)
        if resolved.parent != root:
            raise RuntimeError("Luna Enterprise bootstrap component escaped its owned root")
        if name == _BOOTSTRAP_MARKER_NAME:
            if not component.is_file():
                raise RuntimeError("Luna Enterprise bootstrap marker is invalid")
        elif not component.is_dir():
            raise RuntimeError("Luna Enterprise bootstrap component is invalid")
        components.append(component)
    return tuple(components)


def _export_luna_enterprise_bootstrap(run_root: Path) -> bool:
    cache_paths = _luna_enterprise_cache_paths()
    if cache_paths is None:
        return False
    canary_root, cache = cache_paths
    owned_run_root = _luna_session_run_root(run_root, canary_root)
    if not _bootstrap_complete(owned_run_root):
        return False
    components = _luna_bootstrap_components(owned_run_root)
    if cache.exists() or cache.is_symlink():
        raise RuntimeError("Luna Enterprise bootstrap cache already exists")
    staging = canary_root / f".{_LUNA_ENTERPRISE_BOOTSTRAP_CACHE}.staging-{uuid.uuid4().hex}"
    staging.mkdir()
    for component in components:
        component.replace(staging / component.name)
    if not _bootstrap_complete(staging):
        raise RuntimeError("Luna Enterprise bootstrap staging cache is incomplete")
    staging.replace(cache)
    print("Luna Enterprise bootstrap cache: state=exported", flush=True)
    return True


def _reuse_luna_enterprise_bootstrap(run_root: Path) -> bool:
    cache_paths = _luna_enterprise_cache_paths()
    if cache_paths is None:
        return False
    canary_root, cache = cache_paths
    if not cache.exists() and not cache.is_symlink():
        return False
    if cache.is_symlink() or not cache.is_dir():
        raise RuntimeError("Luna Enterprise bootstrap cache is not a real directory")
    if not _bootstrap_complete(cache):
        raise RuntimeError("Luna Enterprise bootstrap cache is incomplete")
    cached_components = _luna_bootstrap_components(cache)
    owned_run_root = _luna_session_run_root(run_root, canary_root)
    for name in _LUNA_ENTERPRISE_BOOTSTRAP_COMPONENTS:
        destination = owned_run_root / name
        if destination.exists() or destination.is_symlink():
            raise RuntimeError("Luna Enterprise bootstrap destination already exists")
    for component in cached_components:
        component.replace(owned_run_root / component.name)
    cache.rmdir()
    if not _bootstrap_complete(owned_run_root):
        raise RuntimeError("Luna Enterprise bootstrap reuse produced incomplete state")
    print("Luna Enterprise bootstrap cache: state=reused", flush=True)
    return True


def _phase_started(task_id: str, phase: str) -> float:
    print(f"Realistic phase: task={task_id} phase={phase} state=started", flush=True)
    return perf_counter()


def _phase_completed(task_id: str, phase: str, started: float) -> None:
    print(
        f"Realistic phase: task={task_id} phase={phase} state=completed "
        f"elapsed_seconds={max(0.0, perf_counter() - started):.3f}",
        flush=True,
    )


def _atomic_write(path: Path, content: bytes) -> None:
    temporary = path.with_name(f".{path.name}.realistic-{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _workspace_oracle(
    change_mode: ChangeMode,
    pristine: Mapping[str, str],
    seeded: Mapping[str, str],
) -> Mapping[str, str]:
    return pristine if change_mode is ChangeMode.DIRECT else seeded


def _reported_changed_resources(payload: Mapping[str, object]) -> tuple[str, ...]:
    raw = payload.get("changed_resources")
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        return ()
    return tuple(dict.fromkeys(cast(list[str], raw)))


def _extension_change_in_target_scope(resource: str, target_path: str) -> bool:
    if not resource.startswith("extension/"):
        return False
    local = resource.removeprefix("extension/")
    normalized = SourcePath(target_path).value
    parts = normalized.split("/")
    if len(parts) < 2:
        return False
    object_name = parts[1].removesuffix(".xml")
    object_root = f"{parts[0]}/{object_name}"
    return (
        local == "Configuration.xml"
        or local == f"{object_root}.xml"
        or local.startswith(f"{object_root}/")
    )


def _seed_shared_source(source_root: Path, task: Mapping[str, Any]) -> _SeedMutation:
    target_path = legacy._required_string(task, "target_path")
    mutation = legacy._required_mapping(task, "mutation")
    before = mutation.get("before")
    after = mutation.get("after")
    if not isinstance(before, str) or not before or not isinstance(after, str) or not after:
        raise RealisticTaskPackError("task mutation must contain non-empty before/after strings")
    if before == after:
        raise RealisticTaskPackError("task mutation must change content")

    root = source_root.resolve(strict=True)
    target = (root / target_path).resolve(strict=True)
    if root not in target.parents or not target.is_file() or target.is_symlink():
        raise RealisticTaskPackError("task target escaped the trusted run-owned source")

    original = target.read_bytes()
    before_bytes = before.encode("utf-8")
    if original.count(before_bytes) != 1:
        raise RealisticTaskPackError("task seed must match private source exactly once")
    seeded = original.replace(before_bytes, after.encode("utf-8"), 1)
    _atomic_write(target, seeded)
    if target.read_bytes() != seeded:
        raise RealisticTaskPackError("run-owned shared-source seed readback failed")
    digest = hashlib.sha256(seeded).hexdigest()
    return _SeedMutation(target, original, f"sha256:{digest}|size:{len(seeded)}")


def _restore_seed(seed: _SeedMutation) -> bool:
    try:
        _atomic_write(seed.target, seed.original)
        return seed.target.read_bytes() == seed.original
    except OSError:
        return False


def _provider_models(session: LocalRuntimeSession) -> tuple[Any, ...]:
    pool = getattr(session, "models", None)
    stage_gateways = getattr(pool, "stage_gateways", None)
    gateways = tuple(stage_gateways()) if callable(stage_gateways) else (session.model,)
    models: list[Any] = []
    seen: set[int] = set()
    for gateway in gateways:
        gateway_pool = getattr(gateway, "_pool", None)
        stage = getattr(gateway, "stage", None)
        runtime_model = getattr(gateway_pool, "runtime_model", None)
        model = runtime_model(stage) if stage is not None and callable(runtime_model) else gateway
        if id(model) in seen:
            continue
        seen.add(id(model))
        models.append(model)
    return tuple(models)


def _instrument_provider_calls(session: LocalRuntimeSession, task_id: str) -> None:
    for model in _provider_models(session):
        original = getattr(model, "invoke", None)
        if not callable(original):
            continue

        async def observed(*args: Any, _original: Any = original, **kwargs: Any) -> Any:
            started = _phase_started(task_id, "provider-model-invoke")
            try:
                result = await _original(*args, **kwargs)
            finally:
                _phase_completed(task_id, "provider-model-invoke", started)
            failure = getattr(getattr(result, "failure", None), "kind", None)
            request_id = getattr(result, "provider_request_id", None)
            usage = getattr(result, "usage", None)
            print(
                "Realistic provider result: "
                f"task={task_id} request_id_present="
                f"{str(isinstance(request_id, str) and bool(request_id.strip())).lower()} "
                f"usage_present={str(usage is not None).lower()} "
                f"failure={getattr(failure, 'value', 'none')}",
                flush=True,
            )
            return result

        try:
            model.invoke = observed
        except (AttributeError, TypeError):
            print(f"Realistic provider instrumentation: task={task_id} unavailable", flush=True)


def _wrap_async_phase(owner: Any, attribute: str, task_id: str, phase: str) -> None:
    original = getattr(owner, attribute, None)
    if not callable(original):
        return

    async def observed(*args: Any, **kwargs: Any) -> Any:
        started = _phase_started(task_id, phase)
        try:
            return await original(*args, **kwargs)
        finally:
            _phase_completed(task_id, phase, started)

    setattr(owner, attribute, observed)


def _instrument_runtime(session: LocalRuntimeSession, task_id: str) -> None:
    _wrap_async_phase(session.runner._discovery, "discover", task_id, "discovery")
    _wrap_async_phase(session.runner._planner, "plan", task_id, "planner")
    _instrument_provider_calls(session, task_id)


def _cleanup_shared_session(session: LocalRuntimeSession, seed: _SeedMutation) -> bool:
    ok = True
    try:
        if session.environment.settings.run_root.exists():
            _export_luna_enterprise_bootstrap(session.environment.settings.run_root)
    except (OSError, RuntimeError) as exc:
        print(
            f"Luna Enterprise bootstrap cache: state=export-failed class={type(exc).__name__}",
            flush=True,
        )
        ok = False

    try:
        if session.environment.settings.run_root.exists():
            session.environment.cleanup()
    except Exception:  # noqa: BLE001
        ok = False

    try:
        session.workspace.rollback_task()
        baseline = session.store.load_manifest().baseline
        quick_match = getattr(session.workspace, "quick_snapshot_matches", lambda _value: None)(
            baseline
        )
        if quick_match is not True:
            ok = False
    except Exception:  # noqa: BLE001
        ok = False

    if not _restore_seed(seed):
        ok = False

    try:
        session.workspace.cleanup()
    except Exception:  # noqa: BLE001
        ok = False

    effective_root = session.paths.effective_extension_source_root
    try:
        if effective_root is not None and (effective_root.exists() or effective_root.is_symlink()):
            legacy.cleanup_existing_extension_snapshot(effective_root)
            if effective_root.exists() or effective_root.is_symlink():
                ok = False
    except Exception:  # noqa: BLE001
        ok = False
    return ok


async def _cleanup_aborted_shared_session(
    session: LocalRuntimeSession,
    seed: _SeedMutation,
    failure: BaseException,
) -> None:
    try:
        close_error = await asyncio.shield(legacy._close_session(session))
        if close_error:
            failure.add_note(close_error)
    finally:
        if not _cleanup_shared_session(session, seed):
            failure.add_note("shared-source owned cleanup also failed")


async def run_realistic_benchmark(
    base_config: LocalRuntimeConfig,
    source_checkout: Path,
    baseline_infobase: Path,
    output_root: Path,
    *,
    paid_budget: PaidModelBudget,
    product_commit: str,
    source_profile: str,
    source_cf_sha256: str,
) -> legacy.RealisticBenchmarkResult:
    profile = legacy._source_profile(source_profile)
    cf_sha256 = legacy._source_hash(source_cf_sha256)
    legacy._require_bound_source_check_profile(
        base_config,
        source_profile=profile,
        source_cf_sha256=cf_sha256,
    )

    started = _phase_started("benchmark", "source-index")
    source = prepare_source(source_checkout)
    source_root = source.root
    _phase_completed("benchmark", "source-index", started)

    baseline = legacy._require_baseline_infobase(baseline_infobase)
    started = _phase_started("benchmark", "derive-tasks")
    tasks = derive_tasks(source)
    _phase_completed("benchmark", "derive-tasks", started)
    content_paths = tuple(str(task["target_path"]) for task in tasks)

    started = _phase_started("benchmark", "pristine-snapshot")
    pristine = snapshot_tree(source, content_paths=content_paths)
    _phase_completed("benchmark", "pristine-snapshot", started)

    output = legacy._create_output_root(output_root)
    executable = legacy._require_product_platform(base_config, "8.3.27")
    platform_version = legacy._platform_file_version(executable)
    protected = (
        legacy.snapshot_protected_repository(),
        legacy.snapshot_protected_repository(
            paths=(
                "agent/",
                "tools/",
                "integrations/",
                "tests/realistic/",
                "scripts/run-realistic-benchmark.py",
            )
        ),
    )

    ledger = PaidBudgetLedger(paid_budget)
    records: list[legacy.RealisticTaskRecord] = []
    cleanup_ok = True
    for raw_task in tasks:
        task = cast(Mapping[str, Any], raw_task)
        task_id = legacy._required_string(task, "task_id")
        print(
            f"Realistic task: task={task_id} state=started provider_calls={ledger.dispatched_calls}",
            flush=True,
        )
        record, cleaned = await _run_task(
            task,
            base_config,
            source,
            baseline,
            pristine,
            content_paths,
            output,
            ledger,
            protected,
        )
        records.append(record)
        cleanup_ok = cleanup_ok and cleaned
        print(
            f"Realistic task: task={task_id} state=completed outcome={record.base.outcome} "
            f"provider_calls={ledger.dispatched_calls} wall_seconds={record.base.wall_seconds:.3f}",
            flush=True,
        )
        if ledger.exhausted:
            break

    try:
        source_clean = compare_snapshot(pristine, source_root).exact
    except RealisticTaskPackError:
        source_clean = False

    protected_ok = True
    try:
        for snapshot in protected:
            legacy.verify_protected_repository(snapshot)
    except Exception:  # noqa: BLE001
        protected_ok = False

    gates = {
        "source-preflight": True,
        "minimum-five-scored-tasks": len(records) >= legacy._MIN_SCORED_TASKS,
        "model-dispatch-observed": ledger.dispatched_calls > 0,
        "paid-budget-not-exhausted": not ledger.exhausted,
        "paid-budget-not-refused": ledger.prevented_calls == 0,
        "paid-budget-reservations-settled": ledger.snapshot()["open_reservations"] == 0,
        "owned-cleanup": cleanup_ok,
        "protected-repository": protected_ok,
        "private-source-clean": source_clean,
    }
    report = legacy.RealisticBenchmarkReport(
        benchmark_id=legacy.BENCHMARK_ID,
        benchmark_version=legacy.BENCHMARK_VERSION,
        product_commit=legacy._product_sha(product_commit),
        platform_version=platform_version,
        source={"repository": profile, "revision": cf_sha256},
        model={
            "provider": base_config.provider,
            "model": base_config.model,
            "reasoning_effort": base_config.reasoning_effort,
        },
        controls={
            "max_cycles": base_config.max_cycles,
            "model_timeout_seconds": base_config.model_timeout_seconds,
            "operation_timeout_seconds": base_config.operation_timeout_seconds,
            "paid_budget": ledger.snapshot(),
            "performance_cliffs": dict(legacy.PERFORMANCE_CLIFFS),
        },
        tasks=tuple(records),
        harness_gates=gates,
        follow_up_candidates=legacy.follow_up_candidates(records),
    )
    json_report, text_report = legacy.persist_report(output, report)
    return legacy.RealisticBenchmarkResult(report, json_report, text_report)


async def _run_task(
    task: Mapping[str, Any],
    base_config: LocalRuntimeConfig,
    source: PrivateSourceIndex,
    baseline_infobase: Path,
    pristine: Mapping[str, str],
    content_paths: Sequence[str],
    output_root: Path,
    ledger: PaidBudgetLedger,
    protected: tuple[ProtectedRepositorySnapshot, ...],
    *,
    change_mode: ChangeMode = ChangeMode.DIRECT,
    bootstrap_task_extension: bool = False,
) -> tuple[legacy.RealisticTaskRecord, bool]:
    task_id = legacy._required_string(task, "task_id")
    family = legacy._required_string(task, "family")
    goal = legacy._required_string(task, "request")
    target_path = legacy._required_string(task, "target_path")
    budget = legacy._required_mapping(task, "budget")
    max_attempts = legacy._required_int(budget, "max_attempts")
    max_seconds = legacy._required_float(budget, "max_seconds")
    deadline = legacy._TaskDeadline.start(max_seconds)

    source_root = source.root
    target = configuration_target(source_root, target_path)
    task_root = output_root / "tasks" / task_id
    runtime_root = task_root / "runtime"
    verifier_root = task_root / "verifier"
    task_root.mkdir(parents=True, exist_ok=False)
    verifier_root.mkdir()
    runtime_root.mkdir()

    started = _phase_started(task_id, "seed-shared-source")
    seed = _seed_shared_source(source_root, task)
    _phase_completed(task_id, "seed-shared-source", started)
    seeded = dict(pristine)
    seeded[target_path] = seed.seeded_snapshot

    session: LocalRuntimeSession | None = None
    try:
        initial_remaining = deadline.require_remaining("session initialization")
        config = base_config.with_overrides(
            workspace_root=source_root,
            task_root=runtime_root,
            max_attempts=max_attempts,
            change_mode=change_mode,
            model_timeout_seconds=min(base_config.model_timeout_seconds, initial_remaining),
            operation_timeout_seconds=min(base_config.operation_timeout_seconds, initial_remaining),
        )
        started = _phase_started(task_id, "session-construction")
        session = create_new_local_session(
            config,
            task_id=legacy._PRODUCT_TASK_PREFIX + task_id,
            goal=goal,
            now=legacy.utc_now(),
        )
        _phase_completed(task_id, "session-construction", started)
        _instrument_runtime(session, task_id)
        deadline.require_remaining("session initialization")
        await _prepare_task_environment(
            session,
            config,
            baseline_infobase,
            target_path,
            target,
            deadline,
            task_id,
            bootstrap_task_extension=bootstrap_task_extension,
        )
        return await _execute_task_session(
            task,
            config,
            pristine,
            content_paths,
            ledger,
            session,
            verifier_root,
            source_root,
            seeded,
            seed,
            deadline,
            task_id,
            family,
            target_path,
            target,
            protected,
        )
    except BaseException as exc:
        if session is None:
            if not _restore_seed(seed):
                exc.add_note("shared-source seed restoration failed before session construction")
        else:
            await _cleanup_aborted_shared_session(session, seed, exc)
        raise



async def _bootstrap_task_extension(
    session: LocalRuntimeSession,
    deadline: legacy._TaskDeadline,
    base_controls: Any,
    task_id: str,
) -> None:
    extension = getattr(session.recovery, "_extension", None)
    if extension is None:
        raise RealisticTaskPackError(
            "prepared task extension bootstrap requires the task-owned extension adapter"
        )

    operations = (
        ("task-extension-load", "prepared task extension load", extension.reload_source),
        (
            "task-extension-CheckConfig",
            "prepared task extension CheckConfig",
            extension.check_configuration,
        ),
        (
            "task-extension-UpdateDBCfg",
            "prepared task extension UpdateDBCfg",
            extension.update_database,
        ),
    )
    for phase, label, operation in operations:
        started = _phase_started(task_id, phase)
        controls = deadline.operation_controls(base_controls, label)
        result = await operation(controls)
        _phase_completed(task_id, phase, started)
        if result.status is not OperationStatus.SUCCEEDED:
            if deadline.exhausted():
                raise RealisticTaskPackError(f"{legacy._TASK_BUDGET_REASON} during {label}")
            raise RealisticTaskPackError(
                f"{label} failed ({legacy._operation_failure_details(result)})"
            )
        deadline.require_remaining(label)


async def _prepare_task_environment(
    session: LocalRuntimeSession,
    config: LocalRuntimeConfig,
    baseline_infobase: Path,
    target_path: str,
    target: ConfigurationTarget,
    deadline: legacy._TaskDeadline,
    task_id: str,
    *,
    bootstrap_task_extension: bool = False,
) -> None:
    base_controls = config.runtime_controls.operation

    started = _phase_started(task_id, "baseline-clone")
    clone_controls = deadline.operation_controls(base_controls, "baseline clone")
    created = await session.environment.clone_from_baseline(baseline_infobase, clone_controls)
    _phase_completed(task_id, "baseline-clone", started)
    if not created:
        if deadline.exhausted():
            raise RealisticTaskPackError(f"{legacy._TASK_BUDGET_REASON} during baseline clone")
        raise RealisticTaskPackError("trusted baseline clone did not create a fresh TEST")
    deadline.require_remaining("baseline clone")

    started = _phase_started(task_id, "seed-targeted-load")
    scope = OperationScope.partial((ResourceRef.from_target(target),))
    load_controls = deadline.operation_controls(base_controls, "seed load")
    loaded = await session.recovery.mcp.load_changes(
        (legacy._target_root_source_path(target_path), SourcePath(target_path)),
        scope,
        load_controls,
    )
    _phase_completed(task_id, "seed-targeted-load", started)
    if loaded.status is not OperationStatus.SUCCEEDED:
        if deadline.exhausted():
            raise RealisticTaskPackError(f"{legacy._TASK_BUDGET_REASON} during seed load")
        raise RealisticTaskPackError(
            "seeded benchmark object could not be loaded into baseline TEST "
            f"({legacy._operation_failure_details(loaded)})"
        )
    deadline.require_remaining("seed load")

    started = _phase_started(task_id, "seed-UpdateDBCfg")
    cli = OneCCliAdapter(
        OneCCliSettings(
            infobase_path=session.environment.infobase_path,
            evidence_root=session.paths.evidence_root / "seed-update",
            executable=session.environment.settings.onec_executable,
            disposable_test_infobase=True,
            configuration_check_profile=configuration_check_profile_for_source_origin(
                config.source_origin
            ),
        )
    )
    update_controls = deadline.operation_controls(base_controls, "seed UpdateDBCfg")
    updated = await cli.update_database(update_controls)
    _phase_completed(task_id, "seed-UpdateDBCfg", started)
    if updated.status is not OperationStatus.SUCCEEDED:
        if deadline.exhausted():
            raise RealisticTaskPackError(f"{legacy._TASK_BUDGET_REASON} during seed UpdateDBCfg")
        raise RealisticTaskPackError(
            f"seeded benchmark TEST failed UpdateDBCfg ({legacy._operation_failure_details(updated)})"
        )
    deadline.require_remaining("seed UpdateDBCfg")

    if bootstrap_task_extension:
        await _bootstrap_task_extension(session, deadline, base_controls, task_id)

    try:
        reused_enterprise = _reuse_luna_enterprise_bootstrap(session.environment.settings.run_root)
    except (OSError, RuntimeError) as exc:
        raise RealisticTaskPackError("Luna Enterprise bootstrap cache reuse failed") from exc
    if reused_enterprise:
        deadline.require_remaining("Enterprise runtime reuse")

    enterprise = session.enterprise
    if enterprise is None:
        raise RealisticTaskPackError("Enterprise acceptance adapter is unavailable")
    started = _phase_started(task_id, "enterprise-runtime-preparation")
    enterprise_controls = deadline.operation_controls(
        base_controls,
        "Enterprise runtime preparation",
    )
    prepared = await enterprise.prepare_runtime(enterprise_controls)
    _phase_completed(task_id, "enterprise-runtime-preparation", started)
    if prepared is not None:
        if deadline.exhausted():
            raise RealisticTaskPackError(
                f"{legacy._TASK_BUDGET_REASON} during Enterprise runtime preparation"
            )
        raise RealisticTaskPackError(
            f"Enterprise runtime preparation failed ({prepared.outcome.value})"
        )
    deadline.require_remaining("Enterprise runtime preparation")


async def _execute_task_session(
    task: Mapping[str, Any],
    config: LocalRuntimeConfig,
    pristine: Mapping[str, str],
    content_paths: Sequence[str],
    ledger: PaidBudgetLedger,
    session: LocalRuntimeSession,
    verifier_root: Path,
    workspace_root: Path,
    seeded: Mapping[str, str],
    seed: _SeedMutation,
    deadline: legacy._TaskDeadline,
    task_id: str,
    family: str,
    target_path: str,
    target: Any,
    protected: tuple[ProtectedRepositorySnapshot, ...],
) -> tuple[legacy.RealisticTaskRecord, bool]:
    with activate_paid_budget(ledger, task_id):
        telemetry: legacy.SessionTelemetry = legacy.instrument_local_session(session)
        discovery: DiscoveryTelemetry = instrument_realistic_discovery(session)
        started = _phase_started(task_id, "runtime-session")
        try:
            result = await legacy._run_with_wall_budget(session, deadline)
        finally:
            _phase_completed(task_id, "runtime-session", started)

    finalization_error: str | None = None
    final_payload: dict[str, object] = {}
    try:
        finalization = session.finalize(result)
        final_payload = finalization.report.to_dict()
    except Exception as exc:  # noqa: BLE001
        finalization_error = f"product final report failed: {type(exc).__name__}"

    discovered_resources, plan_reporting_error = legacy._load_discovered_resources(session)
    selected_count = len(discovered_resources)
    close_error = await legacy._close_session(session)

    verification_started = perf_counter()
    if deadline.exhausted():
        current: dict[str, str] = {}
        workspace_snapshot_error = f"{legacy._TASK_BUDGET_REASON} before workspace snapshot"
    else:
        current, workspace_snapshot_error = legacy._snapshot_workspace(
            workspace_root, content_paths
        )
    workspace_oracle = _workspace_oracle(config.change_mode, pristine, seeded)
    exact = legacy._compare_snapshots(workspace_oracle, current)

    if deadline.exhausted():
        independent_passed = False
        independent_reason = f"{legacy._TASK_BUDGET_REASON} before independent verification"
    else:
        remaining = deadline.require_remaining("independent verification")
        verification_config = config.with_overrides(
            operation_timeout_seconds=min(config.operation_timeout_seconds, remaining)
        )
        try:
            started = _phase_started(task_id, "independent-verification")
            async with asyncio.timeout(remaining):
                verifier = (
                    verify_task_infobase
                    if config.change_mode is ChangeMode.DIRECT
                    else verify_task_extension_infobase
                )
                independent_passed, independent_reason = await verifier(
                    verification_config,
                    session,
                    verifier_root,
                    pristine,
                    target_path,
                    target,
                )
            _phase_completed(task_id, "independent-verification", started)
        except TimeoutError:
            independent_passed = False
            independent_reason = f"{legacy._TASK_BUDGET_REASON} during independent verification"
        except Exception as exc:  # noqa: BLE001
            independent_passed = False
            independent_reason = f"independent verifier failed: {type(exc).__name__}"

    protection_ok = True
    protection_error: str | None = None
    try:
        for snapshot in protected:
            legacy.verify_protected_repository(snapshot)
    except Exception as exc:  # noqa: BLE001
        protection_ok = False
        protection_error = f"protected repository changed during task: {type(exc).__name__}"
    verification_seconds = max(0.0, perf_counter() - verification_started)

    product_completed = (
        result.state.status is legacy.TaskStatus.COMPLETED and not result.runtime_blocked
    )
    logical_verified = (
        product_completed
        and exact.exact
        and independent_passed
        and protection_ok
        and finalization_error is None
        and plan_reporting_error is None
        and close_error is None
    )

    if config.change_mode is ChangeMode.DIRECT:
        changed_resources = legacy._changed_paths(seeded, current)
        allowed = frozenset(legacy._required_strings(task, "allowed_paths"))
        unrelated = sum(path not in allowed for path in changed_resources)
    else:
        changed_resources = _reported_changed_resources(final_payload)
        unrelated = sum(
            not _extension_change_in_target_scope(path, target_path) for path in changed_resources
        )
    attempts = len(result.state.attempts)

    cleanup_ok = _cleanup_shared_session(session, seed)
    wall_seconds = deadline.elapsed()
    budget_exhausted = wall_seconds >= deadline.max_seconds
    verified = logical_verified and cleanup_ok and not budget_exhausted
    reasons = legacy._failure_reasons(
        result,
        exact.changed,
        exact.missing,
        exact.unexpected,
        workspace_snapshot_error,
        independent_reason,
        protection_error,
        finalization_error,
        plan_reporting_error,
        close_error,
        budget_exhausted=budget_exhausted,
        cleanup_ok=cleanup_ok,
    )
    category = legacy._failure_category(
        result,
        verified,
        exact.exact,
        independent_passed,
        independent_reason,
        protection_ok=protection_ok,
        close_error=close_error,
        budget_exhausted=budget_exhausted,
        cleanup_ok=cleanup_ok,
    )
    model_usage = legacy._task_model_usage_kwargs(config, telemetry, final_payload)

    base_record = legacy.TaskBenchmarkRecord(
        task_id=task_id,
        family=family,
        outcome="verified-pass" if verified else "failed",
        terminal_state=result.state.status.value,
        verified_pass=verified,
        first_attempt_pass=verified and attempts == 1,
        recovery_pass=False,
        attempts=attempts,
        retries=max(0, attempts - 1),
        planner_model_turns=telemetry.planner_model_turns,
        model_turns=telemetry.model.turns,
        **model_usage,
        discovered_resources=discovered_resources,
        changed_resources=changed_resources,
        unrelated_change_count=unrelated,
        full_configuration_round_trips=telemetry.tools.full_configuration_round_trips,
        dump_operations=telemetry.tools.count(CapabilityName.DUMP_OBJECTS),
        full_dump_operations=telemetry.tools.full_count(CapabilityName.DUMP_OBJECTS),
        load_operations=telemetry.tools.count(CapabilityName.LOAD_CHANGES),
        full_load_operations=telemetry.tools.full_count(CapabilityName.LOAD_CHANGES),
        designer_operations=telemetry.tools.count(CapabilityName.CHECK_CONFIGURATION),
        database_update_operations=telemetry.tools.count(CapabilityName.UPDATE_DATABASE),
        enterprise_operations=telemetry.tools.count(CapabilityName.RUN_TEST),
        dump_seconds=telemetry.tools.duration(CapabilityName.DUMP_OBJECTS),
        load_seconds=telemetry.tools.duration(CapabilityName.LOAD_CHANGES),
        designer_seconds=telemetry.tools.duration(CapabilityName.CHECK_CONFIGURATION),
        database_update_seconds=telemetry.tools.duration(CapabilityName.UPDATE_DATABASE),
        enterprise_seconds=telemetry.tools.duration(CapabilityName.RUN_TEST),
        wall_seconds=wall_seconds,
        independent_verification_seconds=verification_seconds,
        cleanup_succeeded=cleanup_ok,
        human_interventions=int(result.state.status is legacy.TaskStatus.NEEDS_HUMAN),
        protected_repository_intact=protection_ok,
        failure_category=category,
        failure_reasons=reasons,
        fault_profile=None,
        fault_injected=False,
    )
    discovery_metrics = legacy.RealisticDiscoveryMetrics(
        candidate_count=discovery.candidate_count,
        selected_resource_count=selected_count,
        snippet_count=discovery.snippet_count,
        context_bytes=discovery.context_bytes,
        estimated_context_tokens=discovery.estimated_context_tokens,
        truncated=discovery.truncated,
    )
    record = legacy.RealisticTaskRecord(
        base_record,
        discovery_metrics,
        len(changed_resources),
        legacy.performance_cliffs(base_record, discovery_metrics, legacy.PERFORMANCE_CLIFFS),
        multi_attempt_success=verified and attempts > 1,
    )
    return record, cleanup_ok


__all__ = ["run_realistic_benchmark"]
