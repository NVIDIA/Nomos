# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Owned strict parsed-provider boundary tests."""

import dataclasses
import json
from copy import deepcopy

import pytest
from test_native_relay import Broker, adapter, arguments, handle, iterate, response, stream_matrix, tool

from nemo_relay_nomos.native_codec import (
    ResponseCodec,
    bind_schema_token,
    json_bytes,
    prepare_tools,
    refuse,
    schema_inventory,
    strict_arguments,
    tool_schema,
)
from nemo_relay_nomos.native_contracts import NativeError, NativeLimits, ProviderFrame


@pytest.mark.parametrize("raw", ['{"a":1,"a":2}', '{"a":NaN}', "[]", '{"a":Infinity}', '{"a":1} trailing'])
def test_strict_arguments_rejects_ambiguous_or_nonobject_values(raw):
    with pytest.raises(NativeError):
        strict_arguments(raw)


def test_decoded_json_rejects_nonfinite_depth_and_collection_overflow():
    for value in ({"x": float("nan")}, {"x": [None] * 1025}, {"x": {1: "not-string"}}):
        with pytest.raises(NativeError):
            json_bytes(value)
    value = {}
    for _ in range(34):
        value = {"x": value}
    with pytest.raises(NativeError):
        json_bytes(value)


def codec(api="openai_chat", limits=None):
    return ResponseCodec(handle(), api, adapter().policy, limits or NativeLimits())


@pytest.mark.parametrize("api", ["openai_chat", "openai_responses", "anthropic_messages"])
def test_const_inventory_is_exact_and_inbound_reserved_field_refuses(api):
    body = {"tools": [tool(api), tool(api, "control")]}
    original = schema_inventory(api, body, adapter().policy)
    _, augmented = prepare_tools(api, body, adapter().policy, NativeLimits())
    body["tools"] = augmented
    with pytest.raises(NativeError):
        schema_inventory(api, body, adapter().policy)
    bind_schema_token(api, body, adapter().policy, handle().turn_token)
    bound = schema_inventory(api, body, adapter().policy, augmented=True)
    assert bound[0].guarded and not bound[1].guarded
    assert "nomos" not in json.dumps(dataclasses.asdict(original[0]))
    fn = augmented[0].get("function", augmented[0])
    schema = fn.get("parameters", fn.get("input_schema"))
    assert "turn" in schema["properties"]["nomos"]["required"]
    schema["properties"]["nomos"]["properties"]["turn"]["const"] = "foreign"
    with pytest.raises(NativeError):
        schema_inventory(api, body, adapter().policy, augmented=True)


def test_schema_inventory_duplicate_control_only_unknown_format_and_size_refuse():
    policy = adapter().policy
    for body in ({"tools": [tool(), tool()]}, {"tools": [tool(name="control")]}, {"tools": []}):
        with pytest.raises(NativeError):
            schema_inventory("openai_chat", body, policy)
    for api, t in (
        ("openai_responses", {"type": "custom"}),
        ("anthropic_messages", {"type": "web_search"}),
        ("future", {}),
    ):
        with pytest.raises(NativeError):
            tool_schema(api, t, policy)
    for limit in (1, 500):
        with pytest.raises(NativeError):
            prepare_tools("openai_chat", {"tools": [tool()]}, policy, NativeLimits(schema_bytes=limit))


@pytest.mark.parametrize(
    "api,patch",
    [
        ("openai_chat", {"finish_reason": "length"}),
        ("openai_responses", {"status": "incomplete"}),
        ("anthropic_messages", {"stop_reason": "max_tokens"}),
    ],
)
def test_unary_incomplete_refuses(api, patch):
    body = response(api)
    (body["choices"][0] if api == "openai_chat" else body).update(patch)
    with pytest.raises(NativeError):
        codec(api).complete(body)


