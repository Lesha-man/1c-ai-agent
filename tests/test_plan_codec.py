from __future__ import annotations

from copy import deepcopy

import pytest

from agent.plan_codec import PlanCodecError, plan_from_dict, plan_to_dict
from tests.executor_test_support import _state_and_plan as code_state_and_plan
from tests.test_metadata_executor import _state_and_plan as metadata_state_and_plan


def test_code_plan_round_trips_through_durable_codec() -> None:
    _, plan = code_state_and_plan()

    restored = plan_from_dict(plan_to_dict(plan))

    assert restored == plan


def test_metadata_plan_round_trips_typed_request() -> None:
    _, plan = metadata_state_and_plan()

    restored = plan_from_dict(plan_to_dict(plan))

    assert restored == plan
    assert restored.metadata_requests == plan.metadata_requests


def test_plan_codec_rejects_unknown_fields() -> None:
    _, plan = code_state_and_plan()
    payload = deepcopy(plan_to_dict(plan))
    payload["provider_native_command"] = "call_tool"

    with pytest.raises(PlanCodecError, match="keys mismatch"):
        plan_from_dict(payload)


def test_plan_codec_revalidates_tampered_source_path() -> None:
    _, plan = code_state_and_plan()
    payload = deepcopy(plan_to_dict(plan))
    resources = payload["resources"]
    assert isinstance(resources, list)
    resource = resources[0]
    assert isinstance(resource, dict)
    resource["reference"] = "../outside.bsl"

    with pytest.raises(PlanCodecError, match="invalid persisted plan"):
        plan_from_dict(payload)


def test_plan_codec_revalidates_tampered_configuration_target() -> None:
    _, plan = metadata_state_and_plan()
    payload = deepcopy(plan_to_dict(plan))
    resources = payload["resources"]
    assert isinstance(resources, list)
    resource = resources[0]
    assert isinstance(resource, dict)
    resource["reference"] = "Catalogs/Unsafe"

    with pytest.raises(PlanCodecError, match="invalid persisted plan"):
        plan_from_dict(payload)
