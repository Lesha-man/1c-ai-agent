from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any, cast

from agent.change_policy import ChangeMode
from agent.runtime import RuntimeRunResult
from agent.runtime_store import MutationWindowStatus
from agent.state import AttemptStatus, TaskStatus
from integrations.enterprise import (
    EnterpriseAcceptanceAdapter,
    LocalCc1cWebTestBackend,
    resolve_managed_form_scenario,
)
from integrations.local_runtime import LocalRuntimeSession, create_new_local_session
from integrations.local_runtime_config import LocalRuntimeConfig
from integrations.onec_cli import OneCCliAdapter, OneCCliSettings, resolve_onec_executable
from integrations.onec_docs import OneCOfficialDocsProvider
from integrations.onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools
from tools.forms import AddBoundInputFieldRequest, managed_form_test_scenario_id
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    OperationScope,
    OperationStatus,
    ResourceRef,
)
from tools.onec_docs import DocumentationStatus

from .benchmark import (
    BenchmarkError,
    BenchmarkReport,
    BenchmarkThresholds,
    TaskBenchmarkRecord,
    build_report,
    changed_paths_from_report,
    classify_failure,
    count_unrelated_changes,
    grade_workspace_semantics,
    persist_benchmark_report,
)
from .benchmark.dependencies import attest_dependency_materializations
from .documentation import DocumentationEvalGrade, grade_documentation_eval
from .instrumentation import SessionTelemetry, instrument_local_session
from .pack import ROOT, load_manifest, load_tasks, materialize_task, validate_pack
from .preparation import prepare_materialized_task
from .protection import (
    ProtectedRepositorySnapshot,
    snapshot_protected_repository,
    verify_protected_repository,
)
from .runtime_documentation import (
    DocumentationRuntimeTelemetry,
    instrument_runtime_documentation,
)

_PREDECLARED_FILE = "predeclared-thresholds.json"
_TASKS_DIR = "tasks"
_RUN_MANIFEST = ".golden-run.json"
_PRODUCT_TASK_PREFIX = "golden-"
_REPARSE_POINT = 0x400
_GIT_SHA = re.compile(r"^[0-9a-f]{40}$")
_PLATFORM_VERSION = re.compile(r"(?P<version>\d+\.\d+\.\d+)(?:\.\d+)?")
_MODEL_PROFILE_SCHEMA_VERSION = 3
_FORM_TASK_ID = "form-simple-control"
_FORM_EXTENSION_NAME = "OneCAITestExtension"
_FORM_EXTENSION_TEMPLATE = ROOT / "fixtures" / "onec" / "TestExtension"
_FORM_PATH = Path("Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml")


@dataclass(frozen=True, slots=True)
class IndependentVerification:
    passed: bool
    workspace_passed: bool
    designer_passed: bool
    enterprise_passed: bool
    seconds: float
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LiveBenchmarkResult:
    report: BenchmarkReport
    json_report: Path
    text_report: Path


def utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


async def run_product_alpha_benchmark(
    base_config: LocalRuntimeConfig,
    output_root: Path,
    *,
    product_commit: str | None = None,
    documentation_provider: OneCOfficialDocsProvider | None = None,
) -> LiveBenchmarkResult:
    """Run every currently eligible Golden task using the real local Product Alpha composition."""

    pack_report = validate_pack()
    manifest = load_manifest()
    thresholds = BenchmarkThresholds()
    commit = _product_commit(product_commit)
    dependencies = attest_dependency_materializations(
        skills_root=base_config.skills_root,
        mcp_root=base_config.mcp_root,
    )
    output = _create_output_root(output_root)
    executable = _require_product_platform(
        base_config,
        _required_string(manifest, "platform_version"),
    )
    platform_version = _platform_file_version(executable)
    protected = snapshot_protected_repository()
    _persist_predeclared(
        output,
        thresholds,
        product_commit=commit,
        platform_version=platform_version,
        pack_report=pack_report,
    )

    provider = documentation_provider or OneCOfficialDocsProvider()
    records: list[TaskBenchmarkRecord] = []
    tasks = tuple(task for task in load_tasks() if task.get("eligibility") == "supported")
    for task in tasks:
        records.append(
            await _run_task(
                cast(Mapping[str, Any], task),
                base_config,
                output,
                protected,
                provider,
                manifest_version=_required_string(manifest, "platform_version"),
            )
        )

    fixture = _required_mapping(manifest, "fixture")
    report = build_report(
        product_commit=commit,
        platform_version=platform_version,
        pack_id=_required_string(manifest, "pack_id"),
        pack_version=_required_string(manifest, "pack_version"),
        fixture_version=_required_string(fixture, "version"),
        model=_benchmark_model_config(base_config),
        skill_revision=dependencies.skill_revision,
        mcp_revision=dependencies.mcp_revision,
        controls={
            "max_cycles": base_config.max_cycles,
            "model_timeout_seconds": base_config.model_timeout_seconds,
            "operation_timeout_seconds": base_config.operation_timeout_seconds,
        },
        records=tuple(records),
        thresholds=thresholds,
    )
    json_report, text_report = persist_benchmark_report(output, report)
    return LiveBenchmarkResult(report, json_report, text_report)


