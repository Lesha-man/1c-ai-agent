from __future__ import annotations

from collections.abc import Mapping

import integrations.llm.openai.adapter as adapter_module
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
                    properties=(JsonProperty("ok", JsonSchema(JsonType.BOOLEAN)),),
                    max_properties=1,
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
