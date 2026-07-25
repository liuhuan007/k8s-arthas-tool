"""Minimal JSON structured-output validation for Model Gateway responses."""

import json
from typing import Any

from services.model_gateway.contracts import StructuredOutputValidationError


def _matches_type(value: Any, expected_type: str) -> bool:
    checks = {
        "object": lambda item: isinstance(item, dict),
        "array": lambda item: isinstance(item, list),
        "string": lambda item: isinstance(item, str),
        "number": lambda item: isinstance(item, (int, float)) and not isinstance(item, bool),
        "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
        "boolean": lambda item: isinstance(item, bool),
        "null": lambda item: item is None,
    }
    check = checks.get(expected_type)
    return True if check is None else check(value)


def _validate_value(value: Any, schema: dict, path: str = "$" ) -> None:
    expected_type = schema.get("type")
    if expected_type and not _matches_type(value, expected_type):
        raise StructuredOutputValidationError(
            f"Structured output property {path} must be {expected_type}"
        )

    if not isinstance(value, dict):
        return

    required = schema.get("required", [])
    if not isinstance(required, list):
        raise StructuredOutputValidationError("Structured output schema required must be an array")
    for key in required:
        if key not in value:
            raise StructuredOutputValidationError(
                f"Structured output is missing required key: {key}"
            )

    properties = schema.get("properties", {})
    if properties is None:
        properties = {}
    if not isinstance(properties, dict):
        raise StructuredOutputValidationError("Structured output schema properties must be an object")

    if schema.get("additionalProperties") is False:
        additional = sorted(set(value) - set(properties))
        if additional:
            raise StructuredOutputValidationError(
                f"Structured output contains additional property: {additional[0]}"
            )

    for key, property_schema in properties.items():
        if key in value and isinstance(property_schema, dict):
            _validate_value(value[key], property_schema, f"{path}.{key}")


def validate_structured_output(content: str, schema: dict) -> Any:
    try:
        value = json.loads(content)
    except (TypeError, ValueError) as exc:
        raise StructuredOutputValidationError(
            "Structured output is not valid JSON"
        ) from exc

    if schema.get("type", "object") == "object" and not isinstance(value, dict):
        raise StructuredOutputValidationError("Structured output root must be object")
    _validate_value(value, schema)
    return value