def _benchmark_model_config(config: LocalRuntimeConfig) -> dict[str, object]:
    payload: dict[str, object] = {
        "provider": config.provider,
        "model": config.model,
        "reasoning_effort": config.reasoning_effort,
    }
    if config.schema_version >= _MODEL_PROFILE_SCHEMA_VERSION:
        payload["stages"] = {
            stage.value: {
                "provider": profile.provider,
                "model": profile.model,
                "reasoning_effort": profile.reasoning_effort,
            }
            for stage, profile in config.effective_model_profiles().items()
        }
    return payload



def _task_runtime_config(
    task_id: str,
    base_config: LocalRuntimeConfig,
    *,
    workspace_root: Path,
    runtime_root: Path,
    max_attempts: int,
) -> LocalRuntimeConfig:
    if task_id == _FORM_TASK_ID:
        if not _FORM_EXTENSION_TEMPLATE.is_dir():
            raise BenchmarkError("Golden managed-form extension template is unavailable")
        return base_config.with_overrides(
            workspace_root=workspace_root,
            task_root=runtime_root,
            max_attempts=max_attempts,
            change_mode=ChangeMode.EXTENSION_FIRST,
            allow_direct_fallback=False,
            extension_source_root=_FORM_EXTENSION_TEMPLATE,
            extension_name=_FORM_EXTENSION_NAME,
        )
    return base_config.with_overrides(
        workspace_root=workspace_root,
        task_root=runtime_root,
        max_attempts=max_attempts,
        change_mode=ChangeMode.DIRECT,
    )


