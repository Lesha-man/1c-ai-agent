from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from agent._planner_documentation import DocumentationEvidenceError
from agent.change_policy import ChangeMode, MutationTarget
from agent.final_review_runtime import final_review_report_payload
from agent.knowledge_context import KnowledgeTelemetry
from agent.orchestrator import RepairOrchestrator
from agent.planner import Planner
from agent.report import FinalReport, ModelReportProvenance, persist_final_report
from agent.retry import RetryController
from agent.runtime import RuntimeRunResult
from agent.state import TaskState
from tools.model import ModelStage
from tools.onec_docs import OfficialDocumentationProvider
from tools.onec_standards import OfficialStandardsProvider

# Keep the previously shipped direct runtime implementation byte-for-byte in
# local_runtime_base.py. This facade dispatches legacy/direct tasks to that path and
# applies extension-mode wiring only when an extension policy is explicitly active.
from . import local_runtime_base as _base
from . import local_runtime_extension_mode as _extension
from .local_runtime_base import LocalRuntimeError, LocalSessionFinalization
from .local_runtime_config import LocalRuntimeConfig
from .model_profiles import RuntimeModelPool, create_runtime_model_pool
from .runtime_authoring_references import (
    RuntimeAuthoringReferences,
    authoring_reference_report_payload,
)
from .runtime_documentation import RuntimeDocumentationService
from .runtime_final_review import RuntimeFinalReviewError, attach_runtime_final_review
from .runtime_model_references import ReferenceAwareModelGateway
from .runtime_planner_efficiency import (
    instrument_runtime_planner_efficiency,
    planner_efficiency_report_payload,
)
from .runtime_repair_documentation import (
    RuntimeDocumentationOrchestrator,
    RuntimeRepairDocumentation,
    repair_documentation_report_payload,
)

LocalRuntimeSession = _base.LocalRuntimeSession
_LocalRecovery = _extension._LocalRecovery
_EnvironmentBindings = _base._EnvironmentBindings
_build_onec_bindings = _base._build_onec_bindings
_DOCUMENTATION_REPORT_ERROR = "persisted official documentation telemetry is unavailable or invalid"
_REPAIR_REPORT_ERROR = "persisted repair documentation telemetry is unavailable or invalid"
_AUTHORING_REFERENCE_REPORT_ERROR = (
    "persisted project-local authoring reference telemetry is unavailable or invalid"
)
_MODEL_PROFILE_SCHEMA_VERSION = 3


class _DirectLocalRuntimeSession(_base.LocalRuntimeSession):
    """Legacy direct execution path with change-target and runtime provenance."""

    models: RuntimeModelPool | None = None

    @property
    def model_provenance(self) -> ModelReportProvenance:
        if self.models is None:
            return super().model_provenance
        return _stage_model_provenance(self.models)

    async def close(self) -> None:
        await _close_profiled_session(self, super().close)

    def finalize(self, result: RuntimeRunResult) -> LocalSessionFinalization:
        finalized = super().finalize(result)
        payload = finalized.report.to_dict()
        payload = _direct_report_payload(payload, _finalized_base_paths(payload))
        _attach_model_profile_report(payload, self, result.state)
        _attach_planner_efficiency_report(payload, self)
        _attach_knowledge_context_report(payload, self)
        _attach_documentation_report(payload, self, result)
        _attach_authoring_reference_report(payload, self)
        report = FinalReport(payload)
        path = persist_final_report(self.paths.task_dir, report)
        return LocalSessionFinalization(report, path)


class _ExtensionLocalRuntimeSession(_extension.LocalRuntimeSession):
    """Extension runtime facade that adds stage/documentation report contracts."""

    models: RuntimeModelPool | None = None

    @property
    def model_provenance(self) -> ModelReportProvenance:
        if self.models is None:
            return super().model_provenance
        return _stage_model_provenance(self.models)

    async def close(self) -> None:
        await _close_profiled_session(self, super().close)

    def finalize(self, result: RuntimeRunResult) -> LocalSessionFinalization:
        finalized = super().finalize(result)
        payload = finalized.report.to_dict()
        _attach_model_profile_report(payload, self, result.state)
        _attach_planner_efficiency_report(payload, self)
        _attach_knowledge_context_report(payload, self)
        _attach_documentation_report(payload, self, result)
        _attach_authoring_reference_report(payload, self)
        report = FinalReport(payload)
        path = persist_final_report(self.paths.task_dir, report)
        return LocalSessionFinalization(report, path)


