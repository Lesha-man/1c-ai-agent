from __future__ import annotations

from collections.abc import Mapping

import integrations.llm.openai.adapter as adapter_module
from agent._planner_schema import planner_output_schema
from integrations.llm.openai import OpenAIResponsesSettings
from tools.model import (
    ContextSegment,
    ContextSegmentKind,
    JsonProperty,
    JsonSchema,
    JsonType,
    ModelRequest,
)


def _request(schema: JsonSchema) -> ModelRequest:
    return ModelRequest(
        request_id="openai-strict-optional-output",
        segments=(
            ContextSegment(
                "goal",
                ContextSegmentKind.USER_GOAL,
                "Return the requested structured result.",
            ),
        ),
        output_schema=schema,
    )


def _assert_all_object_properties_required(value: object) -> None:
    if isinstance(value, Mapping):
        properties = value.get("properties")
        if isinstance(properties, Mapping):
            required = value.get("required")
            assert isinstance(required, list)
            assert set(required) == set(properties)
        for item in value.values():
            _assert_all_object_properties_required(item)
    elif isinstance(value, list):
        for item in value:
            _assert_all_object_properties_required(item)


def test_planner_output_projection_is_strict_with_nullable_optional_fields() -> None:
    request = _request(planner_output_schema())

    payload = adapter_module._build_request_payload(
        request,
        OpenAIResponsesSettings("configured-model", max_transport_retries=0),
    )

    text = payload["text"]
    assert isinstance(text, Mapping)
    format_payload = text["format"]
    assert isinstance(format_payload, Mapping)
    assert format_payload["strict"] is True
    provider_schema = format_payload["schema"]
    assert isinstance(provider_schema, Mapping)
    _assert_all_object_properties_required(provider_schema)

    properties = provider_schema["properties"]
    assert isinstance(properties, Mapping)
    plan = properties["plan"]
    documentation = properties["documentation_request"]
    assert isinstance(plan, Mapping)
    assert isinstance(documentation, Mapping)
    assert plan["type"] == ["object", "null"]
    assert documentation["type"] == ["object", "null"]

    plan_properties = plan["properties"]
    assert isinstance(plan_properties, Mapping)
    metadata_requests = plan_properties["metadata_requests"]
    assert isinstance(metadata_requests, Mapping)
    assert metadata_requests["type"] == ["array", "null"]


def test_provider_optional_null_is_removed_before_internal_validation() -> None:
    schema = JsonSchema(
        JsonType.OBJECT,
        properties=(
            JsonProperty("decision", JsonSchema(JsonType.STRING, min_length=1, max_length=32)),
            JsonProperty(
                "note",
                JsonSchema(JsonType.STRING, min_length=1, max_length=64),
                required=False,
            ),
        ),
        max_properties=2,
    )
    request = _request(schema)
    response = {
        "status": "completed",
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": '{"decision":"continue","note":null}',
                    }
                ],
            }
        ],
    }

    result = adapter_module._normalize_provider_response(request, response)

    assert result.succeeded
    assert result.structured_output_json == '{"decision":"continue"}'


def test_provider_non_null_optional_value_remains_subject_to_internal_schema() -> None:
    schema = JsonSchema(
        JsonType.OBJECT,
        properties=(
            JsonProperty("decision", JsonSchema(JsonType.STRING, min_length=1, max_length=32)),
            JsonProperty(
                "note",
                JsonSchema(JsonType.STRING, min_length=1, max_length=64),
                required=False,
            ),
        ),
        max_properties=2,
    )
    request = _request(schema)
    response = {
        "status": "completed",
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": '{"decision":"continue","note":"kept"}',
                    }
                ],
            }
        ],
    }

    result = adapter_module._normalize_provider_response(request, response)

    assert result.succeeded
    assert result.structured_output_json == '{"decision":"continue","note":"kept"}'
