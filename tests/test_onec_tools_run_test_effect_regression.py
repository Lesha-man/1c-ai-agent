from __future__ import annotations

import pytest

from tools.onec import Capability, CapabilityName, MutationEffect


def test_run_test_requires_infobase_mutation_effect() -> None:
    with pytest.raises(ValueError, match="intrinsic mutation effect"):
        Capability(
            name=CapabilityName.RUN_TEST,
            available=True,
            mutation_effect=MutationEffect.READ_ONLY,
            supports_partial=False,
            requires_baseline=False,
            supports_cancellation=True,
        )

    capability = Capability(
        name=CapabilityName.RUN_TEST,
        available=True,
        mutation_effect=MutationEffect.INFOBASE,
        supports_partial=False,
        requires_baseline=False,
        supports_cancellation=True,
    )
    assert capability.mutation_effect is MutationEffect.INFOBASE