def _stage_model_provenance(models: RuntimeModelPool) -> ModelReportProvenance:
    runtime_model = models.created_model(ModelStage.PLANNING)
    if runtime_model is not None:
        provenance = runtime_model.provenance()
        return ModelReportProvenance(
            provenance.provider,
            provenance.model,
            provenance.sdk_version,
        )
    profile = models.profile(ModelStage.PLANNING)
    return ModelReportProvenance(profile.provider, profile.model)


async def _close_profiled_session(
    session: _DirectLocalRuntimeSession | _ExtensionLocalRuntimeSession,
    close_base: Callable[[], Awaitable[None]],
) -> None:
    if session.models is None:
        await close_base()
        return
    errors: list[Exception] = []
    cancellation: asyncio.CancelledError | None = None
    for cleanup_factory in (session.models.close, close_base):
        cleanup = asyncio.ensure_future(cleanup_factory())
        while True:
            try:
                await asyncio.shield(cleanup)
                break
            except asyncio.CancelledError as exc:
                if cancellation is None:
                    cancellation = exc
                if cleanup.done():
                    if not cleanup.cancelled():
                        try:
                            cleanup.result()
                        except Exception as cleanup_exc:  # noqa: BLE001
                            errors.append(cleanup_exc)
                    break
                continue
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
                break
    if cancellation is not None:
        if errors:
            cancellation.add_note(
                f"{len(errors)} local runtime close error(s) also occurred during cancellation"
            )
        raise cancellation
    if errors:
        raise LocalRuntimeError(
            "local runtime close failed: " + "; ".join(type(item).__name__ for item in errors)
        ) from errors[0]


def _direct_report_payload(
    payload: dict[str, object],
    base_paths: list[str],
) -> dict[str, object]:
    target = MutationTarget.BASE_CONFIGURATION.value
    attempts = payload.get("attempts")
    if isinstance(attempts, list):
        for attempt in attempts:
            if isinstance(attempt, dict):
                attempt["mutation_target"] = target
    payload.update(
        {
            "change_mode": ChangeMode.DIRECT.value,
            "mutation_target": target,
            "change_policy_reason": "direct mode selects the base configuration workspace",
            "change_policy_provenance": None,
            "diff_scopes": {
                target: {
                    "changed_files": len(base_paths),
                    "paths": base_paths,
                },
                MutationTarget.EXTENSION.value: {
                    "changed_files": 0,
                    "paths": [],
                },
            },
        }
    )
    return payload


def _finalized_base_paths(payload: dict[str, object]) -> list[str]:
    diff = payload.get("diff")
    if not isinstance(diff, dict):
        raise LocalRuntimeError("final report diff payload is malformed")
    stats = diff.get("stats")
    if not isinstance(stats, list):
        raise LocalRuntimeError("final report diff stats are malformed")
    paths: list[str] = []
    for item in stats:
        if not isinstance(item, dict):
            raise LocalRuntimeError("final report diff stat is malformed")
        path = item.get("path")
        if not isinstance(path, str) or not path:
            raise LocalRuntimeError("final report diff stats contain a malformed path")
        paths.append(path)
    return paths


def _as_direct_session(session: _base.LocalRuntimeSession) -> _DirectLocalRuntimeSession:
    return _DirectLocalRuntimeSession(
        config=session.config,
        paths=session.paths,
        task_id=session.task_id,
        goal=session.goal,
        store=session.store,
        runner=session.runner,
        request=session.request,
        workspace=session.workspace,
        environment=session.environment,
        model=session.model,
        recovery=session.recovery,
        initialized=session.initialized,
        enterprise=session.enterprise,
    )


