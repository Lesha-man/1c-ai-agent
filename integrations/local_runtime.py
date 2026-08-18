from __future__ import annotations

from pathlib import Path

from agent.change_policy import ChangeMode, MutationTarget
from agent.report import FinalReport, persist_final_report
from agent.runtime import RuntimeRunResult

# Keep the previously shipped direct runtime implementation byte-for-byte in
# local_runtime_base.py. This facade dispatches legacy/direct tasks to that path and
# applies extension-mode wiring only when an extension policy is explicitly active.
from . import local_runtime_base as _base
from . import local_runtime_extension_mode as _extension
from .local_runtime_base import LocalRuntimeError, LocalSessionFinalization
from .local_runtime_config import LocalRuntimeConfig

LocalRuntimeSession = _base.LocalRuntimeSession
_LocalRecovery = _extension._LocalRecovery
_EnvironmentBindings = _base._EnvironmentBindings
_build_onec_bindings = _base._build_onec_bindings


class _DirectLocalRuntimeSession(_base.LocalRuntimeSession):
    """Legacy direct execution path with the new change-target report provenance."""

    def finalize(self, result: RuntimeRunResult) -> LocalSessionFinalization:
        finalized = super().finalize(result)
        manifest = self.store.load_manifest()
        diff = self.workspace.diff(manifest.baseline)
        payload = _direct_report_payload(
            finalized.report.to_dict(),
            [item.path.value for item in diff.stats],
        )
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


def create_new_local_session(
    config: LocalRuntimeConfig,
    *,
    task_id: str,
    goal: str,
    now: str,
) -> _base.LocalRuntimeSession:
    if config.change_mode is ChangeMode.DIRECT:
        return _as_direct_session(
            _base.create_new_local_session(
                config,
                task_id=task_id,
                goal=goal,
                now=now,
            )
        )
    return _extension.create_new_local_session(
        config,
        task_id=task_id,
        goal=goal,
        now=now,
    )


def resume_local_session(
    config: LocalRuntimeConfig,
    task_dir: Path,
) -> _base.LocalRuntimeSession:
    if config.change_mode is ChangeMode.DIRECT:
        return _as_direct_session(_base.resume_local_session(config, task_dir))
    return _extension.resume_local_session(config, task_dir)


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
