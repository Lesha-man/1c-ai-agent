from __future__ import annotations

import json
from collections.abc import Mapping

import pytest

import integrations.llm.openai.adapter as adapter_module
from agent._planner_schema import planner_output_schema
from agent.final_review import FINAL_REVIEW_OUTPUT_SCHEMA
from integrations.llm.openai import OpenAIResponsesSettings
from tools.model import (
    ContextSegment,
    ContextSegmentKind,
    JsonProperty,
    JsonSchema,
    JsonType,
    ModelRequest,
    semantic_tool_schemas,
)
from tools.onec import Capability, CapabilityManifest, CapabilityName, MutationEffect


def _contains_key(value: object, key: str) -> bool:
    if isinstance(value, Mapping):
        return key in value or any(_contains_key(item, key) for item in value.values())
    if isinstance(value, list):
        return any(_contains_key(item, key) for item in value)
    return False


def _string_schemas(value: object) -> tuple[Mapping[str, object], ...]:
    found: list[Mapping[str, object]] = []
    if isinstance(value, Mapping):
        if value.get("type") == "string":
            found.append(value)
        for item in value.values():
            found.extend(_string_schemas(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(_string_schemas(item))
    return tuple(found)


def _property_schema(schema: Mapping[str, object], name: str) -> Mapping[str, object]:
    properties = schema["properties"]
    assert isinstance(properties, Mapping)
    item = properties[name]
    assert isinstance(item, Mapping)
    return item


def test_json_schema_min_length_is_enforced_and_emitted() -> None:
    schema = JsonSchema(JsonType.STRING, min_length=1, max_length=3)

    assert schema.to_json_schema() == {"type": "string", "minLength": 1, "maxLength": 3}
    assert schema.validate_json('"x"', max_chars=16) == '"x"'
    with pytest.raises(ValueError, match="must be non-empty"):
        schema.validate_json('""', max_chars=16)
    with pytest.raises(ValueError, match="min_length cannot exceed max_length"):
        JsonSchema(JsonType.STRING, min_length=2, max_length=1)


def test_planner_schema_requires_non_empty_strings_except_explicit_empty_expected() -> None:
    schema = planner_output_schema().to_json_schema()
    strings = _string_schemas(schema)

    plan = _property_schema(schema, "plan")
    verifications = _property_schema(plan, "verification_steps")
    verification = verifications["items"]
    assert isinstance(verification, Mapping)
    acceptance = _property_schema(verification, "acceptance")
    steps = _property_schema(acceptance, "steps")
    step = steps["items"]
    assert isinstance(step, Mapping)
    expected = _property_schema(step, "expected")

    assert strings
    assert expected.get("minLength") is None
    assert all(item.get("minLength") == 1 for item in strings if item is not expected)


def test_final_review_schema_matches_non_empty_domain_contract() -> None:
    schema = FINAL_REVIEW_OUTPUT_SCHEMA.to_json_schema()
    properties = schema["properties"]
    assert isinstance(properties, Mapping)

    reason = properties["reason"]
    fingerprint = properties["candidate_fingerprint"]
    findings = properties["findings"]
    assert isinstance(reason, Mapping)
    assert isinstance(fingerprint, Mapping)
    assert isinstance(findings, Mapping)
    assert reason.get("minLength") == 1
    assert fingerprint.get("minLength") == 64
    assert fingerprint.get("maxLength") == 64

    finding = findings["items"]
    assert isinstance(finding, Mapping)
    finding_properties = finding["properties"]
    assert isinstance(finding_properties, Mapping)
    for name in ("finding_id", "invariant", "failure_scenario", "suggested_verification"):
        item = finding_properties[name]
        assert isinstance(item, Mapping)
        assert item.get("minLength") == 1
    for name in ("resources", "evidence_ids"):
        array = finding_properties[name]
        assert isinstance(array, Mapping)
        item = array["items"]
        assert isinstance(item, Mapping)
        assert item.get("minLength") == 1

    with pytest.raises(ValueError, match="must be non-empty"):
        FINAL_REVIEW_OUTPUT_SCHEMA.validate_json(
            json.dumps(
                {
                    "decision": "pass",
                    "candidate_fingerprint": "a" * 64,
                    "reason": "",
                    "findings": [],
                }
            ),
            max_chars=16_000,
        )


def test_openai_projection_drops_max_properties_without_weakening_internal_schema() -> None:
    manifest = CapabilityManifest(
        (
            Capability(
                CapabilityName.READ_TEXT,
                True,
                MutationEffect.READ_ONLY,
                True,
                False,
                True,
            ),
        )
    )
    tool = semantic_tool_schemas(manifest)[0]
    output_schema = JsonSchema(
        JsonType.OBJECT,
        properties=(
            JsonProperty(
                "result",
                JsonSchema(
                    JsonType.OBJECT,
                    properties=(
                        JsonProperty(
                            "message",
                            JsonSchema(JsonType.STRING, min_length=1, max_length=64),
                        ),
                        JsonProperty("ok", JsonSchema(JsonType.BOOLEAN)),
                    ),
                    max_properties=2,
                ),
            ),
        ),
        max_properties=1,
    )
    request = ModelRequest(
        request_id="openai-schema-projection",
        segments=(
            ContextSegment(
                "goal",
                ContextSegmentKind.USER_GOAL,
                "Read one source file.",
            ),
        ),
        tools=(tool,),
        output_schema=output_schema,
    )

    internal_tool_schema = tool.arguments.to_json_schema()
    internal_output_schema = output_schema.to_json_schema()
    assert _contains_key(internal_tool_schema, "maxProperties")
    assert _contains_key(internal_output_schema, "maxProperties")
    assert _contains_key(internal_output_schema, "minLength")

    payload = adapter_module._build_request_payload(
        request,
        OpenAIResponsesSettings("configured-model", max_transport_retries=0),
    )
    provider_tools = payload["tools"]
    provider_text = payload["text"]
    assert not _contains_key(provider_tools, "maxProperties")
    assert not _contains_key(provider_text, "maxProperties")
    assert _contains_key(provider_tools, "additionalProperties")
    assert _contains_key(provider_text, "additionalProperties")
    assert _contains_key(provider_text, "minLength")


def test_openai_strict_projection_makes_optional_enum_nullable() -> None:
    output_schema = JsonSchema(
        JsonType.OBJECT,
        properties=(
            JsonProperty(
                "decision",
                JsonSchema(JsonType.STRING, enum_values=("continue", "stop")),
                required=False,
            ),
        ),
    )
    request = ModelRequest(
        request_id="openai-optional-enum-projection",
        segments=(
            ContextSegment(
                "goal",
                ContextSegmentKind.USER_GOAL,
                "Return the requested structured result.",
            ),
        ),
        output_schema=output_schema,
    )

    internal = output_schema.to_json_schema()
    internal_properties = internal["properties"]
    assert isinstance(internal_properties, Mapping)
    internal_decision = internal_properties["decision"]
    assert isinstance(internal_decision, Mapping)
    assert internal_decision["type"] == "string"
    assert internal_decision["enum"] == ["continue", "stop"]

    payload = adapter_module._build_request_payload(
        request,
        OpenAIResponsesSettings("configured-model", max_transport_retries=0),
    )
    provider_text = payload["text"]
    assert isinstance(provider_text, Mapping)
    format_payload = provider_text["format"]
    assert isinstance(format_payload, Mapping)
    assert format_payload["strict"] is True
    provider_schema = format_payload["schema"]
    assert isinstance(provider_schema, Mapping)
    provider_properties = provider_schema["properties"]
    assert isinstance(provider_properties, Mapping)
    provider_decision = provider_properties["decision"]
    assert isinstance(provider_decision, Mapping)
    assert provider_decision["type"] == ["string", "null"]
    assert provider_decision["enum"] == ["continue", "stop", None]
