"""Structured 1C:Enterprise acceptance testing behind the stable RUN_TEST boundary."""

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
]