def test_unary_unsupported_call_ids_shapes_and_names_refuse():
    bodies = []
    for field, value in (("type", "custom"), ("id", None)):
        b = response("openai_chat")
        b["choices"][0]["message"]["tool_calls"][0][field] = value
        bodies.append(b)
    b = response("openai_chat")
    b["choices"][0]["message"]["function_call"] = {}
    bodies.append(b)
    b = response("openai_chat")
    b["choices"][0]["message"]["tool_calls"][0]["function"]["name"] = "unknown"
    bodies.append(b)
    for b in bodies:
        with pytest.raises(NativeError):
            codec().complete(b)
    for api, field in (("openai_responses", "output"), ("anthropic_messages", "content")):
        b = response(api)
        b[field].append({"type": "hosted"})
        with pytest.raises(NativeError):
            codec(api).complete(b)
    with pytest.raises(NativeError):
        codec("future")


def test_duplicate_alias_call_limit_and_changed_item_metadata_refuse():
    c = codec()
    c.add(0, "toy", "call")
    for key, name, alias in ((0, "control", "call"), (1, "toy", "call")):
        with pytest.raises(NativeError):
            c.add(key, name, alias)
    with pytest.raises(NativeError):
        codec(limits=NativeLimits(calls_per_response=0)).add(0, "toy", "call")


def test_chat_aggregate_consistency_and_terminal_guards():
    raw = json.dumps(arguments())
    first = {
        "id": "response",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [{"index": 0, "id": "call", "function": {"name": "toy", "arguments": raw}}]
                },
                "finish_reason": None,
            }
        ],
    }
    final = {
        "id": "response",
        "choices": [
            {
                "index": 0,
                "message": response("openai_chat")["choices"][0]["message"],
                "delta": {},
                "finish_reason": "tool_calls",
            }
        ],
    }
    c = codec()
    c.frame(ProviderFrame("openai_chat", "chunk", deepcopy(first)))
    c.frame(ProviderFrame("openai_chat", "chunk", deepcopy(final)))
    assert len(c.finish("a" * 64, True)) == 1
    for mutation in (
        "index",
        "function_call",
        "tool_index",
        "argument_type",
        "identity",
        "finish",
        "aggregate",
    ):
        c = codec()
        c.frame(ProviderFrame("openai_chat", "chunk", deepcopy(first)))
        b = deepcopy(first)
        if mutation == "index":
            b["choices"][0]["index"] = -1
        if mutation == "function_call":
            b["choices"][0]["delta"]["function_call"] = {}
        if mutation == "tool_index":
            b["choices"][0]["delta"]["tool_calls"][0]["index"] = True
        if mutation == "argument_type":
            b["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"] = {}
        if mutation == "identity":
            b["choices"][0]["delta"]["tool_calls"][0]["id"] = "other"
        if mutation == "finish":
            b["choices"][0]["finish_reason"] = "length"
        if mutation == "aggregate":
            b = deepcopy(final)
            b["choices"][0]["message"]["tool_calls"][0]["id"] = "foreign"
        with pytest.raises(NativeError):
            c.frame(ProviderFrame("openai_chat", "chunk", b))


@pytest.mark.parametrize(
    "event,body",
    [
        ("response.created", {"type": "foreign", "response": {"id": "response"}}),
        ("response.function_call_arguments.delta", {"item_id": "missing", "delta": "{}"}),
        ("response.function_call_arguments.done", {"item_id": "missing", "arguments": "{}"}),
        ("response.completed", {"response": {"id": "response", "status": "incomplete"}}),
    ],
)
def test_responses_unknown_item_or_event_mismatch_refuses(event, body):
    with pytest.raises(NativeError):
        codec("openai_responses").frame(ProviderFrame("openai_responses", event, body))


def test_responses_duplicate_done_and_changed_name_refuse():
    for changed in (False, True):
        c = codec("openai_responses")
        for frame in stream_matrix("openai_responses")[:5]:
            c.frame(frame)
        done = {
            "item_id": "item",
            "arguments": json.dumps(arguments()),
            "name": "changed" if changed else "toy",
        }
        if not changed:
            c.frame(ProviderFrame("openai_responses", "response.function_call_arguments.done", done))
        with pytest.raises(NativeError):
            c.frame(ProviderFrame("openai_responses", "response.function_call_arguments.done", done))