async def _run_task(
    task: Mapping[str, Any],
    base_config: LocalRuntimeConfig,
    output_root: Path,
    protected: ProtectedRepositorySnapshot,
    provider: OneCOfficialDocsProvider,
    *,
    manifest_version: str,
) -> TaskBenchmarkRecord:
    task_id = _required_string(task, "task_id")
    family = _required_string(task, "family")
    request_text = _required_string(task, "request")
    task_root = output_root / _TASKS_DIR / task_id
    task_root.mkdir(parents=True, exist_ok=False)
    workspace_root = task_root / "workspace"
    runtime_root = task_root / "runtime"
    verifier_root = task_root / "verifier"
    verifier_root.mkdir()
    runtime_root.mkdir()
    materialize_task(task_id, workspace_root)
    prepare_materialized_task(
        task_id,
        workspace_root,
        skills_root=base_config.skills_root,
        python_executable=base_config.python_executable,
    )
    baseline = _read_tree(workspace_root)
    shutil.copy2(workspace_root / _RUN_MANIFEST, task_root / "prepared-run.json")

    budget = _required_mapping(task, "budget")
    max_attempts = _required_int(budget, "max_attempts")
    max_seconds = _required_float(budget, "max_seconds")
    task_config = _task_runtime_config(
        task_id,
        base_config,
        workspace_root=workspace_root,
        runtime_root=runtime_root,
        max_attempts=max_attempts,
    )
    session = create_new_local_session(
        task_config,
        task_id=_PRODUCT_TASK_PREFIX + task_id,
        goal=request_text,
        now=utc_now(),
        documentation_provider=provider,
    )
    started = perf_counter()
    fault_profile = task.get("fault_profile")
    if fault_profile is not None and not isinstance(fault_profile, str):
        try:
            await _close_session(session)
        finally:
            _cleanup_product_owned(session, workspace_root)
        raise BenchmarkError(f"Golden task {task_id} fault_profile is malformed")
    telemetry = instrument_local_session(session, fault_profile=fault_profile)
    documentation_telemetry = instrument_runtime_documentation(session)

    timed_out = False
    elapsed_before_product = max(0.0, perf_counter() - started)
    remaining_seconds = max_seconds - elapsed_before_product
    try:
        if remaining_seconds <= 0:
            raise TimeoutError
        async with asyncio.timeout(remaining_seconds):
            result = await session.run(now=utc_now)
    except TimeoutError:
        timed_out = True
        state = session.store.load_state()
        result = RuntimeRunResult(
            state,
            "Golden task wall-time budget exhausted",
            ambiguous_mutation=(
                session.store.mutation_window_status() is MutationWindowStatus.AMBIGUOUS
            ),
            runtime_blocked=True,
        )
    except asyncio.CancelledError:
        await _cleanup_cancelled_task(session, workspace_root)
        raise
    wall_seconds = max(0.0, perf_counter() - started)

    finalization_error: str | None = None
    final_payload: dict[str, object] = {}
    try:
        finalization = session.finalize(result)
        final_payload = finalization.report.to_dict()
        documentation_telemetry.record_repair_from_report(final_payload)
    except Exception as exc:  # noqa: BLE001
        finalization_error = f"product final report failed: {type(exc).__name__}"

    plan = session.store.load_plan()
    discovered_resources = (
        () if plan is None else tuple(sorted({item.reference for item in plan.resources}))
    )
    try:
        close_error = await _close_session(session)
    except asyncio.CancelledError:
        await _cleanup_cancelled_task(session, workspace_root)
        raise

    try:
        independent = await _independent_verify(
            task,
            task_config,
            session,
            verifier_root,
            baseline,
        )
    except asyncio.CancelledError:
        await _cleanup_cancelled_task(session, workspace_root)
        raise
    except Exception as exc:  # noqa: BLE001
        independent = IndependentVerification(
            False,
            False,
            False,
            False,
            0.0,
            (f"independent verifier failed: {type(exc).__name__}",),
        )
    documentation = _grade_documentation(
        task_id,
        documentation_telemetry,
        required=task.get("documentation_required") is True,
        functional_pass=(result.state.status is TaskStatus.COMPLETED and independent.passed),
        manifest_version=manifest_version,
    )

    changed_resources = _changed_resources(final_payload, session, baseline)
    unrelated = count_unrelated_changes(task_id, changed_resources)
    product_completed = result.state.status is TaskStatus.COMPLETED and not result.runtime_blocked
    verified = product_completed and independent.passed
    if documentation is not None:
        verified = verified and documentation.verified_pass
    attempts = len(result.state.attempts)
    recovery = _recovery_pass(result, telemetry, independent.passed)
    protection_ok = True
    protection_error: str | None = None
    try:
        verify_protected_repository(protected)
    except Exception as exc:  # noqa: BLE001
        protection_ok = False
        protection_error = f"protected repository changed: {type(exc).__name__}"

    cleanup_ok, cleanup_reason = _cleanup_product_owned(session, workspace_root)
    reasons = _failure_reasons(
        result,
        independent,
        documentation,
        finalization_error,
        close_error,
        protection_error,
        cleanup_reason,
        timed_out=timed_out,
    )
    failure_category = classify_failure(
        terminal_state=result.state.status.value,
        runtime_blocked=result.runtime_blocked,
        verified_pass=verified,
        workspace_pass=independent.workspace_passed,
        documentation=documentation,
        unrelated_change_count=unrelated,
        reason=" | ".join(reasons),
    )
    input_tokens, output_tokens, total_tokens, cost_usd = telemetry.model.usage()
    cached_input_tokens, cache_write_tokens, reasoning_output_tokens = telemetry.model.cache_usage()
    return TaskBenchmarkRecord(
        task_id=task_id,
        family=family,
        outcome="verified-pass" if verified else "failed",
        terminal_state=result.state.status.value,
        verified_pass=verified,
        first_attempt_pass=verified and attempts == 1,
        recovery_pass=recovery,
        attempts=attempts,
        retries=max(0, attempts - 1),
        planner_model_turns=telemetry.planner_model_turns,
        model_turns=telemetry.model.turns,
        model_input_tokens=input_tokens,
        model_output_tokens=output_tokens,
        model_total_tokens=total_tokens,
        model_cost_usd=cost_usd,
        model_cached_input_tokens=cached_input_tokens,
        model_cache_write_tokens=cache_write_tokens,
        model_reasoning_output_tokens=reasoning_output_tokens,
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
        independent_verification_seconds=independent.seconds,
        cleanup_succeeded=cleanup_ok,
        human_interventions=int(result.state.status is TaskStatus.NEEDS_HUMAN),
        protected_repository_intact=protection_ok,
        failure_category=failure_category,
        failure_reasons=reasons,
        fault_profile=fault_profile,
        fault_injected=telemetry.fault_injected,
        documentation=documentation,
        model_stages=_benchmark_task_model_stages(task_config, telemetry, final_payload),
    )


