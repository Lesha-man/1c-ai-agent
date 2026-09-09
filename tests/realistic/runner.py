from __future__ import annotations

import asyncio
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any, TypedDict, cast

from agent.change_policy import ChangeMode
from agent.runtime import RuntimeRunResult
from agent.runtime_store import MutationWindowStatus
from agent.state import BlockerKind, TaskStatus
from integrations.effective_configuration import cleanup_existing_extension_snapshot
from integrations.local_runtime import LocalRuntimeSession, create_new_local_session
from integrations.local_runtime_config import LocalRuntimeConfig
from integrations.onec_cli import (
    ConfigurationCheckProfile,
    OneCCliAdapter,
    OneCCliSettings,
    configuration_check_profile_for_source_origin,
)
from tests.golden.benchmark import TaskBenchmarkRecord
from tests.golden.instrumentation import SessionTelemetry, instrument_local_session
from tests.golden.live_runner import (
    _benchmark_task_model_stages,
    _create_output_root,
    _platform_file_version,
    _require_product_platform,
)
from tests.golden.paid_budget import PaidBudgetLedger, PaidModelBudget, activate_paid_budget
from tests.golden.protection import (
    ProtectedRepositorySnapshot,
    snapshot_protected_repository,
    verify_protected_repository,
)
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    OperationControls,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)

from .benchmark import (
    RealisticBenchmarkReport,
    RealisticDiscoveryMetrics,
    RealisticTaskRecord,
    follow_up_candidates,
    performance_cliffs,
    persist_report,
)
from .instrumentation import DiscoveryTelemetry, instrument_realistic_discovery
from .private_tasks import (
    BENCHMARK_ID,
    BENCHMARK_VERSION,
    PERFORMANCE_CLIFFS,
    PrivateSourceIndex,
    RealisticTaskPackError,
    TreeComparison,
    compare_snapshot,
    derive_tasks,
    materialize_seeded_task,
    prepare_source,
    snapshot_tree,
)
from .verification import (
    TEST_ORACLE_MISMATCH_REASON,
    configuration_target,
    verify_task_infobase,
)

_MIN_SCORED_TASKS = 5
_PRODUCT_TASK_PREFIX = "realistic-"
_MAX_PROVISIONING_DETAIL_CHARS = 2048
_MAX_PROVISIONING_DIAGNOSTICS = 3
_MAX_PROVISIONING_MESSAGE_CHARS = 512
_TASK_BUDGET_REASON = "realistic task end-to-end wall-time budget exhausted"


class _TaskModelUsageKwargs(TypedDict):
    model_input_tokens: int | None
    model_output_tokens: int | None
    model_total_tokens: int | None
    model_cost_usd: float | None
    model_cached_input_tokens: int | None
    model_cache_write_tokens: int | None
    model_reasoning_output_tokens: int | None
    model_stages: dict[str, object] | None


@dataclass(frozen=True, slots=True)
class RealisticBenchmarkResult:
    report: RealisticBenchmarkReport
    json_report: Path
    text_report: Path


@dataclass(frozen=True, slots=True)
class _TaskDeadline:
    started_at: float
    max_seconds: float

    @classmethod
    def start(cls, max_seconds: float) -> _TaskDeadline:
        if max_seconds <= 0:
            raise RealisticTaskPackError("realistic task wall-time budget must be positive")
        return cls(perf_counter(), max_seconds)

    def elapsed(self) -> float:
        return max(0.0, perf_counter() - self.started_at)

    def remaining(self) -> float:
        return max(0.0, self.max_seconds - self.elapsed())

    def exhausted(self) -> bool:
        return self.remaining() <= 0.0

    def require_remaining(self, phase: str) -> float:
        remaining = self.remaining()
        if remaining <= 0.0:
            raise RealisticTaskPackError(f"{_TASK_BUDGET_REASON} during {phase}")
        return remaining

    def operation_controls(
        self,
        base: OperationControls,
        phase: str,
    ) -> OperationControls:
        remaining = self.require_remaining(phase)
        timeout = (
            remaining
            if base.timeout_seconds is None
            else min(float(base.timeout_seconds), remaining)
        )
        return OperationControls(
            timeout_seconds=timeout,
            deadline=base.deadline,
            cancellation=base.cancellation,
        )


def utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _bounded_provisioning_text(value: object) -> str:
    text = " ".join(str(value).split())
    if len(text) <= _MAX_PROVISIONING_MESSAGE_CHARS:
        return text
    return text[: _MAX_PROVISIONING_MESSAGE_CHARS - 3] + "..."


def _operation_failure_details(result: Any) -> str:
    parts = [f"status={result.status.value}"]
    failure = getattr(result, "failure", None)
    if failure is not None:
        parts.extend(
            (
                f"failure={failure.kind.value}",
                f"retryability={failure.retryability.value}",
                f"mutation_state={failure.mutation_state.value}",
                f"message={_bounded_provisioning_text(failure.message)}",
            )
        )
    diagnostics = tuple(getattr(result, "diagnostics", ()))[:_MAX_PROVISIONING_DIAGNOSTICS]
    for diagnostic in diagnostics:
        parts.append(
            "diagnostic="
            f"{_bounded_provisioning_text(diagnostic.code)}: "
            f"{_bounded_provisioning_text(diagnostic.message)}"
        )
    return "; ".join(parts)[:_MAX_PROVISIONING_DETAIL_CHARS]


def _task_model_usage_kwargs(
    config: LocalRuntimeConfig,
    telemetry: SessionTelemetry,
    final_payload: dict[str, object],
) -> _TaskModelUsageKwargs:
    input_tokens, output_tokens, total_tokens, cost_usd = telemetry.model.usage()
    cached_input_tokens, cache_write_tokens, reasoning_output_tokens = telemetry.model.cache_usage()
    return {
        "model_input_tokens": input_tokens,
        "model_output_tokens": output_tokens,
        "model_total_tokens": total_tokens,
        "model_cost_usd": cost_usd,
        "model_cached_input_tokens": cached_input_tokens,
        "model_cache_write_tokens": cache_write_tokens,
        "model_reasoning_output_tokens": reasoning_output_tokens,
        "model_stages": _benchmark_task_model_stages(config, telemetry, final_payload),
    }


def _target_root_source_path(target_path: str) -> SourcePath:
    path = SourcePath(target_path)
    parts = path.value.split("/")
    if len(parts) < 2:
        raise RealisticTaskPackError("task target path is not inside a metadata object")
    name = parts[1]
    if name.casefold().endswith(".xml"):
        if len(parts) != 2:
            raise RealisticTaskPackError("task metadata root path has unexpected descendants")
        return SourcePath(f"{parts[0]}/{name}")
    return SourcePath(f"{parts[0]}/{name}.xml")