@pytest.mark.parametrize(
    "event,body",
    [
        ("message_start", {"type": "foreign", "message": {"id": "response"}}),
        ("message_start", {"message": {"id": "response", "content": [{"type": "text"}]}}),
        ("content_block_start", {"index": -1, "content_block": {"type": "text"}}),
        ("content_block_start", {"index": 0, "content_block": {"type": "hosted"}}),
        ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "unknown block"}}),
        ("content_block_stop", {"index": 0}),
        ("message_delta", {"delta": {"stop_reason": "max_tokens"}}),
    ],
)
def test_anthropic_invalid_event_or_block_refuses(event, body):
    with pytest.raises(NativeError):
        codec("anthropic_messages").frame(ProviderFrame("anthropic_messages", event, body))


def test_anthropic_wrong_delta_type_nonstring_json_and_unclosed_block_refuse():
    for delta in (
        {"type": "text_delta", "text": "wrong tool block"},
        {"type": "input_json_delta", "partial_json": {}},
        None,
    ):
        c = codec("anthropic_messages")
        c.frame(ProviderFrame("anthropic_messages", "message_start", {"message": {"id": "response"}}))
        c.frame(
            ProviderFrame(
                "anthropic_messages",
                "content_block_start",
                {"index": 0, "content_block": {"type": "tool_use", "name": "toy", "id": "call", "input": {}}},
            )
        )
        with pytest.raises(NativeError):
            if delta is None:
                c.frame(ProviderFrame("anthropic_messages", "message_stop", {}))
            else:
                c.frame(
                    ProviderFrame("anthropic_messages", "content_block_delta", {"index": 0, "delta": delta})
                )


