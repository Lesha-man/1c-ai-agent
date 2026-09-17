from __future__ import annotations

from dataclasses import replace

import pytest

from agent._planner_decode import _decode_metadata_request
from agent._planner_types import MetadataPlanRequest, PlannerValidationError
from agent.plan_codec import plan_from_dict, plan_to_dict
from tests.test_metadata_executor import _request, _state_and_plan
from tools.metadata import (
    AddAttributeRequest,
    AddTabularSectionAttributeRequest,
    MetadataAttributeDefinition,
    MetadataAttributeType,
    MetadataOperationName,
)


def _nested_request() -> AddTabularSectionAttributeRequest:
    return AddTabularSectionAttributeRequest(
        _request().target,
        "Lines",
        MetadataAttributeDefinition("Discount", MetadataAttributeType.number(15, 2)),
    )


def test_metadata_plan_request_binds_operation_to_exact_typed_request() -> None:
    request = _nested_request()
    planned = MetadataPlanRequest(
        MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE,
        request,
    )

    assert planned.request == request
    with pytest.raises(PlannerValidationError, match="does not match"):
        MetadataPlanRequest(MetadataOperationName.ADD_ATTRIBUTE, request)
    with pytest.raises(PlannerValidationError, match="does not match"):
        MetadataPlanRequest(
            MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE,
            AddAttributeRequest(_request().target, request.attribute),
        )


def test_model_metadata_decode_supports_tabular_section_attribute() -> None:
    planned = _decode_metadata_request(
        {
            "operation": MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE.value,
            "target": {"object_type": "Catalog", "name": "GoldenItem"},
            "tabular_section": "Lines",
            "attribute": {
                "name": "Discount",
                "value_type": {
                    "kind": "number",
                    "number_digits": 15,
                    "number_fraction_digits": 2,
                },
            },
        }
    )

    assert planned.operation is MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE
    assert isinstance(planned.request, AddTabularSectionAttributeRequest)
    assert planned.request.tabular_section == "Lines"
    assert planned.request.attribute.value_type == MetadataAttributeType.number(15, 2)


def test_model_metadata_decode_rejects_missing_or_irrelevant_tabular_section() -> None:
    common = {
        "target": {"object_type": "Catalog", "name": "GoldenItem"},
        "attribute": {"name": "Discount", "value_type": {"kind": "boolean"}},
    }
    with pytest.raises(PlannerValidationError, match="requires tabular_section"):
        _decode_metadata_request(
            {
                **common,
                "operation": MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE.value,
            }
        )
    with pytest.raises(PlannerValidationError, match="must not specify"):
        _decode_metadata_request(
            {
                **common,
                "operation": MetadataOperationName.ADD_ATTRIBUTE.value,
                "tabular_section": "Lines",
            }
        )


def test_persisted_plan_round_trip_preserves_second_typed_operation() -> None:
    _, plan = _state_and_plan()
    request = _nested_request()
    nested = replace(
        plan,
        metadata_requests=(
            MetadataPlanRequest(
                MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE,
                request,
            ),
        ),
    )

    payload = plan_to_dict(nested)
    encoded = payload["metadata_requests"]
    assert isinstance(encoded, list)
    assert isinstance(encoded[0], dict)
    assert encoded[0]["tabular_section"] == "Lines"

    decoded = plan_from_dict(payload)
    assert decoded == nested


def test_legacy_add_attribute_plan_encoding_shape_is_unchanged() -> None:
    _, plan = _state_and_plan()

    payload = plan_to_dict(plan)
    encoded = payload["metadata_requests"]
    assert isinstance(encoded, list)
    assert isinstance(encoded[0], dict)
    assert set(encoded[0]) == {"operation", "target", "attribute"}
    assert plan_from_dict(payload) == plan
