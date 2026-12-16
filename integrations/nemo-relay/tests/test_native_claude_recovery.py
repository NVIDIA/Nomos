# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
import json

import pytest

from nemo_relay_nomos.native_claude_recovery import metadata_recovery_tool, strict_recovery_tool


def test_shape_only_schema_is_closed_recursively_and_does_not_copy_business_literals_or_provider_constraints():
    item = {"properties": {"value": {"type": "string", "maxLength": 1}}}
    tool = {
        "name": "mcp__custom__action",
        "input_schema": {
            "properties": {
                "items": {"type": "array", "items": item, "maxItems": 2},
                "empty": {},
                "number": {"minimum": 10},
                "flag": {},
                "null": {},
                "ratio": {},
            }
        },
        "description": "sensitive description",
    }
    args = {
        "items": [{"value": "private-value"}],
        "empty": [],
        "number": 13,
        "flag": True,
        "null": None,
        "ratio": 2.1,
    }
    out = strict_recovery_tool(tool, args, evidence=True)
    text = json.dumps(out)
    assert all(
        value not in text
        for value in ("private-value", "sensitive description", "minimum", "maxItems", "maxLength")
    )
    schema = out["input_schema"]
    assert out["strict"] is True and out["name"] == tool["name"]
    assert set(schema["required"]) == {*args, "nomos"} and schema["additionalProperties"] is False
    assert schema["properties"]["items"]["items"]["additionalProperties"] is False
    assert schema["properties"]["empty"]["items"] == {"type": "string"}
    assert set(schema["properties"]["nomos"]["required"]) == {
        "turn",
        "description",
        "justification",
        "target_resource",
        "blast_radius",
        "evidence",
    }
    assert (
        "evidence"
        not in strict_recovery_tool(tool, args, evidence=False)["input_schema"]["properties"]["nomos"][
            "properties"
        ]
    )


@pytest.mark.parametrize(
    "tool,args",
    [
        ({}, {}),
        ({"name": "x"}, None),
        ({"name": "x"}, {"nomos": {}}),
        ({"name": "x", "input_schema": {"properties": {}}}, {"user-generated-map-key": "private"}),
        ({"name": "x", "input_schema": {"properties": {"a": {}}}}, {"a": [1, "ambiguous"]}),
        ({"name": "x", "input_schema": {"properties": {"a": None}}}, {"a": "private"}),
        ({"name": "x", "input_schema": {"properties": {"a": {"items": {}}}}}, {"a": [{"not_declared": 1}]}),
        ({"name": "x", "input_schema": {"properties": {"a": {}}}}, {"a": object()}),
    ],
)
def test_unsupported_shapes_fall_back_without_caching_business_data(tool, args):
    assert strict_recovery_tool(tool, args, evidence=False) is None


def test_large_arrays_and_nested_breadth_exhaust_single_compiler_budget():
    tool = {"name": "custom", "input_schema": {"properties": {"items": {"items": {}}}}}
    assert strict_recovery_tool(tool, {"items": [1] * 254}, evidence=False) is not None
    assert strict_recovery_tool(tool, {"items": [1] * 255}, evidence=False) is None


def test_sibling_arrays_share_one_compiler_budget():
    tool = {"name": "custom", "input_schema": {"properties": {"left": {"items": {}}, "right": {"items": {}}}}}
    # The object and both arrays consume three of the 256 available nodes.
    assert strict_recovery_tool(tool, {"left": [1] * 126, "right": [1] * 127}, evidence=False) is not None
    assert strict_recovery_tool(tool, {"left": [1] * 126, "right": [1] * 128}, evidence=False) is None


@pytest.mark.parametrize("strict, edit, evidence", [(True, False, True), (False, True, False)])
def test_metadata_only_recovery_schemas_exclude_private_turn_and_business_inputs(strict, edit, evidence):
    tool = metadata_recovery_tool(evidence=evidence, strict=strict, edit=edit)
    assert tool.get("strict", False) is strict
    schema = tool["input_schema"]
    intent = schema["properties"]["nomos"]
    for node in [schema, intent]:
        assert node["additionalProperties"] is False
        assert set(node["properties"]) == set(node["required"])
    assert set(schema["properties"]) == ({"nomos", "replace_all"} if edit else {"nomos"})
    assert "turn" not in intent["properties"]
    assert ("evidence" in intent["properties"]) is evidence