def test_aggregate_only_placeholder_complete_and_missing_arguments():
    for api in ("openai_responses", "anthropic_messages"):
        c = codec(api)
        if api == "openai_responses":
            c.frame(ProviderFrame(api, "response.created", {"response": {"id": "response"}}))
            c.frame(ProviderFrame(api, "response.output_item.added", {"item": response(api)["output"][0]}))
            c.frame(ProviderFrame(api, "response.completed", {"response": response(api)}))
        else:
            for frame in stream_matrix(api):
                if frame.event == "content_block_delta" and frame.body["index"] == 3:
                    continue
                if frame.event == "content_block_start" and frame.body["index"] == 3:
                    frame = ProviderFrame(
                        api,
                        frame.event,
                        {
                            **frame.body,
                            "content_block": {**frame.body["content_block"], "input": arguments()},
                        },
                    )
                c.frame(frame)
        assert len(c.finish("a" * 64, True)) == 1
    c = codec()
    b = response("openai_chat")
    del b["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
    c.complete(b)
    with pytest.raises(NativeError):
        c.finish("a" * 64, False)


def test_control_intent_and_oversize_arguments_refuse():
    for name, args in (
        ("control", arguments()),
        ("toy", {**arguments(), "value": "x" * 33000}),
        ("control", {"value": "x" * 33000}),
    ):
        b = response("openai_responses", args)
        b["output"][0]["name"] = name
        c = codec("openai_responses")
        c.complete(b)
        with pytest.raises(NativeError):
            c.finish("a" * 64, False)
    with pytest.raises(NativeError):
        strict_arguments("x" * 262145)
    with pytest.raises(NativeError):
        strict_arguments("\ud800")
    with pytest.raises(NativeError):
        json_bytes(object())


@pytest.mark.parametrize("index,item_id", [(True, "item"), (-1, "item"), (1, "item"), (0, "foreign")])
def test_responses_item_and_output_index_association_is_exact(index, item_id):
    c = codec("openai_responses")
    for frame in stream_matrix("openai_responses")[:3]:
        c.frame(frame)
    with pytest.raises(NativeError):
        c.frame(
            ProviderFrame(
                "openai_responses",
                "response.function_call_arguments.delta",
                {"item_id": item_id, "output_index": index, "delta": "{}"},
            )
        )


def test_responses_output_index_can_resolve_only_previously_registered_exact_item():
    c = codec("openai_responses")
    frames = stream_matrix("openai_responses")
    for frame in frames[:3]:
        c.frame(frame)
    raw = json.dumps(arguments())
    c.frame(
        ProviderFrame(
            "openai_responses", "response.function_call_arguments.delta", {"output_index": 0, "delta": raw}
        )
    )
    for frame in frames[5:]:
        c.frame(frame)
    assert c.finish("a" * 64, True)[0].key.provider_call_id == "call"


def test_namespaced_offer_has_exact_broker_identity_and_preserves_wire_names():
    from nemo_relay_nomos.native_codec import response_identities

    api = "openai_responses"
    guarded = "mcp__writer__toy"
    control = "mcp__reader__toy"
    policy = dataclasses.replace(
        adapter().policy,
        guarded_tools=(guarded,),
        control_tools=(control,),
        supported_tools=(guarded, control),
    )
    body = {
        "tools": [
            {"type": "namespace", "name": ns, "tools": [tool(api)]} for ns in ("mcp__writer", "mcp__reader")
        ]
    }
    original = deepcopy(body)
    assert response_identities(body) == {guarded: ("mcp__writer", "toy"), control: ("mcp__reader", "toy")}
    inventory = schema_inventory(api, body, policy)
    assert [s.definition["name"] for s in inventory] == [guarded, control]
    clean, prepared = prepare_tools(api, body, policy, NativeLimits())
    assert body == original and clean == inventory
    bind_schema_token(api, {"tools": prepared}, policy, handle().turn_token)
    assert [ns["tools"][0]["name"] for ns in prepared] == ["toy", "toy"]
    augmented = schema_inventory(api, {"tools": prepared}, policy, augmented=True)
    assert (
        augmented[0].definition["parameters"]["properties"]["nomos"]["properties"]["turn"]["const"]
        == handle().turn_token
    )
    assert "nomos" not in augmented[1].definition["parameters"]["properties"]


@pytest.mark.parametrize(
    "mutation", ["namespace", "shape", "empty", "custom", "ambiguous", "duplicate", "flat", "nested"]
)
def test_namespaced_offer_rejects_unbound_or_ambiguous_members(mutation):
    from nemo_relay_nomos.native_codec import response_identities

    ns = {"type": "namespace", "name": "mcp__lab", "tools": [tool("openai_responses")]}
    offers = [ns]
    if mutation == "namespace":
        ns["name"] = "foreign"
    elif mutation == "shape":
        ns["extension"] = None
    elif mutation == "empty":
        ns["tools"] = []
    elif mutation == "custom":
        ns["tools"][0]["type"] = "custom"
    elif mutation == "ambiguous":
        ns["tools"][0]["name"] = "sub__leaf"
    elif mutation == "duplicate":
        offers.append(deepcopy(ns))
    elif mutation == "flat":
        offers.append(tool("openai_responses", "mcp__lab__toy"))
    else:
        ns["tools"][0]["namespace"] = "other"
    with pytest.raises(NativeError):
        response_identities({"tools": offers})


@pytest.mark.parametrize("mismatch", [None, "added", "delta", "done", "snapshot", "alias"])
def test_namespaced_stream_checks_every_identity_and_cleans_every_argument_copy(mismatch):
    api, name, namespace = "openai_responses", "mcp__lab__toy", "mcp__lab"
    policy = dataclasses.replace(
        adapter().policy, supported_tools=(name,), guarded_tools=(name,), control_tools=()
    )
    c = ResponseCodec(handle(), api, policy, NativeLimits(), {name: (namespace, "toy")})
    frames = stream_matrix(api)
    for frame in frames:
        item = frame.body.get("item", {})
        if item.get("type") == "function_call":
            item["namespace"] = namespace
        if frame.event == "response.completed":
            frame.body["response"]["output"][0]["namespace"] = namespace
        if (
            mismatch == "added"
            and frame.event == "response.output_item.added"
            and item.get("type") == "function_call"
        ):
            item.pop("namespace")
            item["name"] = name
        elif mismatch == "delta" and frame.event.endswith("arguments.delta"):
            frame.body["namespace"] = "mcp__foreign"
        elif mismatch == "done" and frame.event.endswith("arguments.done"):
            frame.body["name"] = name
        elif mismatch == "snapshot" and frame.event == "response.completed":
            frame.body["response"]["output"][0]["namespace"] = "mcp__foreign"
        elif mismatch == "alias" and frame.event.endswith("arguments.done"):
            frame.body["call_id"] = "other"
    if mismatch:
        with pytest.raises(NativeError):
            for frame in frames:
                c.frame(frame)
        return
    for frame in frames:
        c.frame(frame)
    captures = c.finish("f" * 64, True)
    assert len(captures) == 1 and captures[0].tool_name == name and captures[0].native_call_alias == "call"
    assert "nomos" not in json.dumps([f.body for f in frames])
    assert frames[-1].body["response"]["output"][0]["namespace"] == namespace


def test_initial_responses_snapshots_with_untracked_calls_are_refused():
    for event in ("response.created", "response.in_progress"):
        frame = ProviderFrame("openai_responses", event, {"response": response("openai_responses")})
        with pytest.raises(NativeError):
            codec("openai_responses").frame(frame)


async def test_completed_refusal_stream_preserves_text_without_captures():
    broker = Broker()
    refusal = "I cannot complete that request."
    message = {
        "id": "message",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "refusal", "refusal": refusal}],
    }
    events = [
        ("response.created", {"response": {"id": "reply", "output": []}}),
        ("response.output_item.added", {"output_index": 0, "item": dict(message, content=[])}),
        (
            "response.refusal.delta",
            {"item_id": "message", "output_index": 0, "content_index": 0, "delta": refusal},
        ),
        (
            "response.refusal.done",
            {"item_id": "message", "output_index": 0, "content_index": 0, "refusal": refusal},
        ),
        ("response.output_item.done", {"output_index": 0, "item": message}),
        ("response.completed", {"response": {"id": "reply", "status": "completed", "output": [message]}}),
    ]
    frames = [ProviderFrame("openai_responses", event, {"type": event, **body}) for event, body in events]
    expected = deepcopy(frames)
    assert [frame async for frame in adapter(broker).strip_stream(handle(), iterate(frames))] == expected
    assert broker.calls == []