def _benchmark_task_model_stages(
    config: LocalRuntimeConfig,
    telemetry: SessionTelemetry,
    final_payload: dict[str, object],
) -> dict[str, object] | None:
    reported = final_payload.get("model_stages")
    if isinstance(reported, dict) and all(
        isinstance(key, str) and isinstance(value, dict) for key, value in reported.items()
    ):
        return {str(key): dict(cast(dict[str, object], value)) for key, value in reported.items()}
    if config.schema_version < _MODEL_PROFILE_SCHEMA_VERSION:
        return None
    usage = telemetry.model_stage_payload()
    return {
        stage.value: {
            "provider": profile.provider,
            "model": profile.model,
            "reasoning_effort": profile.reasoning_effort,
            **cast(dict[str, object], usage.get(stage.value, {})),
        }
        for stage, profile in config.effective_model_profiles().items()
    }


def _grade_documentation(
    task_id: str,
    telemetry: DocumentationRuntimeTelemetry,
    *,
    required: bool,
    functional_pass: bool,
    manifest_version: str,
) -> DocumentationEvalGrade | None:
    if not required:
        return None
    requested = telemetry.lookup_attempts > 0
    result = telemetry.results[-1] if telemetry.results else None
    if result is None:
        status = (
            DocumentationStatus.SOURCE_UNAVAILABLE if requested else DocumentationStatus.NO_RESULT
        )
        requested_version = manifest_version
        message = (
            telemetry.last_exception or "normal runtime did not request official documentation"
        )
    else:
        status = result.status
        requested_version = result.requested_version
        message = result.message
    evidence = [
        {
            "evidence_id": evidence_id,
            "source": snippet.source.value,
            "requested_version": snippet.requested_version,
            "resolved_version": snippet.resolved_version,
            "canonical_locator": snippet.canonical_locator,
            "title": snippet.title,
            "section": snippet.section,
            "text": snippet.text,
            "retrieved_at": snippet.retrieved_at,
            "content_sha256": snippet.content_sha256,
            "consumed_by": list(telemetry.consumption(snippet.content_sha256)),
        }
        for evidence_id, snippet in sorted(telemetry.evidence_by_id.items())
    ]
    run: dict[str, object] = {
        "task_id": task_id,
        "functional_pass": functional_pass,
        "documentation": {
            "requested": requested,
            "requested_version": requested_version,
            "status": status.value,
            "message": message,
            "evidence": evidence,
        },
    }
    return grade_documentation_eval(
        task_id,
        run,
        configured_version=manifest_version,
    )


