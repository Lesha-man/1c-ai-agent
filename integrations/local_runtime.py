from __future__ import annotations

# Keep the previously shipped direct runtime implementation byte-for-byte in
# local_runtime_base.py. This facade adds the extension-first policy without
# changing private recovery hooks used by existing integrations/tests.
from . import local_runtime_base as _base
from . import local_runtime_extension_mode as _extension
from .local_runtime_base import LocalRuntimeError, LocalSessionFinalization

LocalRuntimeSession = _extension.LocalRuntimeSession
_LocalRecovery = _extension._LocalRecovery
create_new_local_session = _extension.create_new_local_session
resume_local_session = _extension.resume_local_session
_EnvironmentBindings = _base._EnvironmentBindings
_build_onec_bindings = _base._build_onec_bindings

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
