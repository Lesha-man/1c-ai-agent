from __future__ import annotations

import pytest

from tools.onec import Capability, CapabilityName, MutationEffect


def test_dump_objects_requires_workspace_mutation_effect() -> None:
    with pytest.raises(ValueError, match="intrinsic mutation effect"):
        Capability(
            name=CapabilityName.DUMP_OBJECTS,
            available=True,
            mutation_effect=MutationEffect.READ_ONLY,
            supports_partial=True,
            requires_baseline=False,
            supports_cancellation=True,
        )

    capability = Capability(
        name=CapabilityName.DUMP_OBJECTS,
        available=True,
        mutation_effect=MutationEffect.WORKSPACE,
        supports_partial=True,
        requires_baseline=True,
        supports_cancellation=True,
    )
    assert capability.mutation_effect is MutationEffect.WORKSPACE