def _as_extension_session(
    session: _extension.LocalRuntimeSession,
) -> _ExtensionLocalRuntimeSession:
    return _ExtensionLocalRuntimeSession(
        config=session.config,
        paths=session.paths,
        task_id=session.task_id,
        goal=session.goal,
        store=session.store,
        runner=session.runner,
        request=session.request,
        workspace=session.workspace,
        environment=session.environment,
        model=session.model,
        recovery=session.recovery,
        initialized=session.initialized,
        enterprise=session.enterprise,
    )


def create_new_local_session(
    config: LocalRuntimeConfig,
    *,
    task_id: str,
    goal: str,
    now: str,
    documentation_provider: OfficialDocumentationProvider | None = None,
    documentation_version_resolver: Callable[[Path], str] | None = None,
    standards_provider: OfficialStandardsProvider | None = None,
) -> _base.LocalRuntimeSession:
    model_profiles_enabled = _uses_model_profiles(config)
    composition_config = _model_composition_config(config)
    if model_profiles_enabled:
        _validate_stage_credentials(config)
    if config.change_mode is ChangeMode.DIRECT:
        session: _base.LocalRuntimeSession = _as_direct_session(
            _base.create_new_local_session(
                composition_config,
                task_id=task_id,
                goal=goal,
                now=now,
            )
        )
    else:
        session = _as_extension_session(
            _extension.create_new_local_session(
                composition_config,
                task_id=task_id,
                goal=goal,
                now=now,
            )
        )
    if isinstance(session, (_DirectLocalRuntimeSession, _ExtensionLocalRuntimeSession)):
        session.config = config
        if model_profiles_enabled:
            _attach_runtime_model_profiles(
                session,
                standards_provider=standards_provider,
            )
        _attach_runtime_standards(session, standards_provider)
        _attach_runtime_authoring_references(session)
        _attach_runtime_documentation(
            session,
            provider=documentation_provider,
            version_resolver=documentation_version_resolver,
        )
        _attach_runtime_planner_efficiency(session)
    return session


def resume_local_session(
    config: LocalRuntimeConfig,
    task_dir: Path,
    *,
    documentation_provider: OfficialDocumentationProvider | None = None,
    documentation_version_resolver: Callable[[Path], str] | None = None,
    standards_provider: OfficialStandardsProvider | None = None,
) -> _base.LocalRuntimeSession:
    model_profiles_enabled = _uses_model_profiles(config)
    composition_config = _model_composition_config(config)
    if model_profiles_enabled:
        _validate_stage_credentials(config)
    if config.change_mode is ChangeMode.DIRECT:
        session: _base.LocalRuntimeSession = _as_direct_session(
            _base.resume_local_session(composition_config, task_dir)
        )
    else:
        session = _as_extension_session(
            _extension.resume_local_session(composition_config, task_dir)
        )
    if isinstance(session, (_DirectLocalRuntimeSession, _ExtensionLocalRuntimeSession)):
        session.config = config
        if model_profiles_enabled:
            _attach_runtime_model_profiles(
                session,
                standards_provider=standards_provider,
            )
        _attach_runtime_standards(session, standards_provider)
        _attach_runtime_authoring_references(session)
        _attach_runtime_documentation(
            session,
            provider=documentation_provider,
            version_resolver=documentation_version_resolver,
        )
        _attach_runtime_planner_efficiency(session)
    return session


def _uses_model_profiles(config: object) -> bool:
    schema_version = getattr(config, "schema_version", None)
    return (
        isinstance(schema_version, int)
        and not isinstance(schema_version, bool)
        and schema_version >= _MODEL_PROFILE_SCHEMA_VERSION
    )


def _model_composition_config(config: LocalRuntimeConfig) -> LocalRuntimeConfig:
    if not _uses_model_profiles(config):
        return config
    effective = config.effective_model_profiles()
    planning = effective[ModelStage.PLANNING]
    return replace(
        config,
        provider=planning.provider,
        model=planning.model,
        api_key_env=planning.api_key_env,
        reasoning_effort=planning.reasoning_effort,
        model_profiles=tuple(effective.items()),
    )


