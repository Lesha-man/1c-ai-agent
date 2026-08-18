from __future__ import annotations

from agent.change_policy import (
    ChangeMode,
    ExtensionEligibility,
    MutationTarget,
    select_change_target,
)


def test_extension_first_prefers_extension_when_repository_policy_accepts() -> None:
    decision = select_change_target(
        ChangeMode.EXTENSION_FIRST,
        ExtensionEligibility(True, "supported"),
    )
    assert decision.target is MutationTarget.EXTENSION
    assert not decision.blocked


def test_extension_first_requires_explicit_direct_fallback() -> None:
    unsupported = ExtensionEligibility(False, "metadata mutation")
    blocked = select_change_target(ChangeMode.EXTENSION_FIRST, unsupported)
    fallback = select_change_target(
        ChangeMode.EXTENSION_FIRST,
        unsupported,
        allow_direct_fallback=True,
    )
    assert blocked.blocked
    assert fallback.target is MutationTarget.BASE_CONFIGURATION
    assert "explicit direct fallback" in fallback.reason


def test_extension_only_never_falls_back_to_base() -> None:
    decision = select_change_target(
        ChangeMode.EXTENSION_ONLY,
        ExtensionEligibility(False, "not supported"),
        allow_direct_fallback=True,
    )
    assert decision.blocked
    assert decision.target is None


def test_direct_preserves_base_configuration_target() -> None:
    decision = select_change_target(
        ChangeMode.DIRECT,
        ExtensionEligibility(False, "irrelevant"),
    )
    assert decision.target is MutationTarget.BASE_CONFIGURATION
