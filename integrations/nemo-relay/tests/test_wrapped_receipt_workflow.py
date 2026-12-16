# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Follow a wrapped observation from hook stdout to the next Council proposal."""

import json
import re
from dataclasses import replace

import pytest
import test_native_core as core_tests

from nemo_relay_nomos import native_contracts as c
from nemo_relay_nomos.native_broker import _dispatch
from nemo_relay_nomos.native_claude import claude_post, claude_pre
from nemo_relay_nomos.native_codex import codex_post, codex_pre
from nemo_relay_nomos.native_relay import NativeRelayAdapter
from nemo_relay_nomos.verify import verify_plugin_certified


@pytest.fixture(params=["claude", "codex"])
def wrapped_case(request):
    parameters = core_tests.TOOL_SCHEMA["function"]["parameters"]
    if request.param == "claude":
        schema = {"name": core_tests.TOOL_NAME, "input_schema": parameters}
    else:
        schema = {"type": "function", "name": core_tests.TOOL_NAME, "parameters": parameters}
    yield from core_tests.native_case(harness=request.param, schema=schema)


@pytest.mark.parametrize("cite", [False, True], ids=["omit", "select"])
async def test_receipt_reaches_catalog_and_only_selected_result_reaches_council(wrapped_case, cite):
    case = wrapped_case
    claude = case["report"].adapter == "claude"
    api, pre, post = (
        ("anthropic_messages", claude_pre, claude_post)
        if claude
        else ("openai_responses", codex_pre, codex_post)
    )
    name = core_tests.TOOL_NAME
    parameters = core_tests.TOOL_SCHEMA["function"]["parameters"]
    namespace, member = name.rsplit("__", 1)
    if claude:
        tool = {"name": name, "input_schema": parameters}
    else:
        definition = {"type": "function", "name": member, "parameters": parameters}
        tool = {"type": "namespace", "name": namespace, "tools": [definition]}
    session, settings = case["session"], case["settings"]
    report = case["report"]
    hook = c.HookBinding(
        settings.tool_bindings,
        session,
        report.runtime,
        settings.profile,
        report.effective_config_sha256,
        settings.supported_tools,
        settings.limits,
    )

    class Broker:
        async def call(self, method, payload):
            return await _dispatch(case["core"], method, payload, session.activation_id, session.epoch)

    broker = Broker()
    policy = c.RelayPolicy((name,), (), (name,), True, (api,))
    relay = NativeRelayAdapter(
        broker,
        None,
        settings.limits,
        policy,
        lambda: case["now"][0],
        profile=c.CLAUDE_PROFILE if claude else None,
    )
    messages = [{"role": "user", "content": "Record a marker."}]

    async def open_request(call_id):
        binding = replace(case["request"].binding, request_id=call_id, attempt_id=call_id)
        body = {"messages" if claude else "input": messages, "tools": [tool]}
        augmented = await relay.augment(c.ModelRequest(binding, api, body))
        if claude:
            blocks = augmented.body["messages"][-1]["content"]
            instructions = blocks[-1]["text"]
            assert "ev_" not in augmented.body["system"]
            assert "nt_" not in augmented.body["system"]
            if call_id == "first":
                assert "Nomos evidence catalog" not in instructions
            else:
                assert blocks[:-1] == messages[-1]["content"]
                assert "Nomos evidence catalog" in instructions
        else:
            instructions = augmented.body["input"][-1]["content"]
        return augmented.request, instructions

    async def propose(prepared, call_id, evidence):
        request, instructions = prepared
        (turn,) = re.findall(r"Nomos turn: (nt_[0-9a-f]{32})", instructions)
        args = {**core_tests.ARGUMENTS, "nomos": {**core_tests.INTENT, "turn": turn, "evidence": evidence}}
        if claude:
            block = {"type": "tool_use", "id": call_id, "name": name, "input": args}
            body = {"id": "msg-" + call_id, "type": "message", "content": [block], "stop_reason": "tool_use"}
        else:
            block = {
                "type": "function_call",
                "id": "fc-" + call_id,
                "call_id": call_id,
                "namespace": namespace,
                "name": member,
                "arguments": json.dumps(args),
            }
            body = {"id": "resp-" + call_id, "status": "completed", "output": [block]}
        released = await relay.strip_complete(request, c.ProviderResponse(api, body))
        if claude:
            block = released.body["content"][0]
            arguments = block["input"]
            messages.append({"role": "assistant", "content": [block]})
        else:
            block = released.body["output"][0]
            arguments = json.loads(block["arguments"])
            messages.append(block)
        assert arguments == core_tests.ARGUMENTS
        event = {
            "session_id": session.native_session_id,
            "cwd": case["invocation"].context.cwd,
            "tool_name": name,
            "tool_use_id": call_id,
            "tool_input": arguments,
        }
        if not claude:
            event["turn_id"] = "turn-" + call_id
        return event

    first = await propose(await open_request("first"), "first", [])
    allowed = await pre({**first, "hook_event_name": "PreToolUse"}, hook, broker)
    assert allowed.decision == "allow"
    output = {"content": [{"type": "text", "text": "marker recorded"}]}
    observed = await post(
        {**first, "hook_event_name": "PostToolUse", "tool_response": output},
        hook,
        broker,
    )
    hint = json.loads(observed.stdout)["hookSpecificOutput"]["additionalContext"]
    if claude:
        result = {"type": "tool_result", "tool_use_id": "first", "content": json.dumps(output)}
        messages.append({"role": "user", "content": [result, {"type": "text", "text": hint}]})
    else:
        messages.append({"type": "message", "role": "developer", "content": hint})
        messages.append({"type": "function_call_output", "call_id": "first", "output": json.dumps(output)})

    second = await open_request("second")
    (visible_id,) = re.findall(
        r"^- (ev_[0-9a-f]{32}) \| [^\n]+ \| success \| certified \|",
        second[1],
        re.M,
    )
    event = await propose(second, "second", [visible_id] if cite else [])
    case["council"].reply = {"status": "denied", "guidance": ["Review the marker."]}
    denied = await pre({**event, "hook_event_name": "PreToolUse"}, hook, broker)
    assert denied.decision == "deny" and "Review the marker." in denied.stdout
    original, followup = case["council"].calls
    assert original["certified_evidence"] == original["evidence"] == followup["evidence"] == []
    row = case["store"].native_get("evidence", visible_id, now=case["now"][0])["value"]
    signed = row["result"]
    verify_plugin_certified(
        signed,
        case["signer"].public_key_hex,
        executor_id=case["signer"].executor_id,
        agent_id=settings.agent_id,
        council_id=settings.council_id,
        writ_id=row["writ_id"],
    )
    assert followup["certified_evidence"] == ([signed] if cite else [])