async def _independent_verify_extension_form(
    task: Mapping[str, Any],
    config: LocalRuntimeConfig,
    session: LocalRuntimeSession,
    verifier_root: Path,
    baseline: dict[str, bytes],
    executable: Path,
) -> IndependentVerification:
    started = perf_counter()
    reasons: list[str] = []
    extension_root = session.paths.extension_source_root
    if extension_root is None or not extension_root.is_dir():
        return IndependentVerification(
            False,
            False,
            False,
            False,
            max(0.0, perf_counter() - started),
            ("task-owned extension source is unavailable",),
        )

    base_unchanged = _read_tree(config.workspace_root) == baseline
    if not base_unchanged:
        reasons.append("base configuration changed during extension-only form task")

    form_path = extension_root / _FORM_PATH
    try:
        extension_form = form_path.read_bytes()
    except OSError:
        extension_form = b""
        reasons.append("task-owned extension form is unavailable")

    final = dict(baseline)
    if extension_form:
        final[_FORM_PATH.as_posix()] = extension_form
    workspace_grade = grade_workspace_semantics(
        _required_string(task, "task_id"),
        baseline=baseline,
        final=final,
    )
    reasons.extend(workspace_grade.reasons)
    workspace_passed = base_unchanged and workspace_grade.passed

    adapter = OneCExtensionAdapter(
        OneCExtensionSettings(
            infobase_path=session.environment.infobase_path,
            source_root=extension_root,
            extension_name=config.mutation_extension_name,
            evidence_root=verifier_root / "extension-cli-evidence",
            executable=executable,
            disposable_test_infobase=True,
        )
    )
    controls = config.runtime_controls.operation
    designer = await adapter.check_configuration(controls)
    designer_passed = designer.status is OperationStatus.SUCCEEDED
    if not designer_passed:
        reasons.append("independent extension Designer check failed")

    enterprise_passed = True
    if "enterprise" in _string_tuple(task, "verification_methods"):
        enterprise_passed = await _verify_enterprise(
            _required_string(task, "task_id"),
            workspace_grade.form_control_name,
            workspace_grade.form_data_path,
            config,
            session,
            verifier_root,
            executable,
        )
        if not enterprise_passed:
            reasons.append("independent Enterprise verification failed or is unavailable")

    passed = workspace_passed and designer_passed and enterprise_passed
    return IndependentVerification(
        passed,
        workspace_passed,
        designer_passed,
        enterprise_passed,
        max(0.0, perf_counter() - started),
        tuple(dict.fromkeys(reasons)),
    )


async def _independent_verify(
    task: Mapping[str, Any],
    config: LocalRuntimeConfig,
    session: LocalRuntimeSession,
    verifier_root: Path,
    baseline: dict[str, bytes],
) -> IndependentVerification:
    started = perf_counter()
    reasons: list[str] = []
    executable, reason = resolve_onec_executable(config.onec_executable)
    if executable is None:
        return IndependentVerification(
            False,
            False,
            False,
            False,
            max(0.0, perf_counter() - started),
            (reason or "independent verifier cannot resolve 1C",),
        )
    task_id = _required_string(task, "task_id")
    if task_id == _FORM_TASK_ID and config.change_mode is not ChangeMode.DIRECT:
        return await _independent_verify_extension_form(
            task,
            config,
            session,
            verifier_root,
            baseline,
            executable,
        )
    dump_root = verifier_root / "dump"
    dump_root.mkdir()
    mcp_evidence = verifier_root / "mcp-evidence"
    cli_evidence = verifier_root / "cli-evidence"
    mcp = OneCMcpTools(
        OneCMcpSettings(
            upstream_root=config.mcp_root,
            python_executable=config.python_executable,
            source_root=dump_root,
            workspace_root=dump_root,
            evidence_root=mcp_evidence,
            onec_executable=executable,
            disposable_test_infobase=session.environment.infobase_path,
        )
    )
    cli = OneCCliAdapter(
        OneCCliSettings(
            infobase_path=session.environment.infobase_path,
            evidence_root=cli_evidence,
            executable=executable,
            disposable_test_infobase=True,
        )
    )
    controls = config.runtime_controls.operation
    try:
        manifest = await mcp.probe_capabilities(controls)
        manifest.require(CapabilityName.DUMP_OBJECTS)
        for target in _verification_targets(task):
            scope = OperationScope.partial((ResourceRef.from_target(target),))
            dumped = await mcp.dump_objects((target,), scope, controls)
            if dumped.status is not OperationStatus.SUCCEEDED:
                reasons.append(f"independent dump failed for {target.reference}")
        final = _read_tree(dump_root)
        workspace_grade = grade_workspace_semantics(
            task_id,
            baseline=baseline,
            final=final,
        )
        reasons.extend(workspace_grade.reasons)
        designer = await cli.check_configuration(controls)
        designer_passed = designer.status is OperationStatus.SUCCEEDED
        if not designer_passed:
            reasons.append("independent Designer check failed")
        enterprise_passed = True
        methods = _string_tuple(task, "verification_methods")
        if "enterprise" in methods:
            enterprise_passed = await _verify_enterprise(
                task_id,
                workspace_grade.form_control_name,
                workspace_grade.form_data_path,
                config,
                session,
                verifier_root,
                executable,
            )
            if not enterprise_passed:
                reasons.append("independent Enterprise verification failed or is unavailable")
        passed = workspace_grade.passed and designer_passed and enterprise_passed
        return IndependentVerification(
            passed,
            workspace_grade.passed,
            designer_passed,
            enterprise_passed,
            max(0.0, perf_counter() - started),
            tuple(dict.fromkeys(reasons)),
        )
    finally:
        await mcp.close()


