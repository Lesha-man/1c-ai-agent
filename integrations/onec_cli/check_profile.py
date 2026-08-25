from __future__ import annotations

from enum import StrEnum


class ConfigurationCheckProfile(StrEnum):
    """Allowlisted Designer validation profiles for authoritative configuration checks."""

    STRICT = "strict"
    SERVER = "server"

    @property
    def arguments(self) -> tuple[str, ...]:
        if self is ConfigurationCheckProfile.STRICT:
            return ("-ConfigLogIntegrity", "-Server")
        if self is ConfigurationCheckProfile.SERVER:
            return ("-Server",)
        raise AssertionError("unreachable configuration check profile")


_TRUSTED_SERVER_ONLY_SOURCE_ORIGIN = "private-profile:owner-real-cf"


class _TrustedServerSourceOrigin(str):
    """Internal marker that cannot be constructed through runtime JSON parsing."""


def bind_configuration_check_profile_to_source_origin(
    source_origin: str,
    profile: ConfigurationCheckProfile,
) -> str:
    """Bind an internal check policy to trusted provenance without changing its text identity."""

    if not isinstance(profile, ConfigurationCheckProfile):
        raise TypeError("configuration check profile must be typed")
    if profile is ConfigurationCheckProfile.STRICT:
        return str(source_origin)
    if source_origin != _TRUSTED_SERVER_ONLY_SOURCE_ORIGIN:
        raise ValueError(
            "server-only configuration check requires trusted owner-real-cf provenance"
        )
    return _TrustedServerSourceOrigin(source_origin)


def configuration_check_profile_for_source_origin(source_origin: str) -> ConfigurationCheckProfile:
    """Resolve only an internally marked trusted provenance to the baseline-compatible profile."""

    if (
        isinstance(source_origin, _TrustedServerSourceOrigin)
        and source_origin == _TRUSTED_SERVER_ONLY_SOURCE_ORIGIN
    ):
        return ConfigurationCheckProfile.SERVER
    return ConfigurationCheckProfile.STRICT


__all__ = [
    "ConfigurationCheckProfile",
    "configuration_check_profile_for_source_origin",
]
