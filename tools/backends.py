from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from .onec import Capability, CapabilityManifest, CapabilityName, OneCTools

_BACKEND_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
_MAX_IDENTITY_TEXT_CHARS = 256


class BackendTrust(StrEnum):
    """Repository policy classification for one configured tool backend."""

    REPOSITORY = "repository"
    OFFICIAL = "official"
    EXTERNAL = "external"


@dataclass(frozen=True, slots=True)
class ToolBackendIdentity:
    """Bounded, non-secret identity that can participate in resume provenance."""

    backend_id: str
    provider: str
    revision: str
    implementation: str
    trust: BackendTrust

    def __post_init__(self) -> None:
        backend_id = self.backend_id.strip().casefold()
        if _BACKEND_ID.fullmatch(backend_id) is None:
            raise ValueError("backend_id must be a bounded lowercase identifier")
        provider = _identity_text(self.provider, "backend provider")
        revision = _identity_text(self.revision, "backend revision")
        implementation = _identity_text(self.implementation, "backend implementation")
        if not isinstance(self.trust, BackendTrust):
            raise TypeError("backend trust must be BackendTrust")
        object.__setattr__(self, "backend_id", backend_id)
        object.__setattr__(self, "provider", provider)
        object.__setattr__(self, "revision", revision)
        object.__setattr__(self, "implementation", implementation)

    def to_dict(self) -> dict[str, str]:
        return {
            "backend_id": self.backend_id,
            "provider": self.provider,
            "revision": self.revision,
            "implementation": self.implementation,
            "trust": self.trust.value,
        }


@dataclass(frozen=True, slots=True)
class ToolBackendDescriptor:
    """Immutable advertised capability surface for one implementation."""

    identity: ToolBackendIdentity
    capabilities: CapabilityManifest

    def __post_init__(self) -> None:
        if not isinstance(self.identity, ToolBackendIdentity):
            raise TypeError("backend descriptor identity must be ToolBackendIdentity")
        if not isinstance(self.capabilities, CapabilityManifest):
            raise TypeError("backend descriptor capabilities must be CapabilityManifest")

    @property
    def capability_digest(self) -> str:
        payload = [
            _capability_payload(item)
            for item in sorted(
                self.capabilities.capabilities,
                key=lambda capability: capability.name.value,
            )
        ]
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def to_dict(self) -> dict[str, object]:
        return {
            **self.identity.to_dict(),
            "capability_digest": self.capability_digest,
        }


@dataclass(frozen=True, slots=True)
class OneCToolBackend:
    """A concrete OneCTools implementation paired with its durable identity."""

    tools: OneCTools
    identity: ToolBackendIdentity

    def __post_init__(self) -> None:
        if not callable(getattr(self.tools, "capabilities", None)):
            raise TypeError("backend tools must expose OneCTools capabilities")
        if not isinstance(self.identity, ToolBackendIdentity):
            raise TypeError("backend identity must be ToolBackendIdentity")

    @property
    def descriptor(self) -> ToolBackendDescriptor:
        return ToolBackendDescriptor(self.identity, self.tools.capabilities())


