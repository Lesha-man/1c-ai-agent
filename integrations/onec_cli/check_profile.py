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


def configuration_check_profile_for_source_origin(source_origin: str) -> ConfigurationCheckProfile:
    """Bind the baseline-compatible profile to one trusted source provenance identity."""

    if source_origin == _TRUSTED_SERVER_ONLY_SOURCE_ORIGIN:
        return ConfigurationCheckProfile.SERVER
    return ConfigurationCheckProfile.STRICT


__all__ = [
    "ConfigurationCheckProfile",
    "configuration_check_profile_for_source_origin",
]