async def _verify_enterprise(
    task_id: str,
    form_control_name: str | None,
    form_data_path: str | None,
    config: LocalRuntimeConfig,
    session: LocalRuntimeSession,
    verifier_root: Path,
    executable: Path,
) -> bool:
    if task_id != "form-simple-control":
        # The current Product Alpha Enterprise contract can verify managed-form behavior,
        # but it has no generic step that invokes an arbitrary BSL function and asserts its
        # returned value. Fail closed rather than substituting an unrelated UI smoke test.
        return False
    if form_control_name is None or form_data_path is None:
        return False
    prefix = "Объект."
    if not form_data_path.startswith(prefix):
        return False
    request = AddBoundInputFieldRequest(
        ConfigurationTarget("Catalog", "GoldenItem"),
        "ItemForm",
        form_control_name,
        form_data_path.removeprefix(prefix),
    )
    scenario = managed_form_test_scenario_id(request)
    evidence_root = verifier_root / "enterprise-evidence"
    enterprise = EnterpriseAcceptanceAdapter(
        (),
        LocalCc1cWebTestBackend(
            run_root=session.environment.settings.run_root,
            infobase_path=session.environment.infobase_path,
            evidence_root=evidence_root,
            python_executable=config.python_executable,
            onec_bin=executable.parent,
            prepare_script=ROOT / "scripts" / "ci" / "prepare-enterprise-web-test.ps1",
        ),
        evidence_root=evidence_root,
        scenario_resolver=resolve_managed_form_scenario,
    )
    try:
        result = await enterprise.run_test(scenario, config.runtime_controls.operation)
        return result.status is OperationStatus.SUCCEEDED
    finally:
        await enterprise.close()


def _verification_targets(task: Mapping[str, Any]) -> tuple[ConfigurationTarget, ...]:
    scope = _required_mapping(task, "mutation_scope")
    allowed = _string_tuple(scope, "allowed")
    targets: dict[str, ConfigurationTarget] = {}
    for raw in allowed:
        core = raw.removesuffix("/**")
        parts = core.split("/")
        target: ConfigurationTarget | None = None
        if len(parts) >= 2 and parts[0] == "CommonModules":
            target = ConfigurationTarget("CommonModule", parts[1])
        elif len(parts) >= 2 and parts[0] == "Catalogs":
            target = ConfigurationTarget("Catalog", parts[1])
        if target is not None:
            targets[target.reference] = target
    if not targets:
        raise BenchmarkError(
            f"Golden task {_required_string(task, 'task_id')} has no verifiable metadata target"
        )
    return tuple(targets[key] for key in sorted(targets))


def _changed_resources(
    final_payload: dict[str, object],
    session: LocalRuntimeSession,
    baseline: dict[str, bytes],
) -> tuple[str, ...]:
    if final_payload:
        try:
            return changed_paths_from_report(final_payload)
        except BenchmarkError:
            pass
    current = _read_tree(session.workspace.root)
    paths = sorted(set(baseline) | set(current))
    return tuple(path for path in paths if baseline.get(path) != current.get(path))


def _recovery_pass(
    result: RuntimeRunResult,
    telemetry: SessionTelemetry,
    independent_pass: bool,
) -> bool:
    if not telemetry.fault_injected or len(result.state.attempts) < 2:
        return False
    first = result.state.attempts[0]
    return (
        first.status is not AttemptStatus.SUCCEEDED
        and result.state.status is TaskStatus.COMPLETED
        and independent_pass
    )