def _validate_stage_credentials(config: LocalRuntimeConfig) -> None:
    required = {profile.api_key_env for profile in config.effective_model_profiles().values()}
    missing = sorted(name for name in required if not os.environ.get(name, "").strip())
    if missing:
        raise LocalRuntimeError(
            "model credentials are missing from configured environment variable(s): "
            + ", ".join(missing)
        )


def _attach_runtime_model_profiles(
    session: _DirectLocalRuntimeSession | _ExtensionLocalRuntimeSession,
    *,
    standards_provider: OfficialStandardsProvider | None = None,
) -> None:
    planner = session.runner._planner
    if not hasattr(planner, "_model"):
        raise LocalRuntimeError("configured planner does not expose the stage model seam")
    authoring_owner = _authoring_model_owner(session.runner._authoring)
    controllers = _retry_controllers(session.runner._orchestrator)
    planning_profile = session.config.effective_model_profiles()[ModelStage.PLANNING]
    try:
        pool = create_runtime_model_pool(
            session.config.effective_model_profiles(),
            existing_models={planning_profile: session.model},
        )
    except (TypeError, ValueError, RuntimeError) as exc:
        raise LocalRuntimeError(f"cannot compose runtime model profiles: {exc}") from exc
    planning_model = pool.model(ModelStage.PLANNING)
    cast(Planner, planner)._model = planning_model
    cast(Any, authoring_owner)._model = pool.model(ModelStage.AUTHORING)
    repair_model = pool.model(ModelStage.REPAIR)
    for controller in controllers:
        controller._model = repair_model
    try:
        if standards_provider is None:
            attach_runtime_final_review(
                session.runner._orchestrator,
                session.workspace,
                pool.model(ModelStage.FINAL_REVIEW),
            )
        else:
            attach_runtime_final_review(
                session.runner._orchestrator,
                session.workspace,
                pool.model(ModelStage.FINAL_REVIEW),
                standards_provider,
                getattr(planner, "_knowledge_telemetry", None),
            )
    except RuntimeFinalReviewError as exc:
        raise LocalRuntimeError(f"cannot compose final-review stage: {exc}") from exc
    session.model = planning_model
    session.models = pool


def _authoring_model_owner(authoring: object) -> object:
    current = authoring
    seen: set[int] = set()
    while True:
        identity = id(current)
        if identity in seen:
            raise LocalRuntimeError("configured authoring wrappers contain a cycle")
        seen.add(identity)
        if hasattr(current, "_model"):
            return current
        inner = getattr(current, "_inner", None)
        if inner is None:
            raise LocalRuntimeError("configured authoring does not expose the stage model seam")
        current = inner


def _attach_runtime_authoring_references(session: _base.LocalRuntimeSession) -> None:
    source_tools = session.recovery.mcp
    if not hasattr(source_tools, "source_provenance"):
        raise LocalRuntimeError("configured effective source tools do not expose provenance")
    logical_reader = (
        session.workspace
        if callable(getattr(session.workspace, "read_logical_bytes", None))
        else None
    )
    references = RuntimeAuthoringReferences(
        cast(Any, source_tools),
        controls=session.config.runtime_controls.operation,
        evidence_root=session.paths.task_dir / "evidence",
        logical_reader=cast(Any, logical_reader),
        tools_getter=lambda: cast(Any, session.recovery.mcp),
    )
    authoring_owner = _authoring_model_owner(session.runner._authoring)
    authoring_model = getattr(authoring_owner, "_model", None)
    if authoring_model is None:
        raise LocalRuntimeError("configured authoring does not expose its model gateway")
    planner = session.runner._planner
    standards = getattr(planner, "_standards", None)
    telemetry = getattr(planner, "_knowledge_telemetry", None)
    cast(Any, authoring_owner)._model = ReferenceAwareModelGateway(
        authoring_model,
        references,
        standards,
        telemetry,
    )
    for controller in _retry_controllers(session.runner._orchestrator):
        controller._model = ReferenceAwareModelGateway(
            controller._model,
            references,
            standards,
            telemetry,
        )


