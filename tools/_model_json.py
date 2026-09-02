from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from math import isfinite

from ._model_base import (
    MAX_DESCRIPTION_CHARS,
    MAX_JSON_DEPTH,
    MAX_MODEL_JSON_CHARS,
    MAX_SCHEMA_ENUM_VALUES,
    MAX_SCHEMA_PROPERTIES,
    _require_enum,
    _require_finite_number,
    _require_identifier,
    _require_non_negative_int,
)

_SCHEMA_NODE_OVERHEAD_CHARS = 96


class JsonValidationError(ValueError):
    pass


class JsonSchemaExpansionError(ValueError):
    pass


class JsonType(StrEnum):
    OBJECT = "object"
    ARRAY = "array"
    STRING = "string"
    INTEGER = "integer"
    NUMBER = "number"
    BOOLEAN = "boolean"
    NULL = "null"


@dataclass(frozen=True, slots=True)
class JsonProperty:
    name: str
    schema: JsonSchema
    required: bool = True

    def __post_init__(self) -> None:
        _require_identifier(self.name, "JSON property name")
        if not isinstance(self.schema, JsonSchema):
            raise TypeError("JSON property schema must be a JsonSchema")
        if not isinstance(self.required, bool):
            raise TypeError("JSON property required must be a boolean")


@dataclass(frozen=True, slots=True)
class JsonSchema:
    type: JsonType
    description: str = ""
    properties: tuple[JsonProperty, ...] = ()
    items: JsonSchema | None = None
    enum_values: tuple[str, ...] = ()
    max_length: int | None = None
    max_items: int | None = None
    max_properties: int | None = None
    minimum: int | float | None = None
    maximum: int | float | None = None
    min_length: int | None = None

    def __post_init__(self) -> None:
        _require_enum(self.type, JsonType, "JSON schema type")
        if not isinstance(self.description, str):
            raise TypeError("JSON schema description must be a string")
        if len(self.description) > MAX_DESCRIPTION_CHARS:
            raise ValueError("JSON schema description exceeds the contract bound")
        if not isinstance(self.properties, tuple) or any(
            not isinstance(item, JsonProperty) for item in self.properties
        ):
            raise TypeError("JSON schema properties must be a tuple of JsonProperty values")
        if len(self.properties) > MAX_SCHEMA_PROPERTIES:
            raise ValueError("JSON schema contains too many properties")
        if self.items is not None and not isinstance(self.items, JsonSchema):
            raise TypeError("JSON schema items must be a JsonSchema")
        if not isinstance(self.enum_values, tuple) or any(
            not isinstance(item, str) for item in self.enum_values
        ):
            raise TypeError("JSON schema enum_values must be a tuple of strings")
        if len(self.enum_values) > MAX_SCHEMA_ENUM_VALUES:
            raise ValueError("JSON schema contains too many enum values")

        names = tuple(item.name for item in self.properties)
        if len(names) != len(set(names)):
            raise ValueError("JSON object schema contains duplicate property names")
        for bound_name, value in (
            ("max_length", self.max_length),
            ("max_items", self.max_items),
            ("max_properties", self.max_properties),
            ("min_length", self.min_length),
        ):
            if value is not None:
                _require_non_negative_int(value, bound_name)
        if (
            self.min_length is not None
            and self.max_length is not None
            and self.min_length > self.max_length
        ):
            raise ValueError("min_length cannot exceed max_length")
        if self.minimum is not None:
            _require_finite_number(self.minimum, "minimum")
        if self.maximum is not None:
            _require_finite_number(self.maximum, "maximum")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("minimum cannot exceed maximum")
        if len(self.enum_values) != len(set(self.enum_values)):
            raise ValueError("JSON string enum values must be unique")

        if self.type is JsonType.OBJECT:
            if (
                self.items is not None
                or self.enum_values
                or self.max_length is not None
                or self.min_length is not None
            ):
                raise ValueError("object schema has incompatible array/string settings")
            if self.minimum is not None or self.maximum is not None:
                raise ValueError("object schema cannot have numeric bounds")
        elif self.type is JsonType.ARRAY:
            if self.items is None:
                raise ValueError("array schema requires an item schema")
            if (
                self.properties
                or self.enum_values
                or self.max_length is not None
                or self.min_length is not None
            ):
                raise ValueError("array schema has incompatible object/string settings")
            if self.minimum is not None or self.maximum is not None:
                raise ValueError("array schema cannot have numeric bounds")
        elif self.type is JsonType.STRING:
            if self.properties or self.items is not None or self.max_items is not None:
                raise ValueError("string schema has incompatible object/array settings")
            if (
                self.max_properties is not None
                or self.minimum is not None
                or self.maximum is not None
            ):
                raise ValueError("string schema has incompatible bounds")
        elif self.type in {JsonType.INTEGER, JsonType.NUMBER}:
            if self.properties or self.items is not None or self.enum_values:
                raise ValueError("numeric schema has incompatible object/array/string settings")
            if (
                self.max_length is not None
                or self.max_items is not None
                or self.max_properties is not None
                or self.min_length is not None
            ):
                raise ValueError("numeric schema has incompatible size bounds")
        elif (
            self.properties
            or self.items is not None
            or self.enum_values
            or self.max_length is not None
            or self.max_items is not None
            or self.max_properties is not None
            or self.minimum is not None
            or self.maximum is not None
            or self.min_length is not None
        ):
            raise ValueError(f"{self.type.value} schema cannot carry extra constraints")
        _validate_schema_depth(self)

    def validate_json(self, payload: str, *, max_chars: int) -> str:
        if not isinstance(payload, str):
            raise TypeError("JSON payload must be a string")
        if isinstance(max_chars, bool) or not isinstance(max_chars, int):
            raise TypeError("max_chars must be an integer")
        if max_chars <= 0:
            raise ValueError("max_chars must be positive")
        if max_chars > MAX_MODEL_JSON_CHARS:
            raise ValueError("max_chars exceeds the hard model JSON bound")
        if len(payload) > max_chars:
            raise JsonValidationError(f"JSON payload exceeds {max_chars} characters")
        try:
            value = _strict_json_loads(payload)
        except (json.JSONDecodeError, ValueError) as exc:
            raise JsonValidationError("payload is not strict JSON") from exc
        self.validate(value)
        canonical = _canonical_json(value)
        if len(canonical) > max_chars:
            raise JsonValidationError(f"canonical JSON payload exceeds {max_chars} characters")
        return canonical

    def validate(self, value: object) -> None:
        _validate_json_value(self, value, path="$", depth=0)

    def to_json_schema(
        self,
        *,
        max_expansion_chars: int = MAX_MODEL_JSON_CHARS,
    ) -> dict[str, object]:
        if isinstance(max_expansion_chars, bool) or not isinstance(max_expansion_chars, int):
            raise TypeError("max_expansion_chars must be an integer")
        if max_expansion_chars <= 0 or max_expansion_chars > MAX_MODEL_JSON_CHARS:
            raise ValueError("max_expansion_chars must be within the hard model JSON bound")
        budget = _SchemaExpansionBudget(max_expansion_chars)
        return _to_json_schema(self, budget)