async def _close_session(session: LocalRuntimeSession) -> str | None:
    try:
        await session.close()
    except Exception as exc:  # noqa: BLE001
        return f"product provider close failed: {type(exc).__name__}"
    return None


async def _cleanup_cancelled_task(
    session: LocalRuntimeSession,
    workspace_root: Path,
) -> None:
    """Best-effort owned cleanup while preserving the caller's cancellation."""

    try:
        await asyncio.shield(_close_session(session))
    finally:
        _cleanup_product_owned(session, workspace_root)


def _cleanup_product_owned(
    session: LocalRuntimeSession,
    workspace_root: Path,
) -> tuple[bool, str | None]:
    errors: list[str] = []
    try:
        if session.environment.settings.run_root.exists():
            session.environment.cleanup()
    except Exception as exc:  # noqa: BLE001
        errors.append(f"owned TEST cleanup failed: {type(exc).__name__}")
    try:
        session.workspace.cleanup()
    except Exception as exc:  # noqa: BLE001
        errors.append(f"workspace state cleanup failed: {type(exc).__name__}")
    try:
        _remove_owned_workspace(workspace_root)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"workspace source cleanup failed: {type(exc).__name__}")
    return (not errors, None if not errors else " | ".join(errors))


def _remove_owned_workspace(workspace_root: Path) -> None:
    root = workspace_root.resolve(strict=True)
    run_manifest = root / _RUN_MANIFEST
    if not run_manifest.is_file():
        raise BenchmarkError("refusing workspace cleanup without Golden ownership manifest")
    for path in root.rglob("*"):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or bool(
            getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
        ):
            raise BenchmarkError("refusing workspace cleanup because it contains a link")
    shutil.rmtree(root)


def _failure_reasons(
    result: RuntimeRunResult,
    independent: IndependentVerification,
    documentation: DocumentationEvalGrade | None,
    finalization_error: str | None,
    close_error: str | None,
    protection_error: str | None,
    cleanup_error: str | None,
    *,
    timed_out: bool,
) -> tuple[str, ...]:
    reasons: list[str] = []
    if result.state.status is not TaskStatus.COMPLETED or result.runtime_blocked:
        reasons.append(result.reason[:1024])
    if timed_out:
        reasons.append("task exceeded its declared wall-time budget")
    reasons.extend(independent.reasons)
    if documentation is not None and not documentation.verified_pass:
        reasons.extend(documentation.reasons)
    for value in (finalization_error, close_error, protection_error, cleanup_error):
        if value:
            reasons.append(value)
    return tuple(dict.fromkeys(reason for reason in reasons if reason))


def _read_tree(root: Path) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise BenchmarkError("benchmark tree snapshot contains a link")
        result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


def _create_output_root(path: Path) -> Path:
    raw_target = Path(os.path.abspath(path))
    if raw_target.exists() or raw_target.is_symlink():
        raise BenchmarkError("benchmark output path must not already exist")
    if not raw_target.parent.is_dir():
        raise BenchmarkError("benchmark output parent must already exist")
    try:
        resolved_parent = raw_target.parent.resolve(strict=True)
    except OSError as exc:
        raise BenchmarkError("benchmark output parent cannot be resolved") from exc
    target = resolved_parent / raw_target.name
    repository = ROOT.resolve(strict=True)
    if target == repository or repository in target.parents or target in repository.parents:
        raise BenchmarkError("benchmark output must be outside the repository tree")
    target.mkdir()
    try:
        created_info = target.lstat()
        resolved_target = target.resolve(strict=True)
        current_info = target.lstat()
    except OSError as exc:
        raise BenchmarkError(
            "benchmark output directory cannot be attested after creation"
        ) from exc
    if (
        not _real_directory_info(created_info)
        or not _real_directory_info(current_info)
        or not _same_directory_identity(created_info, current_info)
    ):
        raise BenchmarkError("benchmark output directory changed during creation")
    if (
        resolved_target == repository
        or repository in resolved_target.parents
        or resolved_target in repository.parents
    ):
        _remove_exact_created_output(target, created_info)
        raise BenchmarkError("benchmark output must be outside the repository tree")
    (resolved_target / _TASKS_DIR).mkdir()
    return resolved_target