def test_unknown_response_diagnostic_is_private():
    for refusal in (refuse("private-data"), refuse(detail="private-data")):
        assert refusal.diagnostic == "native_capture_failed"
        assert "private-data" not in str(refusal)


@pytest.mark.parametrize("reason", ["refusal", "max_tokens", "model_context_window_exceeded"])
@pytest.mark.parametrize("streaming", [False, True])
def test_messages_non_executing_stops_preserve_text_only(reason, streaming):
    api = "anthropic_messages"
    text = {"type": "text", "text": "Provider stopped."}
    c = codec(api)
    if streaming:
        events = [
            ("message_start", {"message": {"id": "message"}}),
            ("content_block_start", {"index": 0, "content_block": text}),
            ("content_block_stop", {"index": 0}),
            ("message_delta", {"delta": {"stop_reason": reason}}),
            ("message_stop", {}),
        ]
        for event, body in events:
            c.frame(ProviderFrame(api, event, body))
    else:
        c.complete({"id": "message", "type": "message", "content": [text], "stop_reason": reason})
    assert c.finish("0" * 64, streaming) == ()


@pytest.mark.parametrize("reason", ["refusal", "max_tokens", "model_context_window_exceeded"])
def test_messages_non_executing_stops_never_release_tools(reason):
    api = "anthropic_messages"
    body = response(api)
    body["stop_reason"] = reason
    with pytest.raises(NativeError):
        codec(api).complete(body)

    tool = next(block for block in body["content"] if block["type"] == "tool_use")
    start = ProviderFrame(api, "message_start", {"message": {"id": "message"}})
    proposed = ProviderFrame(api, "content_block_start", {"index": 0, "content_block": tool})
    stop = ProviderFrame(api, "message_delta", {"delta": {"stop_reason": reason}})
    for first, second in ((stop, proposed), (proposed, stop)):
        c = codec(api)
        c.frame(start)
        c.frame(first)
        with pytest.raises(NativeError):
            c.frame(second)


