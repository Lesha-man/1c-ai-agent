from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class ChangeMode(StrEnum):
    EXTENSION_FIRST = "extension-first"
    EXTENSION_ONLY = "extension-only"
    DIRECT = "direct"


class MutationTarget(StrEnum):
    EXTENSION = "extension"
    BASE_CONFIGURATION = "base_configuration"


@dataclass(frozen=True, slots=True)
class ExtensionEligibility:
    supported: bool
    reason: str

    def __post_init__(self) -> None:
        if not self.reason.strip():
            raise ValueError("extension eligibility reason must be non-empty")


@dataclass(frozen=True, slots=True)
class ChangeDecision:
    target: MutationTarget | None
    reason: str

    def __post_init__(self) -> None:
        if not self.reason.strip():
            raise ValueError("change decision reason must be non-empty")

    @property
    def blocked(self) -> bool:
        return self.target is None


def select_change_target(
    mode: ChangeMode,
    eligibility: ExtensionEligibility,
    *,
    allow_direct_fallback: bool = False,
) -> ChangeDecision:
    if not isinstance(mode, ChangeMode):
        raise TypeError("mode must be a ChangeMode")
    if not isinstance(allow_direct_fallback, bool):
        raise TypeError("allow_direct_fallback must be a boolean")

    if mode is ChangeMode.DIRECT:
        return ChangeDecision(
            MutationTarget.BASE_CONFIGURATION,
            "direct mode explicitly selects base-configuration mutation",
        )
    if eligibility.supported:
        return ChangeDecision(
            MutationTarget.EXTENSION,
            "repository-owned extension eligibility accepted the validated plan",
        )
    if mode is ChangeMode.EXTENSION_FIRST and allow_direct_fallback:
        return ChangeDecision(
            MutationTarget.BASE_CONFIGURATION,
            "extension is unsupported for this plan; explicit direct fallback is enabled: "
            + eligibility.reason,
        )
    return ChangeDecision(
        None,
        "extension mutation is required by policy but unsupported for this plan: "
        + eligibility.reason,
    )


__all__ = [
    "ChangeDecision",
    "ChangeMode",
    "ExtensionEligibility",
    "MutationTarget",
    "select_change_target",
]