def _require_bound_source_check_profile(
    config: LocalRuntimeConfig,
    *,
    source_profile: str,
    source_cf_sha256: str,
) -> None:
    expected_origin = f"private-profile:{source_profile}"
    if (
        config.source_origin != expected_origin
        or config.source_revision != source_cf_sha256
        or config.configuration_check_profile is not ConfigurationCheckProfile.SERVER
        or configuration_check_profile_for_source_origin(config.source_origin)
        is not ConfigurationCheckProfile.SERVER
    ):
        raise RealisticTaskPackError(
            "trusted realistic source identity is not bound to its baseline check profile"
        )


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
) -> RealisticBenchmarkResult:
    profile = _source_profile(source_profile)
    cf_sha256 = _source_hash(source_cf_sha256)
    _require_bound_source_check_profile(
        base_config,
        source_profile=profile,
        source_cf_sha256=cf_sha256,
    )
    source = prepare_source(source_checkout)
    source_root = source.root
    baseline = _require_baseline_infobase(baseline_infobase)
    tasks = derive_tasks(source)
    content_paths = tuple(str(task["target_path"]) for task in tasks)
    pristine = snapshot_tree(source, content_paths=content_paths)
    output = _create_output_root(output_root)
    executable = _require_product_platform(base_config, "8.3.27")
    platform_version = _platform_file_version(executable)
    protected = (
        snapshot_protected_repository(),
        snapshot_protected_repository(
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
    records: list[RealisticTaskRecord] = []
    cleanup_ok = True
    for raw_task in tasks:
        task = cast(Mapping[str, Any], raw_task)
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
        if ledger.exhausted:
            break

    source_clean = False
    try:
        source_clean = compare_snapshot(pristine, source_root).exact
    except RealisticTaskPackError:
        source_clean = False

    protected_ok = True
    try:
        for snapshot in protected:
            verify_protected_repository(snapshot)
    except Exception:  # noqa: BLE001
        protected_ok = False

    gates = {
        "source-preflight": True,
        "minimum-five-scored-tasks": len(records) >= _MIN_SCORED_TASKS,
        "model-dispatch-observed": ledger.dispatched_calls > 0,
        "paid-budget-not-exhausted": not ledger.exhausted,
        "paid-budget-not-refused": ledger.prevented_calls == 0,
        "paid-budget-reservations-settled": ledger.snapshot()["open_reservations"] == 0,
        "owned-cleanup": cleanup_ok,
        "protected-repository": protected_ok,
        "private-source-clean": source_clean,
    }
    report = RealisticBenchmarkReport(
        benchmark_id=BENCHMARK_ID,
        benchmark_version=BENCHMARK_VERSION,
        product_commit=_product_sha(product_commit),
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
            "performance_cliffs": dict(PERFORMANCE_CLIFFS),
        },
        tasks=tuple(records),
        harness_gates=gates,
        follow_up_candidates=follow_up_candidates(records),
    )
    json_report, text_report = persist_report(output, report)
    return RealisticBenchmarkResult(report, json_report, text_report)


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
) -> tuple[RealisticTaskRecord, bool]:
    task_id = _required_string(task, "task_id")
    family = _required_string(task, "family")
    goal = _required_string(task, "request")
    target_path = _required_string(task, "target_path")
    budget = _required_mapping(task, "budget")
    max_attempts = _required_int(budget, "max_attempts")
    max_seconds = _required_float(budget, "max_seconds")
    deadline = _TaskDeadline.start(max_seconds)

    source_root = source.root
    target = configuration_target(source_root, target_path)
    task_root = output_root / "tasks" / task_id
    workspace_root = task_root / "workspace"
    runtime_root = task_root / "runtime"
    verifier_root = task_root / "verifier"
    task_root.mkdir(parents=True, exist_ok=False)
    verifier_root.mkdir()
    runtime_root.mkdir()
    seeded_target = materialize_seeded_task(
        source,
        task,
        workspace_root,
        timeout_seconds=deadline.require_remaining("source materialization"),
    )
    deadline.require_remaining("source materialization")
    seeded = dict(pristine)
    seeded[target_path] = seeded_target

    initial_remaining = deadline.require_remaining("session initialization")
    config = base_config.with_overrides(
        workspace_root=workspace_root,
        task_root=runtime_root,
        max_attempts=max_attempts,
        change_mode=ChangeMode.DIRECT,
        model_timeout_seconds=min(base_config.model_timeout_seconds, initial_remaining),
        operation_timeout_seconds=min(base_config.operation_timeout_seconds, initial_remaining),
    )
    session = create_new_local_session(
        config,
        task_id=_PRODUCT_TASK_PREFIX + task_id,
        goal=goal,
        now=utc_now(),
    )
    try:
        deadline.require_remaining("session initialization")
        await _prepare_task_environment(
            session,
            config,
            baseline_infobase,
            target_path,
            target,
            deadline,
        )
        return await _execute_task_session(
            task,
            config,
            pristine,
            content_paths,
            ledger,
            session,
            verifier_root,
            workspace_root,
            seeded,
            deadline,
            task_id,
            family,
            target_path,
            target,
            protected,
        )
    except BaseException as exc:
        await _cleanup_aborted_session(session, exc)
        raise


