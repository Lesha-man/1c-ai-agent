"""Structured 1C:Enterprise acceptance testing behind the stable RUN_TEST boundary."""

from ._cc1c_source import Cc1cWebTestSettings
from .adapter import EnterpriseAcceptanceAdapter
from .cc1c_web import Cc1cWebTestBackend
from .form_scenarios import resolve_managed_form_scenario
from .local_backend import LocalCc1cWebTestBackend
from .scenario import (
    ACCEPTANCE_MUTATING_KINDS,
    ACCEPTANCE_SCENARIO_SCHEMA_VERSION,
    AcceptanceCapability,
    AcceptanceEvidence,
    AcceptanceMutationMode,
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
)

__all__ = [
    "ACCEPTANCE_MUTATING_KINDS",
    "ACCEPTANCE_SCENARIO_SCHEMA_VERSION",
    "AcceptanceCapability",
    "AcceptanceEvidence",
    "AcceptanceMutationMode",
    "AcceptanceScenario",
    "AcceptanceStep",
    "AcceptanceStepKind",
    "Cc1cWebTestBackend",
    "Cc1cWebTestSettings",
    "EnterpriseAcceptanceAdapter",
    "LocalCc1cWebTestBackend",
    "resolve_managed_form_scenario",
]