def test_unselected_stream_preserves_native_business_nomos_and_exact_wire_fragments():
    from nemo_relay_nomos.native_codec import observed_policy
    from nemo_relay_nomos.native_contracts import RelayPolicy

    scope = RelayPolicy(
        ("Bash",),
        (),
        ("Bash",),
        True,
        ("anthropic_messages",),
        observed_tool_inventory=True,
        guarded_tool_names=("Bash", "Edit", "Write"),
    )
    native = {
        "name": "Deferred",
        "description": "Native tool",
        "defer_loading": True,
        "input_schema": {"type": "object", "properties": {"nomos": {"type": "string"}}},
    }
    body = {"tools": [native]}
    clean, offered = prepare_tools("anthropic_messages", body, scope, NativeLimits())
    assert clean[0].definition == native and clean[0].guarded is False
    assert offered == [native] and "required" not in offered[0]["input_schema"]
    policy = observed_policy("anthropic_messages", body, scope)
    decoder = ResponseCodec(handle(), "anthropic_messages", policy, NativeLimits())
    frames = [
        ("message_start", {"message": {"id": "message-native", "content": []}}),
        (
            "content_block_start",
            {
                "index": 0,
                "content_block": {"type": "tool_use", "id": "tool-native", "name": "Deferred", "input": {}},
            },
        ),
        (
            "content_block_delta",
            {"index": 0, "delta": {"type": "input_json_delta", "partial_json": '{ "nomos" : "part'}},
        ),
        (
            "content_block_delta",
            {"index": 0, "delta": {"type": "input_json_delta", "partial_json": ' two" }'}},
        ),
        ("content_block_stop", {"index": 0}),
        ("message_delta", {"delta": {"stop_reason": "tool_use"}}),
        ("message_stop", {}),
    ]
    original = deepcopy(frames)
    for event, value in frames:
        decoder.frame(ProviderFrame("anthropic_messages", event, value))
    assert decoder.finish("a" * 64, True) == ()
    assert frames == original
    assert decoder.business_proposals == [("Deferred", b'{"nomos":"part two"}')]


@pytest.mark.parametrize("default", [False, True, None])
def test_observed_edit_projection_is_shared_and_specific_to_the_stock_default(default):
    from nemo_relay_nomos.native_codec import project_claude_tool
    from nemo_relay_nomos.native_contracts import RelayPolicy

    api = "anthropic_messages"
    policy = RelayPolicy(("Edit",), (), ("Edit",), True, (api,), observed_tool_inventory=True)
    names = ["file_path", "old_string", "new_string"]
    original = {
        "name": "Edit",
        "type": "custom",
        "input_examples": [{"file_path": "example"}],
        "input_schema": {
            "type": "object",
            "required": names,
            "properties": {
                **{name: {"type": "string"} for name in names},
                "replace_all": {"type": "boolean", "default": default},
            },
        },
    }
    frozen = deepcopy(original)
    definitions, tools = prepare_tools(api, {"tools": [original]}, policy, NativeLimits())
    bind_schema_token(api, {"tools": tools}, policy, handle().turn_token)
    assert tools == [project_claude_tool(original, handle().turn_token, True)]
    intent = tools[0]["input_schema"]["properties"]["nomos"]
    assert intent["properties"]["evidence"]["maxItems"] == 5
    assert "input_examples" not in tools[0]
    assert ("replace_all" in tools[0]["input_schema"]["required"]) == (default is False)
    assert definitions[0].definition == original == frozen