async def _prepare_task_environment(
    session: LocalRuntimeSession,
    config: LocalRuntimeConfig,
    baseline_infobase: Path,
    target_path: str,
    target: ConfigurationTarget,
    deadline: _TaskDeadline | None = None,
) -> None:
    base_controls = config.runtime_controls.operation
    clone_controls = (
        base_controls
        if deadline is None
        else deadline.operation_controls(base_controls, "baseline clone")
    )
    created = await session.environment.clone_from_baseline(baseline_infobase, clone_controls)
    if not created:
        if deadline is not None and deadline.exhausted():
            raise RealisticTaskPackError(f"{_TASK_BUDGET_REASON} during baseline clone")
        raise RealisticTaskPackError("trusted baseline clone did not create a fresh TEST")
    if deadline is not None:
        deadline.require_remaining("baseline clone")

    scope = OperationScope.partial((ResourceRef.from_target(target),))
    load_controls = (
        base_controls
        if deadline is None
        else deadline.operation_controls(base_controls, "seed load")
    )
    loaded = await session.recovery.mcp.load_changes(
        (_target_root_source_path(target_path), SourcePath(target_path)),
        scope,
        load_controls,
    )
    if loaded.status is not OperationStatus.SUCCEEDED:
        if deadline is not None and deadline.exhausted():
            raise RealisticTaskPackError(f"{_TASK_BUDGET_REASON} during seed load")
        raise RealisticTaskPackError(
            "seeded benchmark object could not be loaded into baseline TEST "
            f"({_operation_failure_details(loaded)})"
        )
    if deadline is not None:
        deadline.require_remaining("seed load")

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
    update_controls = (
        base_controls
        if deadline is None
        else deadline.operation_controls(base_controls, "seed UpdateDBCfg")
    )
    updated = await cli.update_database(update_controls)
    if updated.status is not OperationStatus.SUCCEEDED:
        if deadline is not None and deadline.exhausted():
            raise RealisticTaskPackError(f"{_TASK_BUDGET_REASON} during seed UpdateDBCfg")
        raise RealisticTaskPackError(
            f"seeded benchmark TEST failed UpdateDBCfg ({_operation_failure_details(updated)})"
        )
    if deadline is not None:
        deadline.require_remaining("seed UpdateDBCfg")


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
    deadline: _TaskDeadline,
    task_id: str,
    family: str,
    target_path: str,
    target: Any,
    protected: tuple[ProtectedRepositorySnapshot, ...],
) -> tuple[RealisticTaskRecord, bool]:
    with activate_paid_budget(ledger, task_id):
        telemetry: SessionTelemetry = instrument_local_session(session)
        discovery: DiscoveryTelemetry = instrument_realistic_discovery(session)
        result = await _run_with_wall_budget(session, deadline)

    finalization_error: str | None = None
    final_payload: dict[str, object] = {}
    try:
        finalization = session.finalize(result)
        final_payload = finalization.report.to_dict()
    except Exception as exc:  # noqa: BLE001
        finalization_error = f"product final report failed: {type(exc).__name__}"

    discovered_resources, plan_reporting_error = _load_discovered_resources(session)
    selected_count = len(discovered_resources)
    close_error = await _close_session(session)

    verification_started = perf_counter()
    workspace_snapshot_error: str | None
    if deadline.exhausted():
        current: dict[str, str] = {}
        workspace_snapshot_error = f"{_TASK_BUDGET_REASON} before workspace snapshot"
    else:
        current, workspace_snapshot_error = _snapshot_workspace(workspace_root, content_paths)
    exact = _compare_snapshots(pristine, current)

    independent_reason: str | None
    if deadline.exhausted():
        independent_passed = False
        independent_reason = f"{_TASK_BUDGET_REASON} before independent verification"
    else:
        remaining = deadline.require_remaining("independent verification")
        verification_config = config.with_overrides(
            operation_timeout_seconds=min(config.operation_timeout_seconds, remaining)
        )
        try:
            async with asyncio.timeout(remaining):
                independent_passed, independent_reason = await verify_task_infobase(
                    verification_config,
                    session,
                    verifier_root,
                    pristine,
                    target_path,
                    target,
                )
        except TimeoutError:
            independent_passed = False
            independent_reason = f"{_TASK_BUDGET_REASON} during independent verification"
        except Exception as exc:  # noqa: BLE001
            independent_passed = False
            independent_reason = f"independent verifier failed: {type(exc).__name__}"

    protection_ok = True
    protection_error: str | None = None
    try:
        for snapshot in protected:
            verify_protected_repository(snapshot)
    except Exception as exc:  # noqa: BLE001
        protection_ok = False
        protection_error = f"protected repository changed during task: {type(exc).__name__}"
    verification_seconds = max(0.0, perf_counter() - verification_started)

    product_completed = result.state.status is TaskStatus.COMPLETED and not result.runtime_blocked
    logical_verified = (
        product_completed
        and exact.exact
        and independent_passed
        and protection_ok
        and finalization_error is None
        and plan_reporting_error is None
        and close_error is None
    )

    changed_resources = _changed_paths(seeded, current)
    allowed = frozenset(_required_strings(task, "allowed_paths"))
    unrelated = sum(path not in allowed for path in changed_resources)
    attempts = len(result.state.attempts)

    cleanup_ok = _cleanup_session_owned(session)
    if cleanup_ok and logical_verified and not deadline.exhausted():
        try:
            shutil.rmtree(workspace_root)
        except OSError:
            cleanup_ok = False

    wall_seconds = deadline.elapsed()
    budget_exhausted = wall_seconds >= deadline.max_seconds
    verified = logical_verified and cleanup_ok and not budget_exhausted
    reasons = _failure_reasons(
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
    category = _failure_category(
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
    model_usage = _task_model_usage_kwargs(config, telemetry, final_payload)

    base_record = TaskBenchmarkRecord(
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
        human_interventions=int(result.state.status is TaskStatus.NEEDS_HUMAN),
        protected_repository_intact=protection_ok,
        failure_category=category,
        failure_reasons=reasons,
        fault_profile=None,
        fault_injected=False,
    )
    discovery_metrics = RealisticDiscoveryMetrics(
        candidate_count=discovery.candidate_count,
        selected_resource_count=selected_count,
        snippet_count=discovery.snippet_count,
        context_bytes=discovery.context_bytes,
        estimated_context_tokens=discovery.estimated_context_tokens,
        truncated=discovery.truncated,
    )
    record = RealisticTaskRecord(
        base_record,
        discovery_metrics,
        len(changed_resources),
        performance_cliffs(base_record, discovery_metrics, PERFORMANCE_CLIFFS),
        multi_attempt_success=verified and attempts > 1,
    )
    return record, cleanup_ok


async def _run_with_wall_budget(
    session: LocalRuntimeSession,
    deadline: _TaskDeadline,
) -> RuntimeRunResult:
    remaining = deadline.remaining()
    if remaining <= 0.0:
        return _budget_exhausted_result(session)
    try:
        async with asyncio.timeout(remaining):
            return await session.run(now=utc_now)
    except TimeoutError:
        return _budget_exhausted_result(session)


def _budget_exhausted_result(session: LocalRuntimeSession) -> RuntimeRunResult:
    state = session.store.load_state()
    return RuntimeRunResult(
        state,
        _TASK_BUDGET_REASON,
        ambiguous_mutation=(
            session.store.mutation_window_status() is MutationWindowStatus.AMBIGUOUS
        ),
        runtime_blocked=True,
    )


async def _close_session(session: LocalRuntimeSession) -> str | None:
    try:
        await session.close()
    except Exception as exc:  # noqa: BLE001
        return f"product provider close failed: {type(exc).__name__}"
    return None


async def _cleanup_aborted_session(
    session: LocalRuntimeSession,
    failure: BaseException,
) -> None:
    try:
        close_error = await asyncio.shield(_close_session(session))
        if close_error:
            failure.add_note(close_error)
    finally:
        if not _cleanup_session_owned(session):
            failure.add_note("owned cleanup also failed")


def _cleanup_session_owned(session: LocalRuntimeSession) -> bool:
    ok = True
    try:
        if session.environment.settings.run_root.exists():
            session.environment.cleanup()
    except Exception:  # noqa: BLE001
        ok = False
    try:
        session.workspace.cleanup()
    except Exception:  # noqa: BLE001
        ok = False
    effective_root = session.paths.effective_extension_source_root
    try:
        if effective_root is not None and (effective_root.exists() or effective_root.is_symlink()):
            cleanup_existing_extension_snapshot(effective_root)
            if effective_root.exists() or effective_root.is_symlink():
                ok = False
    except Exception:  # noqa: BLE001
        ok = False
    return ok


def _failure_category(
    result: RuntimeRunResult,
    verified: bool,
    source_exact: bool,
    independent_passed: bool,
    independent_reason: str | None = None,
    *,
    protection_ok: bool = True,
    close_error: str | None = None,
    budget_exhausted: bool = False,
    cleanup_ok: bool = True,
) -> str:
    if verified:
        return "none"
    if not protection_ok:
        return "safety-boundary"
    if budget_exhausted or not cleanup_ok:
        return "benchmark-environment"
    if close_error is not None:
        return "upstream-tool"
    blocker = result.state.blocker
    if result.state.status is TaskStatus.UNSUPPORTED or (
        blocker is not None and blocker.kind is BlockerKind.UNSUPPORTED_CAPABILITY
    ):
        return "unsupported-breadth"
    if result.state.status is TaskStatus.NEEDS_HUMAN:
        if blocker is not None and blocker.kind is BlockerKind.SAFETY_BOUNDARY:
            return "safety-boundary"
        return "needs-human"
    if blocker is not None and blocker.kind is BlockerKind.EXTERNAL_DEPENDENCY:
        return "upstream-tool"
    if blocker is not None and blocker.kind is BlockerKind.MISSING_PREREQUISITE:
        return "benchmark-environment"
    reason = result.reason.casefold()
    if (
        result.state.status is TaskStatus.CANCELLED
        or "disposable test environment setup failed" in reason
        or "1c executable" in reason
        or "wall-time budget exhausted" in reason
        or "paid-model budget" in reason
    ):
        return "benchmark-environment"
    if result.state.status is not TaskStatus.COMPLETED or result.runtime_blocked:
        return "product-bug"
    if source_exact and independent_reason == TEST_ORACLE_MISMATCH_REASON:
        return "product-bug"
    if source_exact and not independent_passed:
        return "upstream-tool"
    return "product-bug"


def _failure_reasons(
    result: RuntimeRunResult,
    changed: tuple[str, ...],
    missing: tuple[str, ...],
    unexpected: tuple[str, ...],
    workspace_snapshot_error: str | None,
    independent_reason: str | None,
    protection_error: str | None,
    finalization_error: str | None,
    plan_reporting_error: str | None,
    close_error: str | None,
    *,
    budget_exhausted: bool = False,
    cleanup_ok: bool = True,
) -> tuple[str, ...]:
    reasons: list[str] = []
    if result.state.status is not TaskStatus.COMPLETED or result.runtime_blocked:
        reasons.append(result.reason[:1024])
    if changed:
        reasons.append("source differs from private oracle: " + ", ".join(changed[:20]))
    if missing:
        reasons.append("source files missing: " + ", ".join(missing[:20]))
    if unexpected:
        reasons.append("unexpected source files: " + ", ".join(unexpected[:20]))
    if workspace_snapshot_error:
        reasons.append(workspace_snapshot_error)
    if independent_reason:
        reasons.append(independent_reason)
    if protection_error:
        reasons.append(protection_error)
    if finalization_error:
        reasons.append(finalization_error)
    if plan_reporting_error:
        reasons.append(plan_reporting_error)
    if close_error:
        reasons.append(close_error)
    if budget_exhausted:
        reasons.append(_TASK_BUDGET_REASON)
    if not cleanup_ok:
        reasons.append("owned cleanup failed")
    return tuple(dict.fromkeys(reasons))


def _load_discovered_resources(
    session: LocalRuntimeSession,
) -> tuple[tuple[str, ...], str | None]:
    try:
        plan = session.store.load_plan()
        if plan is None:
            return (), "product plan report is unavailable"
        resources = tuple(sorted({item.reference for item in plan.resources}))
        return resources, None
    except Exception as exc:  # noqa: BLE001
        return (), f"product plan report failed: {type(exc).__name__}"


def _snapshot_workspace(
    root: Path,
    content_paths: Sequence[str],
) -> tuple[dict[str, str], str | None]:
    try:
        return snapshot_tree(root, content_paths=content_paths), None
    except RealisticTaskPackError as exc:
        return {}, f"workspace snapshot failed: {type(exc).__name__}"


def _compare_snapshots(
    expected: Mapping[str, str],
    actual: Mapping[str, str],
) -> TreeComparison:
    expected_keys = set(expected)
    actual_keys = set(actual)
    shared = expected_keys & actual_keys
    return TreeComparison(
        changed=tuple(sorted(path for path in shared if expected[path] != actual[path])),
        missing=tuple(sorted(expected_keys - actual_keys)),
        unexpected=tuple(sorted(actual_keys - expected_keys)),
    )


def _changed_paths(before: Mapping[str, str], after: Mapping[str, str]) -> tuple[str, ...]:
    return tuple(
        sorted(path for path in set(before) | set(after) if before.get(path) != after.get(path))
    )


def _require_baseline_infobase(path: Path) -> Path:
    try:
        root = path.resolve(strict=True)
    except OSError as exc:
        raise RealisticTaskPackError("trusted baseline TEST infobase is unavailable") from exc
    if not root.is_dir() or root.is_symlink():
        raise RealisticTaskPackError("trusted baseline TEST infobase must be a real directory")
    data = root / "1Cv8.1CD"
    if not data.is_file() or data.is_symlink():
        raise RealisticTaskPackError("trusted baseline TEST is missing 1Cv8.1CD")
    return root


def _product_sha(value: str) -> str:
    sha = value.strip().casefold()
    if len(sha) != 40 or any(char not in "0123456789abcdef" for char in sha):
        raise ValueError("product_commit must be a full lowercase Git SHA")
    return sha


def _source_profile(value: str) -> str:
    profile = value.strip()
    if profile != "owner-real-cf":
        raise ValueError("realistic source profile must be the trusted owner-real-cf profile")
    return profile


def _source_hash(value: str) -> str:
    digest = value.strip().casefold()
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError("realistic CF hash must be lowercase SHA-256")
    return digest


def _required_mapping(value: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    item = value.get(name)
    if not isinstance(item, dict):
        raise RealisticTaskPackError(f"{name} must be an object")
    return cast(Mapping[str, Any], item)


def _required_string(value: Mapping[str, Any], name: str) -> str:
    item = value.get(name)
    if not isinstance(item, str) or not item.strip():
        raise RealisticTaskPackError(f"{name} must be a non-empty string")
    return item.strip()


def _required_strings(value: Mapping[str, Any], name: str) -> tuple[str, ...]:
    item = value.get(name)
    if (
        not isinstance(item, list)
        or not item
        or any(not isinstance(entry, str) or not entry.strip() for entry in item)
    ):
        raise RealisticTaskPackError(f"{name} must be a non-empty string array")
    return tuple(cast(str, entry).strip() for entry in item)


def _required_int(value: Mapping[str, Any], name: str) -> int:
    item = value.get(name)
    if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
        raise RealisticTaskPackError(f"{name} must be a positive integer")
    return item


def _required_float(value: Mapping[str, Any], name: str) -> float:
    item = value.get(name)
    if isinstance(item, bool) or not isinstance(item, (int, float)) or float(item) <= 0:
        raise RealisticTaskPackError(f"{name} must be a positive number")
    return float(item)


__all__ = [
    "RealisticBenchmarkResult",
    "run_realistic_benchmark",
    "utc_now",
]
