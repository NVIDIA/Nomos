# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json

import pytest
from support import Next, call, turn
from test_local_results import GUARDED, local_call

from nemo_relay_nomos.langchain_result import SCHEMA, project


def continuation(*, content="visible output", error=False, replayable=True, private="private artifact"):
    # The worker forwards this host-owned field without interpreting graph state.
    return {
        "schema": SCHEMA,
        "content": content,
        "is_error": error,
        "result": {"kind": "opaque-host-data", "value": private},
        "cache": {"tool_call_id": "c1", "replayable": replayable},
    }


@pytest.mark.parametrize("error", [True, False])
def test_unverified_host_continuation_keeps_the_original_message_status(error):
    original = continuation(error=error)
    receipt = {
        "status": "continuation_returned",
        "execution_status": "unverified",
        "output": original["content"],
    }
    projected = project(receipt, "c1", "read_file", original)
    assert projected["is_error"] is error
    assert projected["result"] == original["result"]
    assert json.loads(projected["content"]) == receipt


@pytest.mark.parametrize("error", [True, False])
async def test_local_call_replays_typed_result_and_certifies_only_visible_output(setup, error):
    plugin, council, *_ = setup(guard=GUARDED)
    ctx, original = local_call(plugin), continuation(error=error)
    next_ = Next(result=original)
    first = await plugin.h3(ctx, next_)
    replay = await plugin.h3(ctx, next_)
    assert first.result == replay.result and len(next_.calls) == len(council.calls) == 1
    assert first.result["result"] == original["result"] and first.result["is_error"] is error
    visible = json.loads(first.result["content"])
    assert visible["status"] == ("execution_failed" if error else "executed")
    assert visible["error" if error else "output"] == original["content"]
    assert first.annotation["nomos"]["evidence_id"] == visible["evidence_id"]
    record = plugin.store.get(visible["evidence_id"])
    assert record["certified_result"]["success"] is not error
    assert "private artifact" not in json.dumps([visible, record, first.annotation])


@pytest.mark.parametrize("shape", ["call_local", "oversize", "command_without_message"])
async def test_replay_of_framework_state_obeys_portability_and_quota(setup, shape):
    plugin, *_ = setup(guard=GUARDED, limits={"max_result_bytes": 1024})
    original = continuation(
        content=None if shape == "command_without_message" else "visible",
        replayable=shape != "call_local",
        private="x" * (1025 if shape == "oversize" else 50),
    )
    ctx, next_ = local_call(plugin), Next(result=original)
    first = await plugin.h3(ctx, next_)
    replay = await plugin.h3(ctx, next_)
    assert first.result["result"] == original["result"]
    if shape == "command_without_message":
        assert first.result == replay.result == original
        assert first.annotation["nomos"]["status"] == "executed"
    else:
        assert replay.result["result"]["type"] == "langchain_core.messages.tool.ToolMessage"
        assert json.loads(replay.result["content"]) == json.loads(first.result["content"])
    assert len(next_.calls) == 1


@pytest.mark.parametrize("status", ["denied", "native_context_unavailable", "missing_intent"])
async def test_early_and_council_refusals_return_correlated_tool_error(setup, status):
    plugin, council, *_ = setup(status="denied", guard=GUARDED)
    ctx, next_ = local_call(plugin), Next()
    if status == "native_context_unavailable":
        ctx.tool_call_id = "unbound-id"
    elif status == "missing_intent":
        ctx.args.pop("nomos")
    observed = await plugin.h3(ctx, next_)
    assert observed.result["status"] == status
    visible = json.loads(observed.result["content"])
    assert observed.result["is_error"] and visible["status"] == status
    assert observed.result["result"]["value"]["tool_call_id"]["value"] == (ctx.tool_call_id or "")
    assert not next_.calls
    if status == "denied":
        assert observed.result == (await plugin.h3(ctx, next_)).result
        assert len(council.calls) == 1
    else:
        assert not council.calls


async def test_wrong_framework_result_after_dispatch_is_unknown_and_plain_json_keeps_its_contract(setup):
    plugin, *_ = setup(guard=GUARDED, tool_result_format="langchain")
    ctx, next_ = local_call(plugin), Next(result={"ordinary": True})
    observed = await plugin.h3(ctx, next_)
    assert observed.result["is_error"] and len(next_.calls) == 1
    assert json.loads(observed.result["content"])["execution_status"] == "unknown"

    automatic, *_ = setup(guard=GUARDED)
    malformed = continuation(private="sensitive graph state")
    malformed["cache"]["tool_call_id"] = "different-call"
    refused = await automatic.h3(local_call(automatic), Next(result=malformed))
    assert refused.result["execution_status"] == "unknown"
    assert "sensitive graph state" not in json.dumps(refused.result)

    plain, *_ = setup(guard=GUARDED, tool_result_format="json")
    original = continuation(error=True)
    plain_result = (await plain.h3(local_call(plain), Next(result=original))).result
    assert plain_result["status"] == "executed" and plain_result["output"] == original


async def test_remote_executor_and_unguarded_results(setup):
    plugin, *_ = setup(tool_result_format="langchain")
    remote = await plugin.h3(call(turn=turn(plugin), command="ls"), Next())
    visible = json.loads(remote.result["content"])
    assert visible["status"] == "executed" and visible["evidence_status"] == "locally_verified"
    original = continuation()
    passthrough = await plugin.h3(call(name="other"), Next(result=original))
    assert passthrough.result == original and passthrough.annotation == {"original": True}


async def test_relay_langchain_codec_restores_graph_updates_artifacts_and_receipts(setup):
    """Run with the host's optional nemo-relay[langchain] dependencies installed."""
    pytest.importorskip("langchain")
    from langchain_core.messages import ToolMessage
    from langgraph.types import Command
    from nemo_relay.integrations.langchain._tool_codec import LangChainToolResultCodec

    plugin, council, *_ = setup(guard=GUARDED)
    ctx, codec = local_call(plugin), LangChainToolResultCodec("c1")
    msg = ToolMessage(
        name="read_file", tool_call_id="c1", content="user-visible", artifact={"hidden": "artifact"}
    )
    command = Command(update={"messages": [msg], "private_state": 43}, goto="next_node")
    next_ = Next(result=codec.to_json(command))
    for decoder in (codec, LangChainToolResultCodec("c1")):
        reply = decoder.from_json((await plugin.h3(ctx, next_)).result)
        assert (
            isinstance(reply, Command) and reply.goto == "next_node" and reply.update["private_state"] == 43
        )
        message = reply.update["messages"][0]
        assert message.artifact == msg.artifact and message.name == msg.name and message.tool_call_id == "c1"
        receipt = json.loads(message.content)
        assert message.status == "success" and receipt["output"] == "user-visible" and receipt["evidence_id"]
        assert "artifact" not in message.content and "private_state" not in message.content
    assert len(next_.calls) == len(council.calls) == 1

    refused, *_ = setup(status="denied", guard=GUARDED)
    message = LangChainToolResultCodec("c1").from_json((await refused.h3(local_call(refused), Next())).result)
    assert isinstance(message, ToolMessage) and message.status == "error" and message.tool_call_id == "c1"
    assert json.loads(message.content)["status"] == "denied"