@pytest.mark.parametrize(
    "value,diagnostic",
    [
        (None, "edit_replace_all_missing"),
        (True, None),
        (False, None),
        ("false", "invalid_tool_arguments"),
        ("duplicate", "evidence_duplicate"),
        ("stale", "intent_turn_mismatch"),
    ],
)
def test_observed_edit_capture_requires_explicit_boolean_and_distinct_citations(value, diagnostic):
    from nemo_relay_nomos.native_contracts import RelayPolicy

    api = "anthropic_messages"
    policy = RelayPolicy(("Edit",), (), ("Edit",), True, (api,), observed_tool_inventory=True)
    decoder = ResponseCodec(handle(), api, policy, NativeLimits(), stock_edit=True)
    args = dict(file_path="file", old_string="old", new_string="new", nomos=arguments()["nomos"])
    if value == "duplicate":
        args["nomos"]["evidence"] = ["ev_" + "a" * 32] * 2
        args["replace_all"] = False
    elif value == "stale":
        args["nomos"]["turn"] = "nt_" + "e" * 32
        args["replace_all"] = False
    elif value is not None:
        args["replace_all"] = value
    decoder.complete(
        {
            "id": "r",
            "type": "message",
            "role": "assistant",
            "stop_reason": "tool_use",
            "content": [{"type": "tool_use", "id": "edit", "name": "Edit", "input": args}],
        }
    )
    if diagnostic is None:
        (captured,) = decoder.finish("a" * 64, False)
        assert captured.business_arguments["replace_all"] is value
    else:
        with pytest.raises(NativeError) as error:
            decoder.finish("a" * 64, False)
        assert error.value.diagnostic == diagnostic


@pytest.mark.parametrize(
    "observed, bound, supplied",
    [(True, True, None), (True, False, None), (False, True, None), (True, True, "nt_" + "2" * 32)],
)
def test_only_bound_observed_claude_can_omit_turn(observed, bound, supplied):
    api = "anthropic_messages"
    policy = dataclasses.replace(adapter().policy, observed_tool_inventory=observed)
    decoder = ResponseCodec(handle(), api, policy, NativeLimits())
    intent = arguments()["nomos"]
    if supplied is None:
        del intent["turn"]
    else:
        intent["turn"] = supplied
    decoder.complete(response(api, {"nomos": intent}))
    held = (("toy", b'{"value":"held"}'),)
    if not (observed and bound and supplied is None):
        reason = "intent_turn_mismatch" if supplied else "invalid_native_intent"
        with pytest.raises(NativeError, match=reason):
            decoder.finish("a" * 64, False, bind_claude_turn=bound, held=held)
        return
    (call,) = decoder.finish("a" * 64, False, bind_claude_turn=bound, held=held)
    assert call.intent["turn"] == handle().turn_token
    assert call.business_arguments == {"value": "held"}


@pytest.mark.parametrize("count", [5, 6])
def test_observed_claude_limits_supporting_ids_before_release(count):
    api = "anthropic_messages"
    policy = dataclasses.replace(adapter().policy, observed_tool_inventory=True, evidence_enabled=True)
    decoder = ResponseCodec(handle(), api, policy, NativeLimits())
    args = arguments()
    ids = [f"ev_{i:032x}" for i in range(count)]
    args["nomos"]["evidence"] = ids
    decoder.complete(response(api, args))
    if count == 5:
        (captured,) = decoder.finish("a" * 64, False)
        assert captured.intent["evidence"] == ids
    else:
        with pytest.raises(NativeError) as error:
            decoder.finish("a" * 64, False)
        assert error.value.code == "invalid_native_intent"
