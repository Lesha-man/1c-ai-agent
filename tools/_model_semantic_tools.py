from __future__ import annotations

from ._model_json import JsonProperty, JsonSchema, JsonType
from ._model_request import ToolSchema
from .onec import Capability, CapabilityManifest, CapabilityName

_PATH = JsonSchema(JsonType.STRING, max_length=4096)
_SHORT_TEXT = JsonSchema(JsonType.STRING, max_length=8192)
_CONTENT = JsonSchema(JsonType.STRING, max_length=262_144)
_METADATA_SEGMENT = JsonSchema(JsonType.STRING, max_length=256)
_INSPECTION_SEGMENT = JsonSchema(JsonType.STRING, max_length=128)
_TARGET = JsonSchema(
    JsonType.OBJECT,
    properties=(
        JsonProperty("object_type", _METADATA_SEGMENT),
        JsonProperty("name", _METADATA_SEGMENT),
        JsonProperty(
            "child_path",
            JsonSchema(JsonType.ARRAY, items=_METADATA_SEGMENT, max_items=16),
            required=False,
        ),
    ),
    max_properties=3,
)
_INSPECTION_TARGET = JsonSchema(
    JsonType.OBJECT,
    properties=(
        JsonProperty("object_type", _INSPECTION_SEGMENT),
        JsonProperty("name", _INSPECTION_SEGMENT),
        JsonProperty(
            "ownership",
            JsonSchema(
                JsonType.STRING,
                enum_values=("base", "extension"),
                max_length=16,
            ),
            required=False,
        ),
    ),
    max_properties=3,
)

_DESCRIPTIONS = {
    CapabilityName.SEARCH_CODE: "Search repository-owned 1C source using a bounded text query.",
    CapabilityName.READ_TEXT: "Read one safe repository/workspace-relative source path.",
    CapabilityName.INSPECT_METADATA: (
        "Inspect one 1C metadata object as bounded normalized structural evidence; optionally pin base/extension ownership; never returns raw XML."
    ),
    CapabilityName.WRITE_TEXT: (
        "Replace one authorized source path; execution policy still enforces mutation scope."
    ),
    CapabilityName.DUMP_OBJECTS: (
        "Dump explicitly named 1C metadata targets through the repository-owned capability."
    ),
    CapabilityName.LOAD_CHANGES: (
        "Load explicitly listed source paths through the repository-owned capability."
    ),
    CapabilityName.CHECK_CONFIGURATION: (
        "Run the repository-owned 1C configuration validation capability."
    ),
    CapabilityName.UPDATE_DATABASE: (
        "Run the explicit repository-owned database-configuration update capability."
    ),
    CapabilityName.RUN_TEST: "Run one repository-owned semantic acceptance-test scenario.",
}

_ARGUMENTS = {
    CapabilityName.SEARCH_CODE: JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("query", _SHORT_TEXT),),
        max_properties=1,
    ),
    CapabilityName.READ_TEXT: JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("path", _PATH),),
        max_properties=1,
    ),
    CapabilityName.INSPECT_METADATA: JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("target", _INSPECTION_TARGET),),
        max_properties=1,
    ),
    CapabilityName.WRITE_TEXT: JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("path", _PATH), JsonProperty("content", _CONTENT)),
        max_properties=2,
    ),
    CapabilityName.DUMP_OBJECTS: JsonSchema(
        JsonType.OBJECT,
        properties=(
            JsonProperty(
                "targets",
                JsonSchema(JsonType.ARRAY, items=_TARGET, max_items=64),
            ),
        ),
        max_properties=1,
    ),
    CapabilityName.LOAD_CHANGES: JsonSchema(
        JsonType.OBJECT,
        properties=(
            JsonProperty(
                "paths",
                JsonSchema(JsonType.ARRAY, items=_PATH, max_items=128),
            ),
        ),
        max_properties=1,
    ),
    CapabilityName.CHECK_CONFIGURATION: JsonSchema(JsonType.OBJECT, max_properties=0),
    CapabilityName.UPDATE_DATABASE: JsonSchema(JsonType.OBJECT, max_properties=0),
    CapabilityName.RUN_TEST: JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("scenario", JsonSchema(JsonType.STRING, max_length=512)),),
        max_properties=1,
    ),
}


def semantic_tool_schemas(manifest: CapabilityManifest) -> tuple[ToolSchema, ...]:
    """Expose only available repository-owned semantic capabilities to a model."""

    result: list[ToolSchema] = []
    for capability in manifest.capabilities:
        if not capability.available:
            continue
        result.append(_schema_for_capability(capability))
    return tuple(sorted(result, key=lambda item: item.name.value))


def _schema_for_capability(capability: Capability) -> ToolSchema:
    try:
        description = _DESCRIPTIONS[capability.name]
        arguments = _ARGUMENTS[capability.name]
    except KeyError as exc:
        raise ValueError(
            f"no model-facing schema is registered for semantic capability {capability.name.value}"
        ) from exc
    return ToolSchema._validated(
        name=capability.name,
        description=description,
        arguments=arguments,
        mutation_effect=capability.mutation_effect,
    )
