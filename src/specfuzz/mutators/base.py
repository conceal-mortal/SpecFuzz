"""Base mutator abstraction and JSON Schema baseline sample helpers.

Why build valid baseline data first?
To test a single mutated field (e.g. setting `budget=0`), every *other* required
field must remain valid so the request can get past shallow 422 validation and
reach real business logic.
"""

from __future__ import annotations

import copy
from abc import ABC, abstractmethod
from typing import Any

from specfuzz.models import EndpointSpec, FuzzCase


def unwrap_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Extract the primary non-null schema from OpenAPI 3.1 `anyOf` / `oneOf` wrappers."""
    for key in ("anyOf", "oneOf"):
        variants = schema.get(key)
        if isinstance(variants, list):
            for variant in variants:
                if isinstance(variant, dict) and variant.get("type") != "null":
                    merged = dict(variant)
                    if "default" in schema and "default" not in merged:
                        merged["default"] = schema["default"]
                    return merged
    return schema


def _sample_string(schema: dict[str, Any]) -> str:
    """Return a valid baseline string respecting common OpenAPI `format` and length bounds."""
    fmt = schema.get("format")
    if fmt == "date":
        return "2026-06-01"
    if fmt == "date-time":
        return "2026-06-01T10:00:00Z"
    if fmt == "email":
        return "tester@example.com"
    if fmt in ("uri", "url"):
        return "https://example.com"
    if fmt == "uuid":
        return "550e8400-e29b-41d4-a716-446655440000"

    text = "sample"
    min_len = schema.get("minLength")
    max_len = schema.get("maxLength")
    if isinstance(min_len, int) and len(text) < min_len:
        text = text.ljust(min_len, "a")
    if isinstance(max_len, int) and max_len >= 0:
        text = text[:max_len]
    return text


def _sample_number(schema: dict[str, Any], *, is_int: bool) -> int | float:
    """Return a positive valid baseline number respecting min/max constraints."""
    value: float = 1.0 if is_int else 100.0

    minimum = schema.get("minimum")
    exclusive_min = schema.get("exclusiveMinimum")
    maximum = schema.get("maximum")
    exclusive_max = schema.get("exclusiveMaximum")

    if isinstance(minimum, (int, float)) and value < minimum:
        value = float(minimum)
    if isinstance(exclusive_min, (int, float)) and value <= exclusive_min:
        value = float(exclusive_min) + 1.0
    if isinstance(maximum, (int, float)) and value > maximum:
        value = float(maximum)
    if isinstance(exclusive_max, (int, float)) and value >= exclusive_max:
        value = float(exclusive_max) - 1.0

    return int(value) if is_int else round(value, 2)


def build_sample_value(schema: dict[str, Any], depth: int = 0) -> Any:
    """Generate a single valid baseline value that satisfies a JSON Schema."""
    if depth > 4 or not isinstance(schema, dict):
        return "sample"

    core = unwrap_schema(schema)

    # 优先使用文档里声明的非空默认值或枚举第一项
    if "default" in core and core["default"] is not None:
        return copy.deepcopy(core["default"])
    enum_values = core.get("enum")
    if isinstance(enum_values, list) and enum_values:
        return copy.deepcopy(enum_values[0])

    schema_type = core.get("type")
    if schema_type == "string":
        return _sample_string(core)
    if schema_type == "integer":
        return _sample_number(core, is_int=True)
    if schema_type == "number":
        return _sample_number(core, is_int=False)
    if schema_type == "boolean":
        return True
    if schema_type == "array":
        item_schema = core.get("items")
        return [build_sample_value(item_schema, depth + 1)] if isinstance(item_schema, dict) else []
    if schema_type == "object" or "properties" in core:
        return build_baseline_object(core, depth=depth + 1)

    return "sample"


def build_baseline_object(schema: dict[str, Any], depth: int = 0) -> dict[str, Any]:
    """Build a baseline JSON object containing required fields (or all fields if none required)."""
    core = unwrap_schema(schema)
    properties = core.get("properties", {})
    if not isinstance(properties, dict):
        return {}

    required = set(core.get("required", []))
    # 如果有必填项就先填齐必填项；没有必填项（如全可选的 query 参数）则按默认值填一份合法对象
    keys_to_fill = [name for name in properties if name in required] or list(properties.keys())

    result: dict[str, Any] = {}
    for field_name in keys_to_fill:
        field_schema = properties.get(field_name)
        if isinstance(field_schema, dict):
            result[field_name] = build_sample_value(field_schema, depth=depth)
    return result


def render_path(endpoint: EndpointSpec, overrides: dict[str, Any] | None = None) -> str:
    """Substitute `{param}` placeholders in an endpoint path with baseline or mutated values."""
    concrete_path = endpoint.path
    overrides = overrides or {}
    for param_name, param_schema in endpoint.path_params.items():
        value = (
            overrides[param_name] if param_name in overrides else build_sample_value(param_schema)
        )
        concrete_path = concrete_path.replace(f"{{{param_name}}}", str(value))
    return concrete_path


class BaseMutator(ABC):
    """Abstract base class for all SpecFuzz fuzzing mutators."""

    name: str = "BaseMutator"

    @abstractmethod
    def generate(self, endpoint: EndpointSpec) -> list[FuzzCase]:
        """Generate fuzz test cases for a single parsed EndpointSpec."""
