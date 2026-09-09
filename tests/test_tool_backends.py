from __future__ import annotations

import pytest

from tools.backends import (
    BackendSelectionPolicy,
    BackendTrust,
    ToolBackendDescriptor,
    ToolBackendIdentity,
    ToolBackendSelectionManifest,
    select_backend,
)
from tools.onec import (
    Capability,
    CapabilityManifest,
    CapabilityName,
    MutationEffect,
)


def _capability(
    name: CapabilityName,
    *,
    available: bool = True,
    reason: str | None = None,
) -> Capability:
    effects = {
        CapabilityName.SEARCH_CODE: MutationEffect.READ_ONLY,
        CapabilityName.RUN_TEST: MutationEffect.INFOBASE,
    }
    return Capability(
        name,
        available,
        effects[name],
        supports_partial=True,
        requires_baseline=name is CapabilityName.RUN_TEST,
        supports_cancellation=True,
        limitations=("disposable TEST only",),
        unavailable_reason=reason,
    )


def _backend(
    backend_id: str,
    *,
    trust: BackendTrust,
    capabilities: tuple[Capability, ...],
    revision: str = "1",
) -> ToolBackendDescriptor:
    return ToolBackendDescriptor(
        ToolBackendIdentity(
            backend_id,
            f"{backend_id} provider",
            revision,
            f"{backend_id} adapter",
            trust,
        ),
        CapabilityManifest(capabilities),
    )


def test_backend_identity_and_capability_digest_are_bounded_and_order_stable() -> None:
    first = _backend(
        "repository",
        trust=BackendTrust.REPOSITORY,
        capabilities=(
            _capability(CapabilityName.SEARCH_CODE),
            _capability(CapabilityName.RUN_TEST),
        ),
    )
    reordered = _backend(
        "repository",
        trust=BackendTrust.REPOSITORY,
        capabilities=(
            _capability(CapabilityName.RUN_TEST),
            _capability(CapabilityName.SEARCH_CODE),
        ),
    )

    assert first.capability_digest == reordered.capability_digest
    assert first.to_dict()["capability_digest"] == first.capability_digest
    with pytest.raises(ValueError, match="backend_id"):
        ToolBackendIdentity(
            "../escape",
            "provider",
            "1",
            "adapter",
            BackendTrust.EXTERNAL,
        )
    with pytest.raises(ValueError, match="outside its bound"):
        ToolBackendIdentity(
            "safe",
            "provider\nsecret",
            "1",
            "adapter",
            BackendTrust.EXTERNAL,
        )


def test_policy_selects_two_interchangeable_backends_without_changing_semantics() -> None:
    web = _backend(
        "web",
        trust=BackendTrust.REPOSITORY,
        capabilities=(_capability(CapabilityName.RUN_TEST),),
    )
    alternate = _backend(
        "alternate",
        trust=BackendTrust.OFFICIAL,
        capabilities=(_capability(CapabilityName.RUN_TEST),),
    )

    selected_web = select_backend(
        CapabilityName.RUN_TEST,
        (web, alternate),
        BackendSelectionPolicy(preferred_backend_ids=("web",)),
    )
    selected_alternate = select_backend(
        CapabilityName.RUN_TEST,
        (web, alternate),
        BackendSelectionPolicy(preferred_backend_ids=("alternate",)),
    )

    assert selected_web.capability is selected_alternate.capability
    assert selected_web.backend.identity.backend_id == "web"
    assert selected_alternate.backend.identity.backend_id == "alternate"
    assert (
        ToolBackendSelectionManifest((selected_web,)).fingerprint
        != ToolBackendSelectionManifest((selected_alternate,)).fingerprint
    )


def test_selection_fails_closed_for_ambiguity_unavailable_or_disallowed_trust() -> None:
    repository = _backend(
        "repository",
        trust=BackendTrust.REPOSITORY,
        capabilities=(_capability(CapabilityName.SEARCH_CODE),),
    )
    external = _backend(
        "external",
        trust=BackendTrust.EXTERNAL,
        capabilities=(_capability(CapabilityName.SEARCH_CODE),),
    )
    unavailable = _backend(
        "unavailable",
        trust=BackendTrust.OFFICIAL,
        capabilities=(
            _capability(
                CapabilityName.SEARCH_CODE,
                available=False,
                reason="provider prerequisite is missing",
            ),
        ),
    )

    with pytest.raises(ValueError, match="ambiguous"):
        select_backend(CapabilityName.SEARCH_CODE, (repository, external))
    with pytest.raises(ValueError, match="no preferred backend"):
        select_backend(
            CapabilityName.SEARCH_CODE,
            (repository, unavailable),
            BackendSelectionPolicy(preferred_backend_ids=("unavailable",)),
        )
    with pytest.raises(ValueError, match="unavailable"):
        select_backend(
            CapabilityName.SEARCH_CODE,
            (external,),
            BackendSelectionPolicy(allowed_trust=(BackendTrust.OFFICIAL,)),
        )


def test_selection_manifest_rejects_duplicate_capability_authority() -> None:
    backend = _backend(
        "repository",
        trust=BackendTrust.REPOSITORY,
        capabilities=(_capability(CapabilityName.SEARCH_CODE),),
    )
    selected = select_backend(CapabilityName.SEARCH_CODE, (backend,))

    with pytest.raises(ValueError, match="duplicate capabilities"):
        ToolBackendSelectionManifest((selected, selected))
