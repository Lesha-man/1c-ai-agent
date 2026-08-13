"""Structured 1C:Enterprise acceptance testing behind the stable OneCTools boundary."""

from ._types import EnterpriseBackend, EnterpriseBackendResult, EnterpriseOutcome, EnterpriseStepResult
from .adapter import EnterpriseAcceptanceAdapter
from .scenario import (
    ACCEPTANCE_SCENARIO_SCHEMA_VERSION,
    AcceptanceCapability,
    AcceptanceEvidence,
    AcceptanceMutationMode,
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
)

__all__ = [
    "ACCEPTANCE_SCENARIO_SCHEMA_VERSION",
    "AcceptanceCapability",
    "AcceptanceEvidence",
    "AcceptanceMutationMode",
    "AcceptanceScenario",
    "AcceptanceStep",
    "AcceptanceStepKind",
    "EnterpriseAcceptanceAdapter",
    "EnterpriseBackend",
    "EnterpriseBackendResult",
    "EnterpriseOutcome",
    "EnterpriseStepResult",
]
