# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Claude corrections at registered 0.11.2 callbacks, including the real Messages request codec."""

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from nemo_relay import AnnotatedLLMRequest, LLMRequest
from nemo_relay.codecs import AnthropicMessagesCodec
from test_native_relay import Broker, RealisticRegistration, Resolver, intent

from nemo_relay_nomos.native_contracts import CLAUDE_PROFILE, NativeError, NativeLimits, RelayPolicy
from nemo_relay_nomos.native_relay import NativeRelayAdapter, register_native_relay

API = "anthropic_messages"
IDS = ["ev_" + "b" * 32, "ev_" + "a" * 32]


class CatalogBroker(Broker):
    async def call(self, method, payload):
        reply = await super().call(method, payload)
        if method == "evidence.catalog":
            assert set(payload["visible_ids"]) == set(IDS)
            return {
                "entries": [
                    {
                        "evidence_id": eid,
                        "tool_name": "Bash",
                        "arguments": {"command": command},
                        "outcome": "success",
                        "created_at": 1,
                    }
                    for eid, command in zip(IDS, ["pwd", "ls -1"], strict=True)
                ]
            }
        return reply


class ExecutionCodec:
    codec = SimpleNamespace(kind="builtin", id=API)

    def __init__(self):
        self.sdk = AnthropicMessagesCodec()

    def resolve_codec(self):
        return self

    async def decode(self, request):
        value = self.sdk.decode(LLMRequest(request["headers"], request["content"]))
        return {
            key: getattr(value, key)
            for key in (
                "messages",
                "instructions",
                "model",
                "params",
                "tools",
                "tool_choice",
                "api_specific",
                "extra",
            )
            if getattr(value, key) is not None
        }


async def registered(profile, *, followup=False):
    context = RealisticRegistration()
    broker = CatalogBroker()
    relay = NativeRelayAdapter(
        broker,
        Resolver(),
        NativeLimits(),
        RelayPolicy(("Bash",), (), ("Bash",), True, (API,)),
        lambda: 0.0,
        profile=profile,
    )
    register_native_relay(context, relay)
    request = {
        "headers": {"anthropic-version": "2023-06-01"},
        "content": {
            "model": "test",
            "system": [{"type": "text", "text": "Governed session."}],
            "max_tokens": 256,
            "messages": [{"role": "user", "content": "List the files. Earlier receipts: " + ", ".join(IDS)}],
            "tools": [
                {
                    "name": "Bash",
                    "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}},
                }
            ],
        },
    }
    if followup:
        request["content"]["messages"].append(
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "prior", "content": "observed"}],
            }
        )
    codec = ExecutionCodec()
    effective = await context.hooks["native-intent-h1"][0]("test", request, await codec.decode(request))
    raw = LLMRequest(request["headers"], request["content"])
    encoded = codec.sdk.encode(AnnotatedLLMRequest(**effective.annotated_request), raw)
    return (
        context,
        broker,
        SimpleNamespace(request_codec=codec, response_codec=codec),
        {
            "headers": encoded.headers,
            "content": encoded.content,
        },
    )


class Proposals:
    def __init__(self, stream, proposals, stop="tool_use"):
        self.stream = stream
        self.proposals = iter(proposals)
        self.requests = []
        self.closed = []
        self.stop = stop

    def call(self, request):
        seq = len(self.requests) + 1
        self.requests.append(deepcopy(request))
        selected = next(self.proposals)
        entries = selected if isinstance(selected, list) else [selected]
        blocks = [
            {
                "type": "tool_use",
                "id": f"toolu_{seq}" if index == 0 else f"toolu_{seq}_{index}",
                "name": "Bash",
                "input": value,
            }
            for index, value in enumerate(entries)
        ]
        if self.stream:

            async def events():
                try:
                    yield {"type": "message_start", "message": {"id": f"msg_{seq}", "content": []}}
                    for index, block in enumerate(blocks):
                        yield {
                            "type": "content_block_start",
                            "index": index,
                            "content_block": {**block, "input": {}},
                        }
                        yield {
                            "type": "content_block_delta",
                            "index": index,
                            "delta": {"type": "input_json_delta", "partial_json": json.dumps(block["input"])},
                        }
                        yield {"type": "content_block_stop", "index": index}
                    yield {"type": "message_delta", "delta": {"stop_reason": self.stop}}
                    yield {"type": "message_stop"}
                finally:
                    self.closed.append(seq)

            return events()

        async def complete():
            return {"type": "message", "id": f"msg_{seq}", "content": blocks, "stop_reason": self.stop}

        return complete()


