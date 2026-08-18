from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import cast

from agent.change_policy import ChangeMode, MutationTarget
from agent.planner import Planner
from agent.report import FinalReport, persist_final_report
from agent.runtime import RuntimeRunResult
from tools.onec_docs import OfficialDocumentationProvider

# Keep the previously shipped direct runtime implementation byte-for-byte in
# local_runtime_base.py. This facade dispatches legacy/direct tasks to that path and
# applies extension-mode wiring only when an extension policy is explicitly active.
from . import local_runtime_base as _base
from . import local_runtime_extension_mode as _extension
from .local_runtime_base import LocalRuntimeError, LocalSessionFinalization
from .local_runtime_config import LocalRuntimeConfig
from .runtime_documentation import RuntimeDocumentationService

LocalRuntimeSession = _base.LocalRuntimeSession
_LocalRecovery = _extension._LocalRecovery
_EnvironmentBindings = _base._EnvironmentBindings
_build_onec_bindings = _base._build_onec_bindings


class _DirectLocalRuntimeSession(_base.LocalRuntimeSession):
    """Legacy direct execution path with change-target and documentation provenance."""

    def finalize(self, result: RuntimeRunResult) -> LocalSessionFinalization:
        finalized = super().finalize(result)
        manifest = self.store.load_manifest()
        diff = self.workspace.diff(manifest.baseline)
        payload = _direct_report_payload(
            finalized.report.to_dict(),
            [item.path.value for item in diff.stats],
        )
        _attach_documentation_report(payload, self, result)
        report = FinalReport(payload)
        path = persist_final_report(self.paths.task_dir, report)
        return LocalSessionFinalization(report, path)


class _ExtensionLocalRuntimeSession(_extension.LocalRuntimeSession):
    """Extension runtime facade that adds the same documentation report contract."""

    def finalize(self, result: RuntimeRunResult) -> LocalSessionFinalization:
        finalized = super().finalize(result)
        payload = finalized.report.to_dict()
        _attach_documentation_report(payload, self, result)
        report = FinalReport(payload)
        path = persist_final_report(self.paths.task_dir, report)
        return LocalSessionFinalization(report, path)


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
) -> _base.LocalRuntimeSession:
    if config.change_mode is ChangeMode.DIRECT:
        session: _base.LocalRuntimeSession = _as_direct_session(
            _base.create_new_local_session(
                config,
                task_id=task_id,
                goal=goal,
                now=now,
            )
        )
    else:
        session = _as_extension_session(
            _extension.create_new_local_session(
                config,
                task_id=task_id,
                goal=goal,
                now=now,
            )
        )
    if isinstance(session, _base.LocalRuntimeSession):
        _attach_runtime_documentation(
            session,
            provider=documentation_provider,
            version_resolver=documentation_version_resolver,
        )
    return session


def resume_local_session(
    config: LocalRuntimeConfig,
    task_dir: Path,
    *,
    documentation_provider: OfficialDocumentationProvider | None = None,
    documentation_version_resolver: Callable[[Path], str] | None = None,
) -> _base.LocalRuntimeSession:
    if config.change_mode is ChangeMode.DIRECT:
        session: _base.LocalRuntimeSession = _as_direct_session(
            _base.resume_local_session(config, task_dir)
        )
    else:
        session = _as_extension_session(_extension.resume_local_session(config, task_dir))
    if isinstance(session, _base.LocalRuntimeSession):
        _attach_runtime_documentation(
            session,
            provider=documentation_provider,
            version_resolver=documentation_version_resolver,
        )
    return session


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


def _attach_documentation_report(
    payload: dict[str, object],
    session: _base.LocalRuntimeSession,
    result: RuntimeRunResult,
) -> None:
    planner = session.runner._planner
    service = getattr(planner, "_documentation", None)
    if isinstance(service, RuntimeDocumentationService):
        documentation = service.report_payload(result.state)
        if documentation is not None:
            payload["official_documentation"] = documentation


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