@dataclass(frozen=True, slots=True)
class CapabilityBackendSelection:
    """Exact backend selected for one stable semantic capability."""

    capability: CapabilityName
    backend: ToolBackendDescriptor

    def __post_init__(self) -> None:
        if not isinstance(self.capability, CapabilityName):
            raise TypeError("selection capability must be CapabilityName")
        if not isinstance(self.backend, ToolBackendDescriptor):
            raise TypeError("selection backend must be ToolBackendDescriptor")
        advertised = self.backend.capabilities.get(self.capability)
        if advertised is None or not advertised.available:
            reason = "not declared" if advertised is None else advertised.unavailable_reason
            raise ValueError(
                f"backend {self.backend.identity.backend_id!r} cannot be selected for "
                f"{self.capability.value!r}: {reason or 'unavailable'}"
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "capability": self.capability.value,
            "backend": self.backend.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class ToolBackendSelectionManifest:
    """Durable exact capability-to-backend choices for one runtime composition."""

    selections: tuple[CapabilityBackendSelection, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.selections, tuple) or any(
            not isinstance(item, CapabilityBackendSelection) for item in self.selections
        ):
            raise TypeError("backend selections must be CapabilityBackendSelection values")
        names = tuple(item.capability for item in self.selections)
        if len(names) != len(set(names)):
            raise ValueError("backend selection manifest contains duplicate capabilities")

    def get(self, capability: CapabilityName) -> CapabilityBackendSelection | None:
        return next((item for item in self.selections if item.capability is capability), None)

    def to_dict(self) -> dict[str, object]:
        ordered = sorted(self.selections, key=lambda item: item.capability.value)
        return {"selections": [item.to_dict() for item in ordered]}

    @property
    def fingerprint(self) -> str:
        encoded = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class BackendSelectionPolicy:
    """Explicit deterministic preference order; never falls back after execution starts."""

    preferred_backend_ids: tuple[str, ...] = ()
    allowed_trust: tuple[BackendTrust, ...] = (
        BackendTrust.REPOSITORY,
        BackendTrust.OFFICIAL,
        BackendTrust.EXTERNAL,
    )

    def __post_init__(self) -> None:
        ids = tuple(item.strip().casefold() for item in self.preferred_backend_ids)
        if any(_BACKEND_ID.fullmatch(item) is None for item in ids):
            raise ValueError("preferred backend IDs must be bounded lowercase identifiers")
        if len(ids) != len(set(ids)):
            raise ValueError("preferred backend IDs must not contain duplicates")
        if not isinstance(self.allowed_trust, tuple) or not self.allowed_trust:
            raise ValueError("allowed_trust must be a non-empty tuple")
        if any(not isinstance(item, BackendTrust) for item in self.allowed_trust):
            raise TypeError("allowed_trust contains an invalid trust value")
        if len(self.allowed_trust) != len(set(self.allowed_trust)):
            raise ValueError("allowed_trust must not contain duplicates")
        object.__setattr__(self, "preferred_backend_ids", ids)


def select_backend(
    capability: CapabilityName,
    candidates: tuple[ToolBackendDescriptor, ...],
    policy: BackendSelectionPolicy | None = None,
) -> CapabilityBackendSelection:
    """Select one admitted backend before execution; ambiguity fails closed."""

    if not isinstance(capability, CapabilityName):
        raise TypeError("capability must be CapabilityName")
    if not isinstance(candidates, tuple) or any(
        not isinstance(item, ToolBackendDescriptor) for item in candidates
    ):
        raise TypeError("backend candidates must be ToolBackendDescriptor values")
    if policy is None:
        policy = BackendSelectionPolicy()
    if not isinstance(policy, BackendSelectionPolicy):
        raise TypeError("backend selection policy must be BackendSelectionPolicy")
    ids = tuple(item.identity.backend_id for item in candidates)
    if len(ids) != len(set(ids)):
        raise ValueError("backend candidates contain duplicate backend IDs")
    eligible = tuple(
        item
        for item in candidates
        if item.identity.trust in policy.allowed_trust
        and (advertised := item.capabilities.get(capability)) is not None
        and advertised.available
    )
    if policy.preferred_backend_ids:
        by_id = {item.identity.backend_id: item for item in eligible}
        for backend_id in policy.preferred_backend_ids:
            selected = by_id.get(backend_id)
            if selected is not None:
                return CapabilityBackendSelection(capability, selected)
        raise ValueError(
            f"no preferred backend is available for semantic capability {capability.value!r}"
        )
    if len(eligible) != 1:
        state = "unavailable" if not eligible else "ambiguous"
        raise ValueError(f"backend selection for {capability.value!r} is {state}")
    return CapabilityBackendSelection(capability, eligible[0])


@runtime_checkable
class BackendAwareOneCTools(Protocol):
    """Optional provenance surface implemented by composed OneCTools runtimes."""

    def backend_selection(self) -> ToolBackendSelectionManifest: ...


def _capability_payload(capability: Capability) -> dict[str, object]:
    return {
        "name": capability.name.value,
        "available": capability.available,
        "mutation_effect": capability.mutation_effect.value,
        "supports_partial": capability.supports_partial,
        "requires_baseline": capability.requires_baseline,
        "supports_cancellation": capability.supports_cancellation,
        "limitations": sorted(capability.limitations),
        "unavailable_reason": capability.unavailable_reason,
    }


def _identity_text(value: str, field: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    normalized = value.strip()
    if (
        not normalized
        or len(normalized) > _MAX_IDENTITY_TEXT_CHARS
        or "\x00" in normalized
        or "\n" in normalized
        or "\r" in normalized
    ):
        raise ValueError(f"{field} is outside its bound")
    return normalized


__all__ = [
    "BackendAwareOneCTools",
    "BackendSelectionPolicy",
    "BackendTrust",
    "CapabilityBackendSelection",
    "OneCToolBackend",
    "ToolBackendDescriptor",
    "ToolBackendIdentity",
    "ToolBackendSelectionManifest",
    "select_backend",
]
