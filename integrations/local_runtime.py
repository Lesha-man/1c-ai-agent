from __future__ import annotations

from pathlib import Path

from agent.change_policy import ChangeMode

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


def create_new_local_session(
    config: LocalRuntimeConfig,
    *,
    task_id: str,
    goal: str,
    now: str,
) -> _base.LocalRuntimeSession:
    if config.change_mode is ChangeMode.DIRECT:
        return _base.create_new_local_session(
            config,
            task_id=task_id,
            goal=goal,
            now=now,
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
        return _base.resume_local_session(config, task_dir)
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