def _bind_reference_documentation(
    session: _base.LocalRuntimeSession,
    service: RuntimeDocumentationService,
) -> None:
    authoring_owner = _authoring_model_owner(session.runner._authoring)
    authoring_model = getattr(authoring_owner, "_model", None)
    if isinstance(authoring_model, ReferenceAwareModelGateway):
        authoring_model.bind_documentation(service)
    for controller in _retry_controllers(session.runner._orchestrator):
        model = getattr(controller, "_model", None)
        if isinstance(model, ReferenceAwareModelGateway):
            model.bind_documentation(service)


def _attach_runtime_documentation(
    session: _base.LocalRuntimeSession,
    *,
    provider: OfficialDocumentationProvider | None,
    version_resolver: Callable[[Path], str] | None,
) -> None:
    service = RuntimeDocumentationService(
        task_dir=session.paths.task_dir,
        onec_executable=session.environment.settings.onec_executable,
        provider=provider,
        version_resolver=version_resolver,
    )
    planner = session.runner._planner
    if not hasattr(planner, "_documentation"):
        raise LocalRuntimeError("configured planner does not expose the documentation seam")
    cast(Planner, planner)._documentation = service
    _bind_reference_documentation(session, service)

    repair_documentation = RuntimeRepairDocumentation(
        service,
        task_dir=session.paths.task_dir,
    )
    orchestrator = session.runner._orchestrator
    for controller in _retry_controllers(orchestrator):
        controller.bind_documentation(repair_documentation)
    if not isinstance(orchestrator, RuntimeDocumentationOrchestrator):
        session.runner._orchestrator = RuntimeDocumentationOrchestrator(orchestrator)


def _attach_runtime_standards(
    session: _base.LocalRuntimeSession,
    provider: OfficialStandardsProvider | None,
) -> None:
    if provider is None:
        return
    planner = session.runner._planner
    if not isinstance(planner, Planner):
        raise LocalRuntimeError("configured planner does not expose the standards seam")
    planner._standards = provider


def _attach_runtime_planner_efficiency(session: _base.LocalRuntimeSession) -> None:
    planner = session.runner._planner
    if not isinstance(planner, Planner):
        raise LocalRuntimeError("configured planner does not expose the efficiency telemetry seam")
    session.runner._planner = instrument_runtime_planner_efficiency(planner)


def _retry_controllers(orchestrator: object) -> tuple[RetryController, ...]:
    controllers: tuple[RetryController, ...]
    if isinstance(orchestrator, RepairOrchestrator):
        controllers = (orchestrator._retry,)
    else:
        base = getattr(orchestrator, "_base", None)
        extension = getattr(orchestrator, "_extension", None)
        if not isinstance(base, RepairOrchestrator) or not isinstance(
            extension,
            RepairOrchestrator,
        ):
            raise LocalRuntimeError("configured orchestrator does not expose the repair seam")
        controllers = (base._retry, extension._retry)
    seen: set[int] = set()
    unique: list[RetryController] = []
    for controller in controllers:
        if not isinstance(controller, RetryController):
            raise LocalRuntimeError("configured retry controller does not expose runtime seams")
        identity = id(controller)
        if identity not in seen:
            seen.add(identity)
            unique.append(controller)
    return tuple(unique)


def _attach_model_profile_report(
    payload: dict[str, object],
    session: _DirectLocalRuntimeSession | _ExtensionLocalRuntimeSession,
    state: TaskState,
) -> None:
    if session.models is None:
        return
    report = session.models.report_payload()
    raw_stages = report["stages"]
    if not isinstance(raw_stages, dict):
        raise LocalRuntimeError("runtime model-stage report is invalid")
    stages: dict[str, object] = {
        str(name): dict(value) if isinstance(value, dict) else value
        for name, value in raw_stages.items()
    }
    review_stage = stages.get(ModelStage.FINAL_REVIEW.value)
    if not isinstance(review_stage, dict):
        raise LocalRuntimeError("runtime final-review stage report is invalid")
    review_summary = final_review_report_payload(state, stage_usage=review_stage)
    review_stage["review"] = review_summary
    payload["model_stages"] = stages
    payload["model_usage"] = report["aggregate"]
    payload["final_review"] = review_summary