async def invoke(context, execution, request, model):
    if model.stream:
        return [
            part
            async for part in context.hooks["native-intent-stream-h2"][0]("test", request, execution, model)
        ]
    return await context.hooks["native-intent-h2"][0]("test", request, execution, model)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fault", ["blank_blast_radius", "missing", "wrong_turn", "malformed_evidence"])
async def test_one_correction_preserves_bound_request_and_only_captures_valid_proposal(stream, fault):
    context, broker, execution, request = await registered(CLAUDE_PROFILE)
    original = deepcopy(request)
    good = {"command": "ls -1", "nomos": {**intent(), "evidence": IDS}}
    bad = deepcopy(good)
    if fault == "missing":
        del bad["nomos"]
    else:
        bad["nomos"].update(
            {
                "blank_blast_radius": {"blast_radius": " "},
                "wrong_turn": {"turn": "nt_" + "e" * 32},
                "malformed_evidence": {"evidence": [IDS[0], IDS[0]]},
            }[fault]
        )
    model = Proposals(stream, [bad, good])
    result = await invoke(context, execution, request, model)
    assert "toolu_2" in json.dumps(result) and "toolu_1" not in json.dumps(result)
    assert "nomos" not in json.dumps(result)
    assert len(model.requests) == 2
    first, second = deepcopy(model.requests)
    assert request == original == first
    system1 = first["content"].pop("system")
    system2 = second["content"].pop("system")
    assert first == second
    assert all(eid in json.dumps(system1) for eid in IDS)
    assert system2[:-1] == system1 and "no persistent change" in system2[-1]["text"]
    assert intent()["turn"] in system2[-1]["text"] and '"nomos" inside its input' in system2[-1]["text"]
    (capture,) = [p["captures"][0] for m, p in broker.calls if m == "intent.capture_batch"]
    assert capture["intent"] == good["nomos"]
    assert (
        capture["key"]["provider_response_id"] == "msg_2" and capture["key"]["provider_call_id"] == "toolu_2"
    )
    assert not any(m == "request.cancel" for m, _ in broker.calls)
    if stream:
        assert model.closed == [1, 2]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "case,attempts", [("twice_bad", 2), ("bad_ack", 1), ("other_profile", 1), ("ambiguous_stop", 1)]
)
async def test_terminal_and_ambiguous_cases_fail_closed(stream, case, attempts):
    profile = None if case == "other_profile" else CLAUDE_PROFILE
    context, broker, execution, request = await registered(profile)
    args = {"command": "pwd", "nomos": {**intent(), "blast_radius": ""}}
    if case == "bad_ack":
        args["nomos"] = intent()
        broker.bad = {"receipts": []}
    model = Proposals(stream, [args, args], "end_turn" if case == "ambiguous_stop" else "tool_use")
    if case == "twice_bad":
        outcome = await invoke(context, execution, request, model)
        assert "Nomos withheld" in json.dumps(outcome) and "tool_use" not in json.dumps(outcome)
        assert "pwd" not in json.dumps(outcome)
    else:
        with pytest.raises(NativeError):
            await invoke(context, execution, request, model)
    assert len(model.requests) == attempts
    assert [m for m, _ in broker.calls].count("request.cancel") == 1
    assert [m for m, _ in broker.calls].count("intent.capture_batch") == int(case == "bad_ack")


@pytest.mark.parametrize("stream", [False, True])
async def test_failed_sibling_holds_entire_batch_and_operator_context(stream):
    context, broker, execution, request = await registered(CLAUDE_PROFILE, followup=True)
    good = {"command": "pwd", "nomos": intent()}
    bad = {"command": "ls"}
    model = Proposals(stream, [[good, bad], [bad, good]])
    reply = await invoke(context, execution, request, model)
    assert "Nomos withheld" in json.dumps(reply) and "tool_use" not in json.dumps(reply)
    assert len(model.requests) == 2
    assert [payload["user_context"] for method, payload in broker.calls if method == "request.open"] == [
        "List the files. Earlier receipts: " + ", ".join(IDS)
    ]
    assert not any(method == "intent.capture_batch" for method, _ in broker.calls)
    assert [p["reason"] for m, p in broker.calls if m == "request.cancel"] == [
        "proposal_withheld:intent_missing"
    ]


@pytest.mark.parametrize("stream", [False, True])
async def test_uncertain_cancellation_never_emits_withheld_status(stream):
    context, broker, execution, request = await registered(CLAUDE_PROFILE)
    call = broker.call

    async def unacknowledged(method, payload):
        if method == "request.cancel":
            return {"cancelled": False}
        return await call(method, payload)

    broker.call = unacknowledged
    with pytest.raises(NativeError):
        await invoke(context, execution, request, Proposals(stream, [{"command": "pwd"}] * 2))
