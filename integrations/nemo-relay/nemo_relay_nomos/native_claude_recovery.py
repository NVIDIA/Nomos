# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Build a strict private retry schema from an already withheld local Claude proposal."""

from .llm_request import INTENT_FIELDS


def _object(properties: dict) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def _shape(value: object, declared: dict, depth: int, remaining: list[int]) -> dict | None:
    # The compiler sees only existing schema keys and JSON types. Freeform
    # map keys, literals, defaults and descriptions can contain user content.
    remaining[0] -= 1
    if remaining[0] < 0 or depth > 8 or not isinstance(declared, dict):
        return None
    if isinstance(value, dict):
        known = declared.get("properties", {})
        if not isinstance(known, dict) or len(value) > 32 or not value.keys() <= known.keys():
            return None
        properties = {}
        for key, item in value.items():
            shape = _shape(item, known[key], depth + 1, remaining)
            if shape is None:
                return None
            properties[key] = shape
        return _object(properties)
    if isinstance(value, list):
        items = None
        for item in value:
            shape = _shape(item, declared.get("items", {}), depth + 1, remaining)
            if shape is None or (items is not None and shape != items):
                return None
            items = shape
        # An empty array conforms to any item type; exact contents are checked on return.
        return {"type": "array", "items": items or {"type": "string"}}
    types = {str: "string", bool: "boolean", int: "integer", float: "number", type(None): "null"}
    kind = types.get(type(value))
    return {"type": kind} if kind is not None else None


def strict_recovery_tool(tool: dict, arguments: dict, *, evidence: bool) -> dict | None:
    """Build a closed local tool without copying business values or unsupported schema constraints."""
    if not isinstance(tool.get("name"), str) or not isinstance(arguments, dict) or "nomos" in arguments:
        return None
    # Bound compilation work across the whole tree, including array elements.
    schema = _shape(arguments, tool.get("input_schema", {}), 0, [256])
    if schema is None:
        return None
    fields: dict[str, dict] = {key: {"type": "string"} for key in ("turn", *INTENT_FIELDS)}
    if evidence:
        fields["evidence"] = {"type": "array", "items": {"type": "string"}}
    properties = {**schema["properties"], "nomos": _object(fields)}
    return {
        "name": tool["name"],
        "description": "Optional correction for the same proposed action. Abstain if the action is no longer justified.",
        "input_schema": _object(properties),
        "strict": True,
    }


def metadata_recovery_tool(*, evidence: bool, strict: bool, edit: bool) -> dict:
    """The continuation requests intent for an immutable, already-held local action."""
    fields: dict[str, dict] = {key: {"type": "string"} for key in INTENT_FIELDS}
    if evidence:
        fields["evidence"] = {"type": "array", "items": {"type": "string"}}
    properties = {"nomos": _object(fields)}
    if edit:
        properties["replace_all"] = {"type": "boolean"}
    return {
        "description": "Supply oversight details for the held proposal only if it remains justified.",
        "input_schema": _object(properties),
        **({"strict": True} if strict else {}),
    }