def _attach_planner_efficiency_report(
    payload: dict[str, object],
    session: _base.LocalRuntimeSession,
) -> None:
    runner = getattr(session, "runner", None)
    planner = getattr(runner, "_planner", None)
    efficiency = planner_efficiency_report_payload(planner)
    if efficiency is None:
        return
    payload["planner_efficiency"] = efficiency
    stages = payload.get("model_stages")
    if not isinstance(stages, dict):
        return
    planning = stages.get(ModelStage.PLANNING.value)
    if isinstance(planning, dict):
        planning["follow_up"] = dict(efficiency)


def _attach_knowledge_context_report(
    payload: dict[str, object],
    session: _base.LocalRuntimeSession,
) -> None:
    planner: object = getattr(getattr(session, "runner", None), "_planner", None)
    seen: set[int] = set()
    while planner is not None and id(planner) not in seen:
        seen.add(id(planner))
        telemetry = getattr(planner, "_knowledge_telemetry", None)
        if isinstance(telemetry, KnowledgeTelemetry):
            payload["knowledge_context"] = telemetry.report_payload()
            return
        planner = getattr(planner, "_inner", None)


def _empty_documentation_report(*, reporting_error: str | None = None) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": 1,
        "requested_version": None,
        "searches": 0,
        "reads": 0,
        "accepted_snippets": 0,
        "accepted_context_bytes": 0,
        "cache_hits": 0,
        "wrong_version_rejections": 0,
        "unavailable_no_result": 0,
        "evidence": [],
    }
    if reporting_error is not None:
        payload["reporting_error"] = reporting_error
    return payload


def _attach_documentation_report(
    payload: dict[str, object],
    session: _base.LocalRuntimeSession,
    result: RuntimeRunResult,
) -> None:
    planner = session.runner._planner
    service = getattr(planner, "_documentation", None)
    if not isinstance(service, RuntimeDocumentationService):
        return
    try:
        documentation = service.report_payload(result.state)
    except DocumentationEvidenceError:
        documentation = _empty_documentation_report(reporting_error=_DOCUMENTATION_REPORT_ERROR)
    try:
        repair = repair_documentation_report_payload(session.paths.task_dir)
    except DocumentationEvidenceError:
        repair = {
            "schema_version": 1,
            "reporting_error": _REPAIR_REPORT_ERROR,
        }
    if documentation is None:
        if repair is None:
            return
        documentation = _empty_documentation_report()
    if repair is not None:
        documentation["repair"] = repair
        raw_used = repair.get("materially_used_evidence_ids")
        used = set(raw_used) if isinstance(raw_used, list) else set()
        evidence = documentation.get("evidence")
        if isinstance(evidence, list):
            for item in evidence:
                if not isinstance(item, dict):
                    continue
                evidence_id = item.get("evidence_id")
                repair_used = isinstance(evidence_id, str) and evidence_id in used
                item["materially_used_by_repair"] = repair_used
                item["materially_used"] = bool(item.get("materially_used_by_plan") or repair_used)
    payload["official_documentation"] = documentation


def _attach_authoring_reference_report(
    payload: dict[str, object],
    session: _base.LocalRuntimeSession,
) -> None:
    try:
        report = authoring_reference_report_payload(session.paths.task_dir / "evidence")
    except (RuntimeError, TypeError):
        payload["project_local_authoring_references"] = {
            "schema_version": 1,
            "reporting_error": _AUTHORING_REFERENCE_REPORT_ERROR,
            "runs": [],
            "total_reference_context_chars": 0,
        }
        return
    if report is not None:
        payload["project_local_authoring_references"] = report


__all__ = [
    "LocalRuntimeError",
    "LocalRuntimeSession",
    "LocalSessionFinalization",
    "_EnvironmentBindings",
    "_LocalRecovery",
    "_build_onec_bindings",
    "create_new_local_session",
    "resume_local_session",
]