@dataclass(slots=True)
class _SchemaExpansionBudget:
    remaining: int

    def consume(self, amount: int) -> None:
        self.remaining -= amount
        if self.remaining < 0:
            raise JsonSchemaExpansionError("JSON schema expansion exceeds its traversal budget")


def _schema_local_cost(schema: JsonSchema) -> int:
    cost = _SCHEMA_NODE_OVERHEAD_CHARS + len(schema.type.value) + len(schema.description)
    cost += sum(len(item.name) + 16 for item in schema.properties)
    cost += sum(len(item) + 8 for item in schema.enum_values)
    for value in (
        schema.max_length,
        schema.max_items,
        schema.max_properties,
        schema.minimum,
        schema.maximum,
        schema.min_length,
    ):
        if value is not None:
            cost += len(str(value)) + 16
    return cost


def _to_json_schema(schema: JsonSchema, budget: _SchemaExpansionBudget) -> dict[str, object]:
    budget.consume(_schema_local_cost(schema))
    result: dict[str, object] = {"type": schema.type.value}
    if schema.description:
        result["description"] = schema.description
    if schema.type is JsonType.OBJECT:
        properties: dict[str, object] = {}
        for item in schema.properties:
            properties[item.name] = _to_json_schema(item.schema, budget)
        result["properties"] = properties
        required = [item.name for item in schema.properties if item.required]
        if required:
            result["required"] = required
        result["additionalProperties"] = False
        if schema.max_properties is not None:
            result["maxProperties"] = schema.max_properties
    elif schema.type is JsonType.ARRAY:
        assert schema.items is not None
        result["items"] = _to_json_schema(schema.items, budget)
        if schema.max_items is not None:
            result["maxItems"] = schema.max_items
    elif schema.type is JsonType.STRING:
        if schema.enum_values:
            result["enum"] = list(schema.enum_values)
        if schema.min_length is not None:
            result["minLength"] = schema.min_length
        if schema.max_length is not None:
            result["maxLength"] = schema.max_length
    elif schema.type in {JsonType.INTEGER, JsonType.NUMBER}:
        if schema.minimum is not None:
            result["minimum"] = schema.minimum
        if schema.maximum is not None:
            result["maximum"] = schema.maximum
    return result


