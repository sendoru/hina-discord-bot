"""Canonical local-tool schema validation and strict wire projection.

The declarations use a bounded JSON Schema subset. Reject unsupported schema
keywords at registration rather than silently ignoring constraints. Provider
projections never replace the authoritative execution schema.
"""

from __future__ import annotations

import math
import re
from copy import deepcopy

_TYPES = {"object", "array", "string", "integer", "number", "boolean", "null"}
_COMMON = {"type", "description", "title", "enum", "default"}
_KEYWORDS = {
    "object": {"properties", "required", "additionalProperties"},
    "array": {"items", "minItems", "maxItems"},
    "string": {"minLength", "maxLength", "pattern"},
    "integer": {"minimum", "maximum"},
    "number": {"minimum", "maximum"},
    "boolean": set(),
    "null": set(),
}


def check_schema(schema: dict) -> None:
    """Fail early on unsupported declaration shapes (not a general schema engine)."""
    if (not isinstance(schema, dict) or not isinstance(schema.get("type"), str)
            or schema["type"] not in _TYPES):
        raise ValueError("Unsupported local tool schema type")
    kind = schema["type"]
    if set(schema) - _COMMON - _KEYWORDS[kind]:
        raise ValueError("Unsupported local tool schema keyword")
    if "enum" in schema and (not isinstance(schema["enum"], list) or not schema["enum"]
                             or not all(_matches(value, kind) for value in schema["enum"])):
        raise ValueError("Invalid local tool enum")
    for keyword in ("minItems", "maxItems", "minLength", "maxLength"):
        if keyword in schema and (type(schema[keyword]) is not int or schema[keyword] < 0):
            raise ValueError("Invalid local tool length constraint")
    for keyword in ("minimum", "maximum"):
        if keyword in schema and not _matches(schema[keyword], "number"):
            raise ValueError("Invalid local tool numeric constraint")
    for low, high in (("minItems", "maxItems"), ("minLength", "maxLength"), ("minimum", "maximum")):
        if low in schema and high in schema and schema[low] > schema[high]:
            raise ValueError("Contradictory local tool bounds")
    if kind == "object":
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if (not isinstance(properties, dict) or not all(isinstance(key, str) for key in properties)
                or not isinstance(required, list)
                or not all(isinstance(key, str) and key in properties for key in required)
                or type(schema.get("additionalProperties", True)) is not bool):
            raise ValueError("Invalid local tool object schema")
        for child in properties.values():
            check_schema(child)
    elif kind == "array":
        check_schema(schema.get("items"))
    elif kind == "string" and "pattern" in schema:
        re.compile(schema["pattern"])


def _matches(value, kind):
    if kind == "integer":
        # No implicit conversion: handlers expect Python integers, not booleans or floats.
        return type(value) is int
    if kind == "number":
        return type(value) is int or type(value) is float and math.isfinite(value)
    return isinstance(value, {"object": dict, "array": list, "string": str,
                              "boolean": bool, "null": type(None)}[kind])


def argument_error(schema, value, path="arguments") -> str | None:
    """Return a correction hint containing only schema metadata, never input text."""
    kind = schema["type"]
    if not _matches(value, kind):
        return f"{path}: expected {kind}"
    if "enum" in schema and not any(
        type(value) is type(option) and value == option for option in schema["enum"]
    ):
        return f"{path}: must match declared enum"
    if kind == "object":
        properties = schema.get("properties", {})
        missing = [key for key in schema.get("required", ()) if key not in value]
        if missing:
            return f"{path}: missing required fields: {', '.join(missing)}"
        if schema.get("additionalProperties") is False and value.keys() - properties.keys():
            return f"{path}: unknown fields present; only declared fields allowed"
        for key, child in properties.items():
            if key in value and (error := argument_error(child, value[key], f"{path}.{key}")):
                return error
    elif kind in {"array", "string"}:
        low, high = ("minItems", "maxItems") if kind == "array" else ("minLength", "maxLength")
        if low in schema and len(value) < schema[low]:
            return f"{path}: {low}={schema[low]}"
        if high in schema and len(value) > schema[high]:
            return f"{path}: {high}={schema[high]}"
        if kind == "array":
            for item in value:
                if error := argument_error(schema["items"], item, f"{path}[]"):
                    return error
        elif "pattern" in schema and re.search(schema["pattern"], value) is None:
            return f"{path}: must match declared pattern"
    elif kind in {"integer", "number"}:
        if "minimum" in schema and value < schema["minimum"]:
            return f"{path}: minimum={schema['minimum']}"
        if "maximum" in schema and value > schema["maximum"]:
            return f"{path}: maximum={schema['maximum']}"
    return None


def _strict_schema(schema):
    """Project closed objects to all-required, with null as the omission sentinel."""
    kind = schema["type"]
    result = deepcopy(schema)
    result.pop("default", None)  # annotation only, not a strict wire constraint
    if kind == "object":
        # Never change the meaning of an intentionally open object.
        if schema.get("additionalProperties") is not False:
            raise ValueError("Open object cannot be projected to strict mode")
        properties = {}
        for key, child in schema.get("properties", {}).items():
            projected = _strict_schema(child)
            if key not in schema.get("required", ()) and child["type"] != "null":
                projected["type"] = [projected["type"], "null"]
                if "enum" in projected:
                    projected["enum"].append(None)
            properties[key] = projected
        result.update(properties=properties, required=list(properties))
    elif kind == "array":
        result["items"] = _strict_schema(schema["items"])
    return result


def strict_wire_tools(tools, *, enabled: bool, explicit_nonstrict: bool = False):
    """Return independent wire declarations and names actually projected to strict."""
    wire, strict = [], set()
    for tool in tools:
        if tool.get("type") != "function":
            wire.append(tool)
            continue
        projected = None
        if enabled:
            try:
                schema = tool.get("parameters")
                check_schema(schema)
                if schema["type"] == "object":
                    projected = _strict_schema(schema)
            except (ValueError, TypeError, re.error):
                pass
        if projected is not None:
            wire.append({**tool, "parameters": projected, "strict": True})
            strict.add(tool["name"])
        elif explicit_nonstrict:
            # Responses may implicitly normalize an omitted strict flag.
            wire.append({**tool, "strict": False})
        else:
            wire.append(tool)
    return wire, frozenset(strict)


def omit_strict_nulls(schema, value):
    """Decode only provider-confirmed strict omission sentinels, without coercion."""
    if schema["type"] == "object" and isinstance(value, dict):
        properties = schema.get("properties", {})
        required = schema.get("required", ())
        return {
            key: omit_strict_nulls(properties[key], item) if key in properties else item
            for key, item in value.items()
            if not (key in properties and key not in required and item is None
                    and properties[key]["type"] != "null")
        }
    if schema["type"] == "array" and isinstance(value, list):
        return [omit_strict_nulls(schema["items"], item) for item in value]
    return value
