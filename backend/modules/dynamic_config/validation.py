"""A bounded, inline JSON Schema contract for service configuration."""

import hashlib
import json

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from platform_backend.common.errors import DomainError

DIALECT = "https://json-schema.org/draft/2020-12/schema"
# Exclude remote references, unbounded regular expressions and external formats.
KEYWORDS = {
    "$schema",
    "type",
    "title",
    "description",
    "default",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "enum",
    "const",
    "anyOf",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "minProperties",
    "maxProperties",
}


def canonical(value):
    stack = [(value, 0)]
    nodes = 0
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if nodes > 4096 or depth > 24:
            raise DomainError("invalid_input", "Configuration document is too complex")
        if isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
    try:
        encoded = json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False)
    except ValueError:
        raise DomainError(
            "invalid_input", "Configuration must contain valid JSON"
        ) from None
    if len(encoded) > 65536:
        raise DomainError("invalid_input", "Configuration document exceeds 64 KiB")
    return encoded.encode()


def check_keywords(schema):
    if not isinstance(schema, dict):
        return  # The meta-schema validates boolean and malformed schema nodes.
    if schema.keys() - KEYWORDS or schema.get("$schema", DIALECT) != DIALECT:
        raise DomainError(
            "invalid_input", "Unsupported configuration schema keyword or dialect"
        )
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for child in properties.values():
            check_keywords(child)
    for key in ("items", "additionalProperties"):
        check_keywords(schema.get(key))
    branches = schema.get("anyOf")
    if isinstance(branches, list):
        for branch in branches:
            check_keywords(branch)


def validate_values(schema, values):
    canonical(values)
    error = next(Draft202012Validator(schema).iter_errors(values), None)
    if error:
        path = ".".join(map(str, error.absolute_path)) or "config"
        keyword = error.validator
        if keyword == "required":
            missing = [
                name for name in error.validator_value if name not in error.instance
            ]
            raise DomainError(
                "invalid_input", f"{path}: required fields: {', '.join(missing)}"
            )
        raise DomainError("invalid_input", f"{path}: failed validation ({keyword})")


def check_defaults(schema):
    if not isinstance(schema, dict):
        return
    if "default" in schema:
        validate_values(schema, schema["default"])
    for child in schema.get("properties", {}).values():
        check_defaults(child)
    for key in ("items", "additionalProperties"):
        check_defaults(schema.get(key))
    for branch in schema.get("anyOf", []):
        check_defaults(branch)


def schema_version(schema):
    encoded = canonical(schema)
    check_keywords(schema)
    if (
        schema.get("type") != "object"
        or schema.get("additionalProperties") is not False
    ):
        raise DomainError(
            "invalid_input",
            "Root schema must be an object with additionalProperties: false",
        )
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise DomainError("invalid_input", "Invalid JSON Schema") from None
    check_defaults(schema)
    return hashlib.sha256(encoded).hexdigest()