def _validate_schema_depth(root: JsonSchema) -> None:
    stack: list[tuple[JsonSchema, int]] = [(root, 0)]
    deepest_seen: dict[int, int] = {}
    while stack:
        schema, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            raise ValueError("JSON schema exceeds the maximum nesting depth")
        identity = id(schema)
        previous_depth = deepest_seen.get(identity)
        if previous_depth is not None and depth <= previous_depth:
            continue
        deepest_seen[identity] = depth
        if schema.items is not None:
            stack.append((schema.items, depth + 1))
        stack.extend((item.schema, depth + 1) for item in schema.properties)


def _validate_json_value(schema: JsonSchema, value: object, *, path: str, depth: int) -> None:
    if depth > MAX_JSON_DEPTH:
        raise JsonValidationError(f"{path} exceeds the maximum JSON nesting depth")
    if schema.type is JsonType.OBJECT:
        if not isinstance(value, dict):
            raise JsonValidationError(f"{path} must be an object")
        if any(not isinstance(key, str) for key in value):
            raise JsonValidationError(f"{path} object keys must be strings")
        by_name = {item.name: item for item in schema.properties}
        unknown = sorted(set(value) - set(by_name))
        if unknown:
            raise JsonValidationError(f"{path} has unexpected fields: {unknown}")
        missing = sorted(
            item.name for item in schema.properties if item.required and item.name not in value
        )
        if missing:
            raise JsonValidationError(f"{path} is missing required fields: {missing}")
        if schema.max_properties is not None and len(value) > schema.max_properties:
            raise JsonValidationError(f"{path} has too many properties")
        for name, item in value.items():
            _validate_json_value(
                by_name[name].schema,
                item,
                path=f"{path}.{name}",
                depth=depth + 1,
            )
        return
    if schema.type is JsonType.ARRAY:
        if not isinstance(value, list):
            raise JsonValidationError(f"{path} must be an array")
        if schema.max_items is not None and len(value) > schema.max_items:
            raise JsonValidationError(f"{path} has too many items")
        assert schema.items is not None
        for index, item in enumerate(value):
            _validate_json_value(schema.items, item, path=f"{path}[{index}]", depth=depth + 1)
        return
    if schema.type is JsonType.STRING:
        if not isinstance(value, str):
            raise JsonValidationError(f"{path} must be a string")
        if schema.min_length is not None and len(value) < schema.min_length:
            if schema.min_length == 1:
                raise JsonValidationError(f"{path} must be non-empty")
            raise JsonValidationError(f"{path} is below its string bound")
        if schema.max_length is not None and len(value) > schema.max_length:
            raise JsonValidationError(f"{path} exceeds its string bound")
        if schema.enum_values and value not in schema.enum_values:
            raise JsonValidationError(f"{path} has an unsupported enum value")
        return
    if schema.type is JsonType.INTEGER:
        if isinstance(value, bool) or not isinstance(value, int):
            raise JsonValidationError(f"{path} must be an integer")
        _validate_numeric_bounds(schema, value, path)
        return
    if schema.type is JsonType.NUMBER:
        if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
            raise JsonValidationError(f"{path} must be a number")
        if isinstance(value, float) and not isfinite(value):
            raise JsonValidationError(f"{path} must be finite")
        if isinstance(value, Decimal) and not value.is_finite():
            raise JsonValidationError(f"{path} must be finite")
        _validate_numeric_bounds(schema, value, path)
        return
    if schema.type is JsonType.BOOLEAN:
        if not isinstance(value, bool):
            raise JsonValidationError(f"{path} must be a boolean")
        return
    if value is not None:
        raise JsonValidationError(f"{path} must be null")


def _validate_numeric_bounds(schema: JsonSchema, value: float | Decimal, path: str) -> None:
    if schema.minimum is not None and value < schema.minimum:
        raise JsonValidationError(f"{path} is below its minimum")
    if schema.maximum is not None and value > schema.maximum:
        raise JsonValidationError(f"{path} exceeds its maximum")


def _strict_json_loads(payload: str) -> object:
    value: object = json.loads(
        payload,
        parse_float=Decimal,
        parse_constant=_reject_json_constant,
        object_pairs_hook=_strict_json_object,
    )
    return value


def _strict_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key is not allowed: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant is not allowed: {value}")


def _canonical_json(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("non-finite decimal is not valid JSON")
        return str(value)
    if isinstance(value, float):
        if not isfinite(value):
            raise ValueError("non-finite float is not valid JSON")
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    if isinstance(value, list):
        return "[" + ",".join(_canonical_json(item) for item in value) + "]"
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("JSON object keys must be strings")
        items = (
            json.dumps(key, ensure_ascii=False) + ":" + _canonical_json(value[key])
            for key in sorted(value)
        )
        return "{" + ",".join(items) + "}"
    raise TypeError(f"unsupported JSON value type: {type(value).__name__}")