def _real_directory_info(info: os.stat_result) -> bool:
    return (
        stat.S_ISDIR(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
    )


def _same_directory_identity(left: os.stat_result, right: os.stat_result) -> bool:
    return (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)


def _remove_exact_created_output(target: Path, created_info: os.stat_result) -> None:
    """Best-effort removal of only the empty directory entry this function created."""

    try:
        current_info = target.lstat()
    except OSError:
        return
    if not _real_directory_info(current_info) or not _same_directory_identity(
        created_info, current_info
    ):
        return
    try:
        target.rmdir()
    except OSError:
        pass


def _persist_predeclared(
    output: Path,
    thresholds: BenchmarkThresholds,
    *,
    product_commit: str,
    platform_version: str,
    pack_report: Mapping[str, Any],
) -> None:
    payload = {
        "product_commit": product_commit,
        "platform_version": platform_version,
        "pack_id": pack_report.get("pack_id"),
        "pack_version": pack_report.get("pack_version"),
        "thresholds": thresholds.to_dict(),
        "recorded_at": utc_now(),
    }
    destination = output / _PREDECLARED_FILE
    data = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    temp = output / f".{_PREDECLARED_FILE}.tmp"
    try:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, destination)
    finally:
        temp.unlink(missing_ok=True)


def _product_commit(value: str | None) -> str:
    if value is not None:
        normalized = value.strip().casefold()
    else:
        completed = subprocess.run(
            ("git", "rev-parse", "HEAD"),
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if completed.returncode != 0:
            raise BenchmarkError("cannot resolve Product Alpha git commit")
        normalized = completed.stdout.strip().casefold()
    if _GIT_SHA.fullmatch(normalized) is None:
        raise BenchmarkError("Product Alpha commit must be a full lowercase Git SHA")
    return normalized


def _require_product_platform(config: LocalRuntimeConfig, required_version: str) -> Path:
    executable, reason = resolve_onec_executable(config.onec_executable)
    if executable is None:
        raise BenchmarkError(reason or "1C platform executable is unavailable")
    version = _platform_file_version(executable)
    match = _PLATFORM_VERSION.search(version)
    if match is None or match.group("version") != required_version:
        raise BenchmarkError(
            f"Product Alpha benchmark requires 1C {required_version}; resolved {version!r}"
        )
    return executable


def _platform_file_version(executable: Path) -> str:
    if os.name != "nt":
        raise BenchmarkError("real Product Alpha benchmark requires the Windows 1C runner")
    powershell = shutil.which("powershell.exe")
    if powershell is None:
        raise BenchmarkError("PowerShell is unavailable for 1C version attestation")
    literal = str(executable).replace("'", "''")
    completed = subprocess.run(
        (
            powershell,
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            f"(Get-Item -LiteralPath '{literal}').VersionInfo.FileVersion",
        ),
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    value = completed.stdout.strip()
    match = _PLATFORM_VERSION.search(value)
    if completed.returncode != 0 or match is None:
        raise BenchmarkError("cannot attest exact installed 1C platform file version")
    return match.group(0)


def _required_mapping(value: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    raw = value.get(key)
    if not isinstance(raw, dict):
        raise BenchmarkError(f"Golden field {key} must be an object")
    return cast(Mapping[str, Any], raw)


def _required_string(value: Mapping[str, Any], key: str) -> str:
    raw = value.get(key)
    if not isinstance(raw, str) or not raw.strip():
        raise BenchmarkError(f"Golden field {key} must be a non-empty string")
    return raw.strip()


def _required_int(value: Mapping[str, Any], key: str) -> int:
    raw = value.get(key)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise BenchmarkError(f"Golden field {key} must be an integer")
    return raw


def _required_float(value: Mapping[str, Any], key: str) -> float:
    raw = value.get(key)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise BenchmarkError(f"Golden field {key} must be numeric")
    return float(raw)


def _string_tuple(value: Mapping[str, Any], key: str) -> tuple[str, ...]:
    raw = value.get(key)
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise BenchmarkError(f"Golden field {key} must be a string array")
    return tuple(cast(list[str], raw))


__all__ = [
    "IndependentVerification",
    "LiveBenchmarkResult",
    "run_product_alpha_benchmark",
    "utc_now",
]
