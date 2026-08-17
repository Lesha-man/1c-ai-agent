from __future__ import annotations

# Keep the previously shipped direct runtime implementation byte-for-byte in
# local_runtime_base.py. This facade adds the extension-first policy without
# changing private recovery hooks used by existing integrations/tests.
from . import local_runtime_base as _base
from .local_runtime_base import LocalRuntimeError, LocalSessionFinalization
from .local_runtime_extension_mode import (
    LocalRuntimeSession,
    _LocalRecovery,
    create_new_local_session,
    resume_local_session,
)

_EnvironmentBindings = _base._EnvironmentBindings
_build_onec_bindings = _base._build_onec_bindings

__all__ = [
    "LocalRuntimeError",
    "LocalRuntimeSession",
    "LocalSessionFinalization",
    "create_new_local_session",
    "resume_local_session",
]
