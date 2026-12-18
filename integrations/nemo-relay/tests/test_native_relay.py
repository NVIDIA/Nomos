# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Owned adapter tests: capture acknowledgment is the release boundary."""

import asyncio
import dataclasses
import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from nemo_relay import AnnotatedLLMRequest, LLMRequest
from nemo_relay.codecs import AnthropicMessagesCodec

from nemo_relay_nomos.native_contracts import (
    CLAUDE_PROFILE,
    ModelRequest,
    NativeError,
    NativeLimits,
    ProviderFrame,
    ProviderResponse,
    RelayPolicy,
    RequestBinding,
    RequestHandle,
    SessionBinding,
)
from nemo_relay_nomos.native_relay import NativeRelayAdapter, register_native_relay


def binding():
    return RequestBinding(
        SessionBinding("activation", "epoch", "subject", "session", "agent"), "request", "attempt", "route"
    )


def handle():
    return RequestHandle(binding(), "nt_" + "1" * 32, "a" * 64, "b" * 64, "c" * 64)


def intent():
    return {
        "turn": handle().turn_token,
        "description": "read toy",
        "justification": "test",
        "target_resource": "toy",
        "blast_radius": "none",
    }


def arguments():
    return {"value": "日本語", "number": 1.0, "nomos": intent()}


def tool(api="openai_chat", name="toy"):
    schema = {"type": "object", "properties": {"value": {"type": "string"}}}
    if api == "openai_chat":
        return {"type": "function", "function": {"name": name, "parameters": schema, "opaque": 1}}
    if api == "openai_responses":
        return {"type": "function", "name": name, "parameters": schema, "opaque": 1}
    return {"name": name, "input_schema": schema, "opaque": 1}


class Resolver:
    async def resolve(self, scope):
        return binding()


class Broker:
    def __init__(self):
        self.calls = []
        self.bad = None

    async def call(self, method, payload):
        self.calls.append((method, deepcopy(payload)))
        if method == "request.open":
            return {"request": dataclasses.asdict(handle())}
        if method == "intent.capture_batch":
            receipts = [
                {"key": c["key"], "capture_id": f"capture-{i}", "committed": True}
                for i, c in enumerate(payload["captures"])
            ]
            return self.bad if self.bad is not None else {"receipts": receipts}
        if method == "request.cancel":
            return {"cancelled": True}
        if method == "evidence.catalog":
            return {"entries": []}
        raise AssertionError(method)


def adapter(broker=None, limits=None):
    return NativeRelayAdapter(
        broker or Broker(),
        Resolver(),
        limits or NativeLimits(),
        RelayPolicy(
            ("toy",),
            ("control",),
            ("toy", "control"),
            False,
            ("openai_chat", "openai_responses", "anthropic_messages"),
        ),
        lambda: 0.0,
    )


def response(api, args=None):
    args = arguments() if args is None else args
    if api == "openai_chat":
        return {
            "id": "response",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "call",
                                "type": "function",
                                "function": {"name": "toy", "arguments": json.dumps(args)},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"total_tokens": 20},
        }
    if api == "openai_responses":
        return {
            "id": "response",
            "status": "completed",
            "output": [
                {
                    "type": "function_call",
                    "id": "item",
                    "call_id": "call",
                    "name": "toy",
                    "arguments": json.dumps(args),
                }
            ],
        }
    return {
        "id": "response",
        "type": "message",
        "content": [
            {"type": "thinking", "thinking": "opaque", "signature": "signed"},
            {"type": "tool_use", "id": "call", "name": "toy", "input": args},
        ],
        "stop_reason": "tool_use",
    }


@pytest.mark.parametrize("api", ["openai_chat", "openai_responses", "anthropic_messages"])
async def test_h1_records_clean_schema_and_uses_broker_turn(api):
    broker = Broker()
    body = {
        "tools": [tool(api), tool(api, "control")],
        "messages": [{"role": "user", "content": "read the toy"}],
    }
    if api == "openai_responses":
        body["input"] = body.pop("messages")
    original = deepcopy(body)
    out = await adapter(broker).augment(ModelRequest(binding(), api, body))
    assert out.request == handle()
    assert broker.calls[0][0] == "request.open"
    schemas = broker.calls[0][1]["schemas"]
    assert schemas[0]["guarded"] is True and schemas[1]["guarded"] is False
    assert "nomos" not in json.dumps(schemas)
    assert "nomos" in json.dumps(out.body["tools"][0])
    assert "nomos" not in json.dumps(out.body["tools"][1])
    assert handle().turn_token in json.dumps(out.body)
    assert body == original


@pytest.mark.parametrize("api", ["openai_chat", "openai_responses", "anthropic_messages"])
async def test_unary_strips_before_release_and_commits_exact_call(api):
    broker = Broker()
    original = response(api)
    out = await adapter(broker).strip_complete(handle(), ProviderResponse(api, original))
    assert '"nomos"' not in json.dumps(out.body)
    assert original == response(api)
    capture = broker.calls[0][1]["captures"][0]
    assert capture["business_arguments"] == {"value": "日本語", "number": 1.0}
    assert capture["intent"] == intent()
    assert capture["key"]["provider_response_id"] == "response"
    assert capture["key"]["provider_call_id"] == capture["native_call_alias"] == "call"
    assert len(capture["source_response_sha256"]) == 64


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"receipts": []},
        {"receipts": [{"committed": True}]},
        {"receipts": "yes"},
        {"receipts": [], "extra": 1},
    ],
)
async def test_malformed_capture_ack_releases_nothing_and_cancels(bad):
    broker = Broker()
    broker.bad = bad
    with pytest.raises(NativeError):
        await adapter(broker).strip_complete(
            handle(), ProviderResponse("openai_chat", response("openai_chat"))
        )
    assert broker.calls[-1][0] == "request.cancel"


async def chat_frames():
    raw = json.dumps(arguments())
    for piece in (raw[:30], raw[30:]):
        yield ProviderFrame(
            "openai_chat",
            "chunk",
            {
                "id": "response",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call",
                                    "type": "function",
                                    "function": {"name": "toy", "arguments": piece},
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            },
        )
    yield ProviderFrame(
        "openai_chat",
        "chunk",
        {
            "id": "response",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            "usage": {"total_tokens": 20},
        },
    )


async def test_stream_buffers_all_frames_and_removes_private_fragments():
    broker = Broker()
    stream = adapter(broker).strip_stream(handle(), chat_frames())
    first = await anext(stream)
    assert broker.calls[0][0] == "intent.capture_batch"
    frames = [first, *[frame async for frame in stream]]
    rendered = json.dumps([f.body for f in frames])
    assert "nomos" not in rendered and "justification" not in rendered
    text = "".join(
        f.body["choices"][0]["delta"].get("tool_calls", [{}])[0].get("function", {}).get("arguments", "")
        for f in frames
    )
    assert json.loads(text) == {"value": "日本語", "number": 1.0}
    assert frames[-1].body["usage"] == {"total_tokens": 20}


async def test_stream_unknown_event_refuses_before_first_frame():
    async def frames():
        async for frame in chat_frames():
            yield frame
        yield ProviderFrame("openai_chat", "future-event", {})

    broker = Broker()
    with pytest.raises(NativeError):
        await anext(adapter(broker).strip_stream(handle(), frames()))
    assert all(method != "intent.capture_batch" for method, _ in broker.calls)
    assert broker.calls[-1][0] == "request.cancel"


async def test_cancelled_stream_closes_source_and_cancels_request():
    closed = asyncio.Event()

    async def frames():
        try:
            yield ProviderFrame("openai_chat", "chunk", {"id": "response", "choices": []})
            await asyncio.Event().wait()
        finally:
            closed.set()

    broker = Broker()
    task = asyncio.create_task(anext(adapter(broker).strip_stream(handle(), frames())))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()
    assert broker.calls[-1][0] == "request.cancel"


class Registration:
    def __init__(self):
        self.hooks = {}

    def register_llm_request_intercept(self, name, callback, **kwargs):
        self.hooks[name] = (callback, kwargs)

    register_llm_execution_intercept = register_llm_request_intercept
    register_llm_stream_execution_intercept = register_llm_request_intercept


def test_register_all_three_hooks():
    context = Registration()
    manifest = register_native_relay(context, adapter())
    assert manifest.sdk_version == "1.0.0" and manifest.capture_registered
    assert tuple(context.hooks) == ("native-intent-h1", "native-intent-h2", "native-intent-stream-h2")
    assert [v[1]["priority"] for v in context.hooks.values()] == [10, -10000, -10000]


def stream_matrix(api):
    raw = json.dumps(arguments(), ensure_ascii=False)
    if api == "openai_responses":
        item = response(api)["output"][0]
        return [
            ProviderFrame(api, "response.created", {"response": {"id": "response"}}),
            ProviderFrame(api, "response.in_progress", {"response": {"id": "response"}}),
            ProviderFrame(
                api, "response.output_item.added", {"output_index": 0, "item": {**item, "arguments": ""}}
            ),
            *[
                ProviderFrame(
                    api,
                    "response.function_call_arguments.delta",
                    {"item_id": "item", "output_index": 0, "delta": part},
                )
                for part in (raw[:30], raw[30:])
            ],
            ProviderFrame(
                api,
                "response.function_call_arguments.done",
                {"item_id": "item", "output_index": 0, "name": "toy", "arguments": raw},
            ),
            ProviderFrame(api, "response.output_item.done", {"output_index": 0, "item": item}),
            *[
                ProviderFrame(api, event, {"opaque": "signed reasoning"})
                for event in (
                    "response.output_text.delta",
                    "response.output_text.done",
                    "response.content_part.added",
                    "response.content_part.done",
                    "response.reasoning_summary_part.added",
                    "response.reasoning_summary_part.done",
                    "response.reasoning_summary_text.delta",
                    "response.reasoning_summary_text.done",
                )
            ],
            ProviderFrame(
                api,
                "response.output_item.added",
                {"item": {"type": "reasoning", "id": "reason", "encrypted_content": "signed"}},
            ),
            ProviderFrame(api, "response.completed", {"response": response(api)}),
        ]
    return [
        ProviderFrame(api, "message_start", {"message": {"id": "response", "content": []}}),
        ProviderFrame(api, "ping", {"opaque": True}),
        ProviderFrame(
            api, "content_block_start", {"index": 0, "content_block": {"type": "thinking", "thinking": ""}}
        ),
        ProviderFrame(
            api,
            "content_block_delta",
            {"index": 0, "delta": {"type": "thinking_delta", "thinking": "opaque"}},
        ),
        ProviderFrame(
            api,
            "content_block_delta",
            {"index": 0, "delta": {"type": "signature_delta", "signature": "signed"}},
        ),
        ProviderFrame(api, "content_block_stop", {"index": 0}),
        ProviderFrame(
            api, "content_block_start", {"index": 1, "content_block": {"type": "text", "text": ""}}
        ),
        ProviderFrame(
            api, "content_block_delta", {"index": 1, "delta": {"type": "text_delta", "text": "safe"}}
        ),
        ProviderFrame(api, "content_block_stop", {"index": 1}),
        ProviderFrame(
            api,
            "content_block_start",
            {"index": 2, "content_block": {"type": "redacted_thinking", "data": "signed"}},
        ),
        ProviderFrame(api, "content_block_stop", {"index": 2}),
        ProviderFrame(
            api,
            "content_block_start",
            {"index": 3, "content_block": {"type": "tool_use", "id": "call", "name": "toy", "input": {}}},
        ),
        *[
            ProviderFrame(
                api,
                "content_block_delta",
                {"index": 3, "delta": {"type": "input_json_delta", "partial_json": part}},
            )
            for part in (raw[:30], raw[30:])
        ],
        ProviderFrame(api, "content_block_stop", {"index": 3}),
        ProviderFrame(
            api, "message_delta", {"delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 20}}
        ),
        ProviderFrame(api, "message_stop", {}),
    ]


async def iterate(frames):
    for frame in frames:
        yield frame


@pytest.mark.parametrize("api", ["openai_responses", "anthropic_messages"])
async def test_provider_stream_matrix_sanitizes_every_copy_preserving_opaque_content(api):
    frames = stream_matrix(api)
    broker = Broker()
    out = [f async for f in adapter(broker).strip_stream(handle(), iterate(frames))]
    assert len(out) == len(frames)
    assert "nomos" not in json.dumps([f.body for f in out])
    assert "signed" in json.dumps([f.body for f in out])
    assert broker.calls[0][0] == "intent.capture_batch"
    assert broker.calls[0][1]["captures"][0]["business_arguments"] == {"value": "日本語", "number": 1.0}
    assert "nomos" in json.dumps([f.body for f in frames]), "caller input mutated"


@pytest.mark.parametrize("api", ["openai_chat", "openai_responses", "anthropic_messages"])
@pytest.mark.parametrize(
    "args",
    [
        {},
        {"nomos": {}},
        {"nomos": {"turn": "nt_" + "2" * 32}},
        {"nomos": {**intent(), "evidence": []}},
        {"nomos": {**intent(), "turn": "nt_" + "2" * 32}},
    ],
)
async def test_unary_rejects_missing_or_invalid_intent(api, args):
    broker = Broker()
    with pytest.raises(NativeError) as rejected:
        await adapter(broker).strip_complete(handle(), ProviderResponse(api, response(api, args)))
    expected = "invalid_native_intent"
    if "nomos" not in args:
        expected = "intent_missing"
    elif set(args["nomos"]) == set(intent()) and args["nomos"]["turn"] != handle().turn_token:
        expected = "intent_turn_mismatch"
    assert rejected.value.code == "invalid_native_intent"
    key = hashlib.sha256(
        json.dumps(dataclasses.asdict(handle().binding), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert f"invalid_native_intent, {expected}, request {key}" in str(rejected.value)
    assert broker.calls == [
        (
            "request.cancel",
            {
                "request": dataclasses.asdict(handle()),
                "reason": f"response_refused:invalid_native_intent:{expected}",
            },
        )
    ]


@pytest.mark.parametrize(
    "bad_receipt",
    [
        {"key": {}, "capture_id": "capture", "committed": True},
        {"key": dataclasses.asdict(handle().binding), "capture_id": "capture", "committed": False},
        {"key": {}, "capture_id": "", "committed": True},
    ],
)
async def test_wrong_capture_receipt_never_releases(bad_receipt):
    broker = Broker()
    broker.bad = {"receipts": [bad_receipt]}
    with pytest.raises(NativeError):
        await adapter(broker).strip_complete(
            handle(), ProviderResponse("openai_chat", response("openai_chat"))
        )
    assert broker.calls[-1][0] == "request.cancel"


@pytest.mark.parametrize("api", ["openai_responses", "anthropic_messages"])
@pytest.mark.parametrize("mutator", ["unknown", "incomplete", "conflict", "wrong_id", "wrong_api", "error"])
async def test_provider_stream_refuses_before_release_on_invalid_terminal_or_conflict(api, mutator):
    frames = stream_matrix(api)
    if mutator == "unknown":
        frames.insert(-1, ProviderFrame(api, "future", {}))
    elif mutator == "incomplete":
        frames.pop()
    elif mutator == "wrong_api":
        frames[-1] = ProviderFrame("openai_chat", frames[-1].event, frames[-1].body)
    elif mutator == "error":
        frames.insert(-1, ProviderFrame(api, "error", {"message": "failed"}))
    elif mutator == "wrong_id":
        frames.insert(
            1,
            ProviderFrame(
                api,
                "response.created" if api == "openai_responses" else "message_start",
                {"response" if api == "openai_responses" else "message": {"id": "foreign"}},
            ),
        )
    elif api == "openai_responses":
        for i, f in enumerate(frames):
            if f.event == "response.function_call_arguments.done":
                frames[i] = ProviderFrame(
                    api, f.event, {**f.body, "arguments": json.dumps({**arguments(), "value": "changed"})}
                )
    else:
        for i, f in enumerate(frames):
            if f.event == "content_block_start" and f.body["index"] == 3:
                block = f.body["content_block"]
                frames[i] = ProviderFrame(
                    api,
                    f.event,
                    {**f.body, "content_block": {**block, "input": {**arguments(), "value": "changed"}}},
                )
    broker = Broker()
    with pytest.raises(NativeError):
        await anext(adapter(broker).strip_stream(handle(), iterate(frames)))
    assert all(method != "intent.capture_batch" for method, _ in broker.calls)
    assert broker.calls[-1][0] == "request.cancel"


async def test_response_limits_and_deadline_cancel_and_close_route_on_cancel_failure():
    for limits in (NativeLimits(response_bytes=10), NativeLimits(response_seconds=0.001)):
        broker = Broker()

        async def stalled():
            yield ProviderFrame("openai_chat", "chunk", {"id": "response", "choices": []})
            await asyncio.Event().wait()

        with pytest.raises(NativeError):
            await anext(adapter(broker, limits).strip_stream(handle(), stalled()))
        assert broker.calls[-1][0] == "request.cancel"

    class FailedCancel(Broker):
        async def call(self, method, payload):
            if method == "request.cancel":
                raise OSError("unavailable")
            return await super().call(method, payload)

    relay = adapter(FailedCancel())
    with pytest.raises(NativeError):
        await relay.strip_complete(handle(), ProviderResponse("openai_chat", response("openai_chat", {})))
    with pytest.raises(NativeError, match="Native response refused"):
        await relay.augment(ModelRequest(binding(), "openai_chat", {"tools": []}))


async def test_request_schema_unknown_collision_duplicate_and_context_refuse_before_provider():
    cases = [
        {"tools": [tool(name="unknown")]},
        {"tools": [tool(), tool()]},
        {"tools": [{"type": "custom", "name": "toy"}]},
        {"tools": [tool()], "messages": [{"role": "user", "content": "x" * 262145}]},
    ]
    for schema in (
        {"type": "array"},
        {"type": "object", "properties": {"nomos": {"type": "number"}}},
        {"type": "object", "required": [1]},
        {"type": "object", "required": ["nomos"]},
    ):
        t = tool()
        t["function"]["parameters"] = schema
        cases.append({"tools": [t]})
    for body in cases:
        broker = Broker()
        with pytest.raises(NativeError):
            await adapter(broker).augment(ModelRequest(binding(), "openai_chat", body))
        assert broker.calls == []


@pytest.mark.parametrize("api", ["openai_chat", "openai_responses", "anthropic_messages"])
async def test_control_call_passes_unchanged_and_private_control_intent_refuses(api):
    body = response(api, {"value": "read only"})
    if api == "openai_chat":
        body["choices"][0]["message"]["tool_calls"][0]["function"]["name"] = "control"
    elif api == "openai_responses":
        body["output"][0]["name"] = "control"
    else:
        body["content"][1]["name"] = "control"
    broker = Broker()
    out = await adapter(broker).strip_complete(handle(), ProviderResponse(api, body))
    assert broker.calls == []
    assert "read only" in json.dumps(out.body)


class Runtime:
    def current_scope_stack_id(self):
        return "stack"

    def current_parent_scope_id(self):
        return "parent"

    async def current_scope_stack_snapshot(self):
        return {"scopes": [{"scope_id": "session", "scope_type": "session"}]}


class RealisticRegistration(Registration):
    runtime = Runtime()


class NextModel:
    def __init__(self, value=None, frames=None, error=None):
        self.value, self.frames, self.error, self.calls = value, frames, error, 0

    async def call(self, request):
        self.calls += 1
        if self.error:
            raise self.error
        return (
            self.value
            if self.frames is None
            else iterate(
                [({**f.body, "type": f.event} if f.api != "openai_chat" else f.body) for f in self.frames]
            )
        )


def execution(api="openai_chat"):
    from types import SimpleNamespace

    class Codec:
        codec = SimpleNamespace(kind="builtin", id=api)

        def resolve_codec(self):
            return self

        async def decode(self, request):
            return request["content"]

    return SimpleNamespace(request_codec=Codec(), response_codec=Codec())


@pytest.mark.parametrize("annotated", [True, False])
async def test_registered_unary_callbacks_bind_request_and_strip_real_shape(annotated):
    relay = adapter()
    context = RealisticRegistration()
    register_native_relay(context, relay)
    body = {
        "tools": [tool()],
        "messages": [{"role": "user", "content": "read"}],
        "api_specific": {"api": "openai_chat"},
    }
    request = {"content": deepcopy(body), "api_specific": {"api": "openai_chat"}}
    out = await context.hooks["native-intent-h1"][0]("model", request, body if annotated else None)
    assert out.request == request if annotated else "nomos" in json.dumps(out.request)
    if annotated:
        assert "nomos" in json.dumps(out.annotated_request)
    next_call = NextModel(response("openai_chat"))
    effective = {"content": out.annotated_request} if annotated else out.request
    result = await context.hooks["native-intent-h2"][0]("model", effective, execution(), next_call)
    assert next_call.calls == 1 and "nomos" not in json.dumps(result)
    with pytest.raises(NativeError):
        await context.hooks["native-intent-h2"][0]("model", effective, execution(), next_call)
    assert next_call.calls == 1


async def test_registered_stream_callback_calls_once_and_cleans_every_frame():
    context = RealisticRegistration()
    relay = adapter()
    register_native_relay(context, relay)
    h1out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": "openai_responses"}, "tools": [tool()], "messages": []}
    )
    next_call = NextModel(frames=stream_matrix("openai_responses"))
    result = [
        part
        async for part in context.hooks["native-intent-stream-h2"][0](
            "model", {"content": h1out.annotated_request}, execution("openai_responses"), next_call
        )
    ]
    assert next_call.calls == 1 and "nomos" not in json.dumps(result)


@pytest.mark.parametrize("stream", (False, True))
async def test_registered_refusal_identifies_the_exact_cancelled_request(stream):
    api = "anthropic_messages"
    broker = Broker()
    context = RealisticRegistration()
    register_native_relay(context, adapter(broker))
    out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": api}, "tools": [tool()], "messages": []}
    )
    key = hashlib.sha256(
        json.dumps(dataclasses.asdict(handle().binding), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    effective = {"content": out.annotated_request}
    if stream:
        frames = [
            ProviderFrame(api, "message_start", {"message": {"id": "msg", "content": []}}),
            ProviderFrame(
                api,
                "content_block_start",
                {
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": "call",
                        "name": "toy",
                        "input": {},
                    },
                },
            ),
            ProviderFrame(api, "content_block_stop", {"index": 0}),
            ProviderFrame(api, "message_stop", {}),
        ]
        result = anext(
            context.hooks["native-intent-stream-h2"][0](
                "model", effective, execution(api), NextModel(frames=frames)
            )
        )
    else:
        result = context.hooks["native-intent-h2"][0](
            "model", effective, execution(api), NextModel(response(api, {}))
        )
    with pytest.raises(NativeError) as rejected:
        await result
    assert f"invalid_native_intent, intent_missing, request {key}" in str(rejected.value)
    cancellations = [payload for method, payload in broker.calls if method == "request.cancel"]
    stage = "stream_refused" if stream else "response_refused"
    assert cancellations == [
        {"request": dataclasses.asdict(handle()), "reason": f"{stage}:invalid_native_intent:intent_missing"}
    ]


async def test_registered_execution_error_cancels_without_fallback():
    for stream in (False, True):
        context = RealisticRegistration()
        broker = Broker()
        relay = adapter(broker)
        register_native_relay(context, relay)
        h1out = await context.hooks["native-intent-h1"][0](
            "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()], "messages": []}
        )
        next_call = NextModel(error=OSError("provider unavailable"))
        with pytest.raises(NativeError) as caught:
            if stream:
                await anext(
                    context.hooks["native-intent-stream-h2"][0](
                        "model", {"content": h1out.annotated_request}, execution(), next_call
                    )
                )
            else:
                await context.hooks["native-intent-h2"][0](
                    "model", {"content": h1out.annotated_request}, execution(), next_call
                )
        assert next_call.calls == 1 and broker.calls[-1][0] == "request.cancel"
    assert caught.value.code == "native_execution_failed"


async def test_registration_requires_scope_and_refuses_duplicate_missing_and_unknown_api():
    relay = adapter()
    context = Registration()
    register_native_relay(context, relay)
    with pytest.raises(NativeError):
        await context.hooks["native-intent-h1"][0]("model", {}, None)
    with pytest.raises(NativeError):
        register_native_relay(context, relay)
    with pytest.raises(NativeError):
        register_native_relay(object(), adapter())
    context = RealisticRegistration()
    relay = adapter()
    register_native_relay(context, relay)
    with pytest.raises(NativeError):
        await context.hooks["native-intent-h1"][0]("model", {}, {"api_specific": {"api": "future"}})
    await relay.augment(ModelRequest(binding(), "openai_chat", {"tools": [tool()]}))
    with pytest.raises(NativeError):
        await context.hooks["native-intent-h2"][0]("model", {}, execution("future"), NextModel())


@pytest.mark.parametrize(
    "content,expected",
    [
        (
            [
                {"type": "text", "text": "one"},
                {"type": "image", "data": "opaque"},
                {"type": "input_text", "text": "two"},
            ],
            "one\ntwo",
        ),
        ([{"type": "image", "data": "opaque"}], "[non-text user content]"),
    ],
)
async def test_user_context_keeps_text_and_reports_nontext(content, expected):
    broker = Broker()
    await adapter(broker).augment(
        ModelRequest(
            binding(),
            "openai_chat",
            {
                "tools": [],
                "messages": [
                    {"role": "assistant", "content": "ignore"},
                    {"role": "user", "content": content},
                ],
            },
        )
    )
    assert broker.calls[0][1]["user_context"] == expected


async def test_response_input_string_system_parts_and_catalog():
    broker = Broker()
    out = await adapter(broker).augment(
        ModelRequest(binding(), "openai_responses", {"tools": [], "input": "read toy"})
    )
    assert out.body["input"][0] == {"role": "user", "content": "read toy"}
    assert broker.calls[0][1]["user_context"] == "read toy"
    for system in ("existing", [{"type": "text", "text": "existing"}]):
        out = await adapter().augment(
            ModelRequest(binding(), "anthropic_messages", {"tools": [], "system": system})
        )
        assert "existing" in json.dumps(out.body["system"])
    relay = adapter()
    relay.policy = dataclasses.replace(relay.policy, evidence_enabled=True)
    out = await relay.augment(ModelRequest(binding(), "openai_chat", {"tools": [tool()]}))
    assert [method for method, _ in relay.broker.calls] == ["request.open", "evidence.catalog"]
    assert "evidence" in json.dumps(out.body["tools"])


async def test_duplicate_h1_or_instruction_failure_cancels():
    relay = adapter()
    await relay.augment(ModelRequest(binding(), "openai_chat", {"tools": [tool()]}))
    with pytest.raises(NativeError):
        await relay.augment(ModelRequest(binding(), "openai_chat", {"tools": [tool()]}))
    with pytest.raises(NativeError):
        await adapter().augment(ModelRequest(binding(), "anthropic_messages", {"tools": [], "system": 3}))


@pytest.mark.parametrize(
    "patch",
    [
        {"guarded_tools": ("toy", "toy")},
        {"control_tools": ("toy",)},
        {"supported_tools": ("toy",)},
        {"allowed_apis": ()},
        {"allowed_apis": ("future",)},
    ],
)
def test_invalid_policy_refuses_construction(patch):
    policy = dataclasses.replace(adapter().policy, **patch)
    with pytest.raises(NativeError):
        NativeRelayAdapter(Broker(), Resolver(), NativeLimits(), policy, lambda: 0)


@pytest.mark.parametrize(
    "patch",
    [
        {"binding": {}},
        {"turn_token": "foreign"},
        {"turn_token": "nt_" + "z" * 32},
        {"schemas_sha256": "short"},
        {"policy_sha256": "z" * 64},
    ],
)
async def test_request_receipt_mismatch_refuses(patch):
    class WrongRequest(Broker):
        async def call(self, method, payload):
            if method == "request.open":
                return {"request": {**dataclasses.asdict(handle()), **patch}}
            return await super().call(method, payload)

    with pytest.raises(NativeError):
        await adapter(WrongRequest()).augment(ModelRequest(binding(), "openai_chat", {"tools": []}))


async def test_source_exception_empty_buffer_and_unary_size_cancel():
    async def broken():
        raise OSError("stream transport failed")
        yield

    for source in (broken(), iterate([])):
        broker = Broker()
        with pytest.raises(NativeError):
            await anext(adapter(broker).strip_stream(handle(), source))
        assert broker.calls[-1][0] == "request.cancel"
    with pytest.raises(NativeError):
        await adapter(limits=NativeLimits(response_bytes=10)).strip_complete(
            handle(), ProviderResponse("openai_chat", response("openai_chat"))
        )


@pytest.mark.parametrize("api", ["openai_chat", "openai_responses", "anthropic_messages"])
async def test_registered_actual_canonical_h1_h2_schema_const_and_phase_matrix(api):
    class Phases(Resolver):
        def __init__(self):
            self.scopes = []

        async def resolve(self, scope):
            self.scopes.append(deepcopy(scope))
            return binding()

    context = RealisticRegistration()
    relay = adapter()
    phases = Phases()
    relay.bindings = phases
    register_native_relay(context, relay)
    annotated = {
        "api_specific": {"api": api},
        "tools": [tool()],
        "messages": [{"role": "user", "content": "read"}],
    }
    if api == "anthropic_messages":
        annotated["instructions"] = "existing system"
    out = await context.hooks["native-intent-h1"][0]("model", {}, annotated)
    assert handle().turn_token in json.dumps(out.annotated_request["tools"])
    next_call = NextModel(response(api))
    cleaned = await context.hooks["native-intent-h2"][0](
        "model", {"content": out.annotated_request}, execution(api), next_call
    )
    assert "nomos" not in json.dumps(cleaned)
    assert [s["phase"] for s in phases.scopes] == ["request", "request_bound", "complete", "finished"]
    assert phases.scopes[1]["augmented_schemas"] == phases.scopes[2]["augmented_schemas"]
    assert all(set(s) >= {"phase", "scope_stack_id", "parent_scope_id", "scopes"} for s in phases.scopes)


async def test_binding_scope_uses_public_dataclass_enum_and_rejects_missing_snapshot():
    from enum import StrEnum
    from types import SimpleNamespace

    class Kind(StrEnum):
        SESSION = "session"

    @dataclasses.dataclass
    class Entry:
        scope_id: str = "session"
        scope_type: Kind = Kind.SESSION

    class SnapshotRuntime(Runtime):
        async def current_scope_stack_snapshot(self):
            return SimpleNamespace(scopes=[Entry()])

    for runtime in (SnapshotRuntime(), SimpleNamespace(), None):
        context = RealisticRegistration()
        context.runtime = runtime
        relay = adapter()
        register_native_relay(context, relay)
        if runtime is not None and hasattr(runtime, "current_scope_stack_snapshot"):
            out = await context.hooks["native-intent-h1"][0](
                "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
            )
            assert out.annotated_request
        else:
            with pytest.raises(NativeError):
                await context.hooks["native-intent-h1"][0](
                    "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
                )

    class EmptyRuntime(Runtime):
        async def current_scope_stack_snapshot(self):
            return None

    context = RealisticRegistration()
    context.runtime = EmptyRuntime()
    register_native_relay(context, adapter())
    with pytest.raises(NativeError):
        await context.hooks["native-intent-h1"][0](
            "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
        )


async def test_request_bound_or_retire_binding_mismatch_closes_route():
    class WrongPhase(Resolver):
        def __init__(self, phase):
            self.phase = phase

        async def resolve(self, scope):
            if scope["phase"] == self.phase:
                return dataclasses.replace(binding(), attempt_id="foreign")
            return binding()

    for phase in ("request_bound", "finished"):
        context = RealisticRegistration()
        relay = adapter()
        relay.bindings = WrongPhase(phase)
        register_native_relay(context, relay)
        try:
            out = await context.hooks["native-intent-h1"][0](
                "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
            )
            with pytest.raises(NativeError):
                await context.hooks["native-intent-h2"][0](
                    "model",
                    {"content": out.annotated_request},
                    execution(),
                    NextModel(response("openai_chat")),
                )
        except NativeError:
            assert phase == "request_bound"
        assert relay.broker.calls[-1][0] == "request.cancel"


async def test_missing_codec_unsupported_annotation_and_missing_handle_refuse_before_next():
    from types import SimpleNamespace

    context = RealisticRegistration()
    relay = adapter()
    register_native_relay(context, relay)
    with pytest.raises(NativeError):
        await context.hooks["native-intent-h1"][0](
            "model", {}, {"api_specific": {"api": "openai_responses"}, "tools": [{"type": "custom"}]}
        )
    out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
    )

    class Missing:
        codec = SimpleNamespace(kind="builtin", id="openai_chat")

        def resolve_codec(self):
            return None

    with pytest.raises(NativeError):
        await context.hooks["native-intent-h2"][0](
            "model", {}, SimpleNamespace(request_codec=Missing()), NextModel()
        )
    relay._requests.clear()
    with pytest.raises(NativeError):
        await context.hooks["native-intent-h2"][0](
            "model", {"content": out.annotated_request}, execution(), NextModel()
        )


async def test_bad_catalog_cancel_reply_and_uncommitted_receipt_close_without_release():
    class Malformed(Broker):
        async def call(self, method, payload):
            if method == "evidence.catalog":
                return {"entries": [{"evidence_id": "foreign"}]}
            if method == "request.cancel":
                return {"cancelled": False}
            return await super().call(method, payload)

    relay = adapter(Malformed())
    relay.policy = dataclasses.replace(relay.policy, evidence_enabled=True)
    with pytest.raises(NativeError):
        await relay.augment(ModelRequest(binding(), "openai_chat", {"tools": [tool()]}))
    assert relay._closed
    for method in ("strip_complete", "strip_stream"):
        with pytest.raises(NativeError):
            if method == "strip_complete":
                await relay.strip_complete(handle(), ProviderResponse("openai_chat", response("openai_chat")))
            else:
                await anext(relay.strip_stream(handle(), chat_frames()))

    class NotCommitted(Broker):
        async def call(self, method, payload):
            result = await super().call(method, payload)
            if method == "intent.capture_batch":
                result["receipts"][0]["committed"] = False
            return result

    with pytest.raises(NativeError):
        await adapter(NotCommitted()).strip_complete(
            handle(), ProviderResponse("openai_chat", response("openai_chat"))
        )


async def test_api_policy_fake_clock_and_capture_transport_failures_refuse():
    with pytest.raises(NativeError):
        await adapter().augment(ModelRequest(binding(), "future", {"tools": []}))
    relay = adapter()
    ticks = iter([0, 31])
    relay.clock = lambda: next(ticks)
    with pytest.raises(NativeError):
        await anext(relay.strip_stream(handle(), chat_frames()))

    class BrokenCapture(Broker):
        async def call(self, method, payload):
            if method == "intent.capture_batch":
                raise OSError("capture unavailable")
            return await super().call(method, payload)

    with pytest.raises(NativeError):
        await adapter(BrokenCapture()).strip_complete(
            handle(), ProviderResponse("openai_chat", response("openai_chat"))
        )


async def test_pending_handle_capacity_and_expiry_cancel_exact_requests():
    class PerRequestBroker(Broker):
        async def call(self, method, payload):
            result = await super().call(method, payload)
            if method == "request.open":
                result["request"]["binding"] = deepcopy(payload["binding"])
                result["request"]["turn_token"] = "nt_" + format(len(self.calls), "032x")
            return result

    broker = PerRequestBroker()
    relay = adapter(broker)
    now = [0.0]
    relay.clock = lambda: now[0]
    for i in range(64):
        b = dataclasses.replace(binding(), request_id=f"request-{i}", attempt_id=f"attempt-{i}")
        await relay.augment(ModelRequest(b, "openai_chat", {"tools": [tool()]}))
    with pytest.raises(NativeError):
        await relay.augment(
            ModelRequest(
                dataclasses.replace(binding(), request_id="overflow"), "openai_chat", {"tools": [tool()]}
            )
        )
    assert len([m for m, _ in broker.calls if m == "request.open"]) == 64
    now[0] = 30.0
    await relay.augment(
        ModelRequest(dataclasses.replace(binding(), request_id="fresh"), "openai_chat", {"tools": [tool()]})
    )
    cancelled = [
        payload["request"]["binding"]["request_id"]
        for method, payload in broker.calls
        if method == "request.cancel"
    ]
    assert set(cancelled) == {f"request-{i}" for i in range(64)}
    assert len(relay._requests) == 1 and len(relay._created) == 1


async def test_missing_open_receipt_closes_route_and_codec_mismatch_never_calls_provider():
    class LostOpen(Broker):
        async def call(self, method, payload):
            if method == "request.open":
                raise OSError("reply lost")
            return await super().call(method, payload)

    relay = adapter(LostOpen())
    with pytest.raises(NativeError):
        await relay.augment(ModelRequest(binding(), "openai_chat", {"tools": [tool()]}))
    assert relay._closed
    context = RealisticRegistration()
    relay = adapter()
    register_native_relay(context, relay)
    out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
    )
    execution_context = execution()
    execution_context.response_codec = execution("openai_responses").response_codec
    next_call = NextModel(response("openai_chat"))
    with pytest.raises(NativeError):
        await context.hooks["native-intent-h2"][0](
            "model", {"content": out.annotated_request}, execution_context, next_call
        )
    assert next_call.calls == 0


@pytest.mark.parametrize("api", ["openai_chat", "openai_responses", "anthropic_messages"])
async def test_sdk_stream_context_without_response_codec_captures_before_release(api):
    from nemo_relay_plugin import LlmExecutionContext

    context = RealisticRegistration()
    broker = Broker()
    relay = adapter(broker)
    register_native_relay(context, relay)
    out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": api}, "tools": [tool()], "messages": []}
    )
    sdk_context = LlmExecutionContext(request_codec=execution(api).request_codec, response_codec=None)
    next_call = NextModel(
        frames=[f async for f in chat_frames()] if api == "openai_chat" else stream_matrix(api)
    )
    released = []
    async for part in context.hooks["native-intent-stream-h2"][0](
        "model", {"content": out.annotated_request}, sdk_context, next_call
    ):
        assert any(method == "intent.capture_batch" for method, _ in broker.calls)
        released.append(part)
    assert released and next_call.calls == 1 and '"nomos"' not in json.dumps(released)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["provider", "malformed", "capture"])
async def test_callback_failure_cancels_exactly_once_with_single_use_broker(stream, failure):
    class SingleCancel(Broker):
        cancel_attempts = 0

        async def call(self, method, payload):
            if method == "request.cancel":
                self.cancel_attempts += 1
                if self.cancel_attempts > 1:
                    raise RuntimeError("request_unavailable")
            if method == "intent.capture_batch" and failure == "capture":
                raise OSError("capture unavailable")
            return await super().call(method, payload)

    context = RealisticRegistration()
    broker = SingleCancel()
    relay = adapter(broker)
    register_native_relay(context, relay)
    out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
    )
    next_call = NextModel(
        value={} if failure == "malformed" else response("openai_chat"),
        frames=[ProviderFrame("openai_chat", "chunk", {})]
        if stream and failure == "malformed"
        else [f async for f in chat_frames()]
        if stream
        else None,
        error=OSError("provider unavailable") if failure == "provider" else None,
    )
    with pytest.raises((NativeError, OSError)):
        if stream:
            async for _ in context.hooks["native-intent-stream-h2"][0](
                "model", {"content": out.annotated_request}, execution(), next_call
            ):
                pytest.fail("failed response released a frame")
        else:
            await context.hooks["native-intent-h2"][0](
                "model", {"content": out.annotated_request}, execution(), next_call
            )
    assert next_call.calls == 1
    assert broker.cancel_attempts == 1
    assert sum(method == "request.cancel" for method, _ in broker.calls) == 1
    assert not relay._closed
    assert not relay._requests
    await relay.augment(ModelRequest(binding(), "openai_chat", {"tools": [tool()]}))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("identity", ["absent", "foreign", "runtime", "missing"])
async def test_sdk_response_codec_limits_remain_strict(stream, identity):
    from types import SimpleNamespace

    context = RealisticRegistration()
    relay = adapter()
    register_native_relay(context, relay)
    out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
    )
    sdk_context = execution()
    if identity == "absent":
        sdk_context.response_codec = None
    elif identity == "foreign":
        sdk_context.response_codec = execution("anthropic_messages").response_codec
    elif identity == "runtime":
        sdk_context.response_codec.codec = SimpleNamespace(kind="runtime", id="openai_chat")
    else:
        del sdk_context.response_codec
    next_call = NextModel(
        response("openai_chat"), frames=[f async for f in chat_frames()] if stream else None
    )
    if stream and identity == "absent":
        result = [
            p
            async for p in context.hooks["native-intent-stream-h2"][0](
                "model", {"content": out.annotated_request}, sdk_context, next_call
            )
        ]
        assert result and next_call.calls == 1
    else:
        with pytest.raises(NativeError):
            if stream:
                await anext(
                    context.hooks["native-intent-stream-h2"][0](
                        "model", {"content": out.annotated_request}, sdk_context, next_call
                    )
                )
            else:
                await context.hooks["native-intent-h2"][0](
                    "model", {"content": out.annotated_request}, sdk_context, next_call
                )
        assert next_call.calls == 0


async def test_registered_stream_waits_for_finished_fence_before_first_frame():
    class ReleaseFence(Resolver):
        def __init__(self):
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def resolve(self, scope):
            if scope["phase"] == "finished":
                self.started.set()
                await self.release.wait()
            return binding()

    context = RealisticRegistration()
    relay = adapter()
    relay.bindings = fence = ReleaseFence()
    register_native_relay(context, relay)
    out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
    )
    stream = context.hooks["native-intent-stream-h2"][0](
        "model",
        {"content": out.annotated_request},
        execution(),
        NextModel(frames=[f async for f in chat_frames()]),
    )
    first = asyncio.create_task(anext(stream))
    fence_started = asyncio.create_task(fence.started.wait())
    try:
        await asyncio.wait_for(asyncio.wait({first, fence_started}, return_when=asyncio.FIRST_COMPLETED), 1)
        assert fence.started.is_set(), "first frame escaped before finished fence was entered"
        assert not first.done(), "first frame escaped before finished fence was confirmed"
        fence.release.set()
        assert await first
        assert [part async for part in stream]
    finally:
        fence.release.set()
        for task in (first, fence_started):
            if not task.done():
                task.cancel()
        await asyncio.gather(first, fence_started, return_exceptions=True)
        await stream.aclose()


@pytest.mark.parametrize("stream", [False, True])
async def test_retired_during_capture_ack_cannot_release_success(stream):
    class ExpiringFence(Resolver):
        expired = False

        async def resolve(self, scope):
            if scope["phase"] == "finished" and self.expired:
                raise NativeError("native_binding_expired", "expired", "Native transport binding refused.")
            return binding()

    fence = ExpiringFence()

    class CaptureBarrier(Broker):
        async def call(self, method, payload):
            result = await super().call(method, payload)
            if method == "intent.capture_batch":
                fence.expired = True
            return result

    context = RealisticRegistration()
    broker = CaptureBarrier()
    relay = adapter(broker)
    relay.bindings = fence
    register_native_relay(context, relay)
    out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
    )
    next_call = NextModel(
        response("openai_chat"), frames=[f async for f in chat_frames()] if stream else None
    )
    with pytest.raises(NativeError):
        if stream:
            await anext(
                context.hooks["native-intent-stream-h2"][0](
                    "model", {"content": out.annotated_request}, execution(), next_call
                )
            )
        else:
            await context.hooks["native-intent-h2"][0](
                "model", {"content": out.annotated_request}, execution(), next_call
            )
    assert fence.expired and relay._closed and next_call.calls == 1
    assert sum(method == "request.cancel" for method, _ in broker.calls) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_upstream_exception_details_are_private_and_bounded(stream):
    sentinel = "PRIVATE_PROVIDER_INTENT_SENTINEL"
    context = RealisticRegistration()
    broker = Broker()
    relay = adapter(broker)
    register_native_relay(context, relay)
    out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
    )
    next_call = NextModel(error=OSError(sentinel * 1000))
    with pytest.raises(Exception) as caught:
        if stream:
            await anext(
                context.hooks["native-intent-stream-h2"][0](
                    "model", {"content": out.annotated_request}, execution(), next_call
                )
            )
        else:
            await context.hooks["native-intent-h2"][0](
                "model", {"content": out.annotated_request}, execution(), next_call
            )
    assert next_call.calls == 1, "provider path must actually be reached"
    assert sum(method == "request.cancel" for method, _ in broker.calls) == 1
    assert sentinel not in str(caught.value), "upstream error disclosed private provider details"
    assert len(str(caught.value).encode()) < 256
    assert isinstance(caught.value, NativeError)
    assert not relay._closed


@pytest.mark.parametrize("api", ["openai_chat", "openai_responses", "anthropic_messages"])
@pytest.mark.parametrize("close_mode", ["normal", "error", "delay"])
async def test_registered_final_close_is_bounded_private_and_precedes_retirement(api, close_mode):
    sentinel = "TOY_PRIVATE_FINAL_CLOSE" * 1000
    phases = []

    class Fence(Resolver):
        async def resolve(self, scope):
            phases.append(scope["phase"])
            if scope["phase"] == "finished":
                assert source.closed, "finished retirement preceded upstream close"
            return binding()

    class Source:
        closes = 0
        closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self.parts)
            except StopIteration:
                raise StopAsyncIteration from None

        async def aclose(self):
            self.closes += 1
            if close_mode == "error":
                raise OSError(sentinel)
            if close_mode == "delay":
                await asyncio.sleep(0.3)
            self.closed = True

    class Next:
        calls = 0

        def call(self, request):
            self.calls += 1
            return source

    context = RealisticRegistration()
    broker = Broker()
    relay = adapter(broker, NativeLimits(response_seconds=0.05))
    relay.bindings = Fence()
    register_native_relay(context, relay)
    out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": api}, "tools": [tool()], "messages": []}
    )
    source = Source()
    frames = [f async for f in chat_frames()] if api == "openai_chat" else stream_matrix(api)
    source.parts = iter([f.body if api == "openai_chat" else {**f.body, "type": f.event} for f in frames])
    next_call = Next()
    released = []
    started = asyncio.get_running_loop().time()
    caught = None
    try:
        async for part in context.hooks["native-intent-stream-h2"][0](
            "model", {"content": out.annotated_request}, execution(api), next_call
        ):
            assert source.closed
            released.append(part)
    except Exception as exc:
        caught = exc
    elapsed = asyncio.get_running_loop().time() - started
    assert next_call.calls == 1 and source.closes == 1
    assert sum(m == "intent.capture_batch" for m, _ in broker.calls) == 1
    assert sum(m == "request.cancel" for m, _ in broker.calls) == (close_mode != "normal"), (
        "pre-release close failure must cancel committed capture exactly once"
    )
    if close_mode == "normal":
        assert caught is None and released
        assert phases[-1] == "finished" and not relay._closed
    else:
        assert isinstance(caught, NativeError), "upstream close escaped the native error boundary"
        assert sentinel not in str(caught) and len(str(caught).encode()) < 256
        assert not released and phases.count("cancelled") == 1 and "finished" not in phases
        assert relay._closed, "unconfirmed upstream close must quarantine the route"
        assert elapsed < 0.2, "upstream close exceeded the response deadline"


@pytest.mark.parametrize("interruption", ["cancel", "generator_exit"])
@pytest.mark.parametrize("close_mode", ["normal", "error", "delay"])
async def test_registered_close_preserves_control_exit_and_single_cancellation(interruption, close_mode):
    started = asyncio.Event()
    phases = []

    class Fence(Resolver):
        async def resolve(self, scope):
            phases.append(scope["phase"])
            return binding()

    class Source:
        closes = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            started.set()
            if interruption == "generator_exit":
                raise GeneratorExit
            await asyncio.Event().wait()

        async def aclose(self):
            self.closes += 1
            if close_mode == "error":
                raise OSError("TOY_PRIVATE_CONTROL_CLOSE")
            if close_mode == "delay":
                await asyncio.sleep(0.3)

    class Next:
        def call(self, request):
            return source

    context = RealisticRegistration()
    broker = Broker()
    relay = adapter(broker, NativeLimits(response_seconds=0.05))
    relay.bindings = Fence()
    register_native_relay(context, relay)
    out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
    )
    source = Source()
    stream = context.hooks["native-intent-stream-h2"][0](
        "model", {"content": out.annotated_request}, execution(), Next()
    )
    task = asyncio.create_task(anext(stream))
    await started.wait()
    if interruption == "cancel":
        task.cancel()
    expected = asyncio.CancelledError if interruption == "cancel" else GeneratorExit
    try:
        with pytest.raises(expected):
            await asyncio.wait_for(task, 0.2)
    finally:
        await stream.aclose()
    assert source.closes == 1
    assert phases.count("cancelled") == 1 and "finished" not in phases
    assert sum(method == "request.cancel" for method, _ in broker.calls) == 1
    assert relay._closed == (close_mode != "normal")


@pytest.mark.parametrize("interruption", ["cancel", "generator_exit"])
@pytest.mark.parametrize("cancel_ack", ["confirmed", "lost", "false"])
@pytest.mark.parametrize("retirement_fails", [False, True])
async def test_postcapture_control_exit_cancels_exactly_and_preserves_exit(
    interruption, cancel_ack, retirement_fails
):
    closing = asyncio.Event()
    phases = []

    class CleanupBroker(Broker):
        async def call(self, method, payload):
            result = await super().call(method, payload)
            if method == "request.cancel":
                if cancel_ack == "lost":
                    raise OSError("TOY_PRIVATE_CANCEL_TRANSPORT")
                if cancel_ack == "false":
                    return {"cancelled": False}
            return result

    class Fence(Resolver):
        async def resolve(self, scope):
            phases.append(scope["phase"])
            if scope["phase"] == "cancelled" and retirement_fails:
                raise NativeError("native_binding_expired", "expired", "Native transport binding refused.")
            return binding()

    class Source:
        closes = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self.parts)
            except StopIteration:
                raise StopAsyncIteration from None

        async def aclose(self):
            self.closes += 1
            closing.set()
            if interruption == "generator_exit":
                raise GeneratorExit
            await asyncio.Event().wait()

    class Next:
        def call(self, request):
            return source

    context = RealisticRegistration()
    broker = CleanupBroker()
    relay = adapter(broker)
    relay.bindings = Fence()
    register_native_relay(context, relay)
    out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
    )
    source = Source()
    source.parts = iter([f.body async for f in chat_frames()])
    stream = context.hooks["native-intent-stream-h2"][0](
        "model", {"content": out.annotated_request}, execution(), Next()
    )
    task = asyncio.create_task(anext(stream))
    await closing.wait()
    assert sum(method == "intent.capture_batch" for method, _ in broker.calls) == 1
    if interruption == "cancel":
        task.cancel()
    expected = asyncio.CancelledError if interruption == "cancel" else GeneratorExit
    try:
        with pytest.raises(expected):
            await asyncio.wait_for(task, 0.2)
    finally:
        await stream.aclose()
    cancellations = [payload for method, payload in broker.calls if method == "request.cancel"]
    assert len(cancellations) == 1
    assert cancellations[0]["request"] == dataclasses.asdict(handle())
    assert source.closes == 1 and phases.count("cancelled") == 1 and "finished" not in phases
    assert relay._closed


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("interruption", ["cancel", "generator_exit"])
async def test_retirement_failure_cannot_mask_provider_control_exit(stream, interruption):
    entered = asyncio.Event()

    class Fence(Resolver):
        async def resolve(self, scope):
            if scope["phase"] == "cancelled":
                raise NativeError("native_binding_expired", "expired", "Native transport binding refused.")
            return binding()

    class Next:
        async def call(self, request):
            entered.set()
            if interruption == "generator_exit":
                raise GeneratorExit
            await asyncio.Event().wait()

    context = RealisticRegistration()
    broker = Broker()
    relay = adapter(broker)
    relay.bindings = Fence()
    register_native_relay(context, relay)
    out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
    )
    args = ("model", {"content": out.annotated_request}, execution(), Next())
    pending = context.hooks["native-intent-stream-h2"][0](*args) if stream else None
    task = asyncio.create_task(anext(pending) if stream else context.hooks["native-intent-h2"][0](*args))
    await entered.wait()
    if interruption == "cancel":
        task.cancel()
    expected = asyncio.CancelledError if interruption == "cancel" else GeneratorExit
    try:
        with pytest.raises(expected):
            await asyncio.wait_for(task, 0.2)
    finally:
        if pending is not None:
            await pending.aclose()
    assert sum(method == "request.cancel" for method, _ in broker.calls) == 1
    assert relay._closed


def excluded_offer(kind="custom", name="synthetic_edit"):
    if kind == "custom":
        return {
            "type": "custom",
            "name": name,
            "description": "Synthetic excluded grammar",
            "format": {"type": "grammar", "syntax": "lark", "definition": "start: /toy/"},
        }
    return {
        "type": "function",
        "name": name,
        "description": "Synthetic excluded JSON",
        "parameters": {"type": "object", "properties": {}},
        "strict": False,
    }


def exclusion_policy(*offers):
    from nemo_relay_nomos.native_contracts import ExcludedToolOffer
    from nemo_relay_nomos.wire import canonical, sha256_hex

    return dataclasses.replace(
        adapter().policy,
        excluded_offers=tuple(
            ExcludedToolOffer("openai_responses", x["name"], sha256_hex(canonical(x))) for x in offers
        ),
    )


def exclusion_adapter(broker, policy):
    return NativeRelayAdapter(broker, Resolver(), NativeLimits(), policy, lambda: 0.0)


@pytest.mark.parametrize("present", [False, True])
async def test_raw_exact_offer_exclusion_keeps_guarded_tool_and_original(present):
    blocked = [excluded_offer(), excluded_offer("function", "synthetic_control")]
    body = {
        "tools": [*deepcopy(blocked), tool("openai_responses")],
        "input": "read toy",
        "tool_choice": "auto",
    }
    if not present:
        body["tools"] = [tool("openai_responses")]
    original = deepcopy(body)
    broker = Broker()
    relay = exclusion_adapter(broker, exclusion_policy(*blocked))
    result = await relay.augment(ModelRequest(binding(), "openai_responses", body))
    assert body == original
    assert [t["name"] for t in result.body["tools"]] == ["toy"]
    assert "nomos" in result.body["tools"][0]["parameters"]["properties"]
    opened = [p for m, p in broker.calls if m == "request.open"]
    assert len(opened) == 1 and [x["tool_name"] for x in opened[0]["schemas"]] == ["toy"]


@pytest.mark.parametrize(
    "mutation",
    [
        "description",
        "grammar",
        "extra",
        "type",
        "name",
        "duplicate_excluded",
        "duplicate_supported",
        "unknown",
        "forced",
        "ambiguous_choice",
        "no_guarded",
        "wrong_api",
    ],
)
async def test_raw_offer_exclusion_drift_refuses_before_open(mutation):
    blocked = excluded_offer()
    policy = exclusion_policy(blocked)
    changed = deepcopy(blocked)
    body = {"tools": [changed, tool("openai_responses")]}
    api = "openai_responses"
    if mutation == "description":
        changed["description"] += " drift"
    elif mutation == "grammar":
        changed["format"]["definition"] += " drift"
    elif mutation == "extra":
        changed["extra"] = True
    elif mutation == "type":
        changed["type"] = "function"
    elif mutation == "name":
        changed["name"] += "_drift"
    elif mutation == "duplicate_excluded":
        body["tools"].append(deepcopy(changed))
    elif mutation == "duplicate_supported":
        body["tools"].append(tool("openai_responses"))
    elif mutation == "unknown":
        body["tools"].append(excluded_offer(name="unknown_edit"))
    elif mutation == "forced":
        body["tool_choice"] = {"type": "custom", "name": blocked["name"]}
    elif mutation == "ambiguous_choice":
        body["tool_choice"] = {"type": "function", "name": "toy", "extra": True}
    elif mutation == "no_guarded":
        body["tools"] = [changed]
    else:
        api = "openai_chat"
    broker = Broker()
    with pytest.raises(NativeError):
        await exclusion_adapter(broker, policy).augment(ModelRequest(binding(), api, body))
    assert broker.calls == []


@pytest.mark.parametrize(
    "mutation", ["digest", "api", "duplicate", "overlap", "blank", "long", "many", "record_shape"]
)
def test_relay_policy_exclusion_records_are_strict(mutation):
    policy = exclusion_policy(excluded_offer())
    record = policy.excluded_offers[0]
    entries = [record]
    if mutation == "digest":
        entries = [dataclasses.replace(record, definition_sha256="A" * 64)]
    elif mutation == "api":
        entries = [dataclasses.replace(record, api="openai_chat")]
    elif mutation == "duplicate":
        entries.append(record)
    elif mutation == "overlap":
        entries = [dataclasses.replace(record, name="toy")]
    elif mutation == "blank":
        entries = [dataclasses.replace(record, name=" ")]
    elif mutation == "long":
        entries = [dataclasses.replace(record, name="x" * 257)]
    elif mutation == "many":
        entries = [dataclasses.replace(record, name="item" + str(i)) for i in range(17)]
    else:
        entries = [{"api": "openai_responses", "name": "bad", "definition_sha256": "a" * 64}]
    with pytest.raises(NativeError):
        exclusion_adapter(Broker(), dataclasses.replace(policy, excluded_offers=entries))


@pytest.mark.parametrize("mutation", ["provider", "kind", "value", "extra"])
async def test_registered_unknown_native_wrapper_refuses_before_open(mutation):
    blocked = excluded_offer()
    wrapper = {
        "type": "provider_native",
        "provider": "openai_responses",
        "kind": "custom",
        "value": deepcopy(blocked),
    }
    if mutation in ("provider", "kind", "value"):
        wrapper.pop(mutation)
    else:
        wrapper["extra"] = True
    annotated = {"api_specific": {"api": "openai_responses"}, "tools": [wrapper, tool()]}
    broker = Broker()
    context = RealisticRegistration()
    register_native_relay(context, exclusion_adapter(broker, exclusion_policy(blocked)))
    with pytest.raises(NativeError):
        await context.hooks["native-intent-h1"][0]("model", {}, annotated)
    assert broker.calls == []


@pytest.mark.parametrize(
    ("choice", "namespaced"), [("auto", False), ({"type": "function", "name": "toy"}, False), ("auto", True)]
)
async def test_registered_sdk_exact_exclusion_round_trip_and_h2_reintroduction_refusal(choice, namespaced):
    from types import SimpleNamespace

    from nemo_relay import AnnotatedLLMRequest, LLMRequest
    from nemo_relay.codecs import OpenAIResponsesCodec

    def normalized(a):
        return {
            k: getattr(a, k)
            for k in (
                "messages",
                "instructions",
                "model",
                "params",
                "tools",
                "tool_choice",
                "api_specific",
                "extra",
            )
            if getattr(a, k) is not None
        }

    blocked = [excluded_offer(), excluded_offer("function", "synthetic_control")]
    member = tool("openai_responses")
    offer = (
        {"type": "namespace", "name": "mcp__lab", "description": "Tools in this namespace", "tools": [member]}
        if namespaced
        else member
    )
    original_body = {
        "model": "toy-model",
        "input": "read toy",
        "tools": [*deepcopy(blocked), offer],
        "tool_choice": choice,
    }
    original = deepcopy(original_body)
    raw = LLMRequest({}, original_body)
    sdk_codec = OpenAIResponsesCodec()
    annotated = normalized(sdk_codec.decode(raw))
    context = RealisticRegistration()
    broker = Broker()
    policy = exclusion_policy(*blocked)
    if namespaced:
        policy = dataclasses.replace(
            policy, guarded_tools=("mcp__lab__toy",), supported_tools=("mcp__lab__toy", "control")
        )
    relay = exclusion_adapter(broker, policy)
    register_native_relay(context, relay)
    outcome = await context.hooks["native-intent-h1"][0]("model", {"content": original_body}, annotated)
    encoded = sdk_codec.encode(AnnotatedLLMRequest(**outcome.annotated_request), raw)
    assert original_body == original
    assert [x["name"] for x in encoded.content["tools"]] == [offer["name"]]
    wire_tool = encoded.content["tools"][0]
    if namespaced:
        assert wire_tool["description"] == offer["description"]
        wire_tool = wire_tool["tools"][0]
        assert wire_tool["name"] == member["name"]
    assert "nomos" in wire_tool["parameters"]["properties"]

    class Codec:
        codec = SimpleNamespace(kind="builtin", id="openai_responses")

        def resolve_codec(self):
            return self

        async def decode(self, request):
            return normalized(sdk_codec.decode(LLMRequest({}, request["content"])))

    execution_context = SimpleNamespace(request_codec=Codec(), response_codec=Codec())
    reply = response("openai_responses")
    if namespaced:
        reply["output"][0]["namespace"] = "mcp__lab"
    next_call = NextModel(reply)
    tampered = deepcopy(encoded.content)
    tampered["tools"].append(deepcopy(blocked[1]))
    with pytest.raises(NativeError):
        await context.hooks["native-intent-h2"][0](
            "model", {"content": tampered}, execution_context, next_call
        )
    assert next_call.calls == 0
    assert not any(method == "intent.capture_batch" for method, _ in broker.calls)
    if namespaced:
        flat = {**wire_tool, "name": "mcp__lab__toy"}
        changed = {**encoded.content, "tools": [flat]}
        with pytest.raises(NativeError):
            await context.hooks["native-intent-h2"][0](
                "model", {"content": changed}, execution_context, next_call
            )
        assert next_call.calls == 0
    clean = await context.hooks["native-intent-h2"][0](
        "model", {"content": encoded.content}, execution_context, next_call
    )
    assert next_call.calls == 1 and "nomos" not in json.dumps(clean)


@pytest.mark.parametrize("kind", ["function", "custom"])
@pytest.mark.parametrize("mode", ["complete", "mixed", "split", "terminal_snapshot"])
async def test_excluded_response_invocations_never_capture_or_release(kind, mode):
    excluded = excluded_offer(kind)
    broker = Broker()
    relay = exclusion_adapter(broker, exclusion_policy(excluded))
    held = await relay.augment(
        ModelRequest(binding(), "openai_responses", {"tools": [tool("openai_responses"), excluded]})
    )
    forbidden = {**response("openai_responses")["output"][0], "name": excluded["name"]}
    if kind == "custom":
        forbidden = {
            "id": "blocked",
            "call_id": "blocked",
            "name": excluded["name"],
            "type": "custom_tool_call",
            "input": "toy",
        }
    body = response("openai_responses")
    body["output"] = [*body["output"], forbidden] if mode in ("mixed", "terminal_snapshot") else [forbidden]
    with pytest.raises(NativeError):
        if mode in ("complete", "mixed"):
            await relay.strip_complete(held.request, ProviderResponse("openai_responses", body))
        else:
            frames = stream_matrix("openai_responses")
            frames[-1] = ProviderFrame("openai_responses", "response.completed", {"response": body})
            if mode == "split":
                frames[2] = ProviderFrame(
                    "openai_responses",
                    "response.output_item.added",
                    {"output_index": 0, "item": {**forbidden, "arguments": ""}},
                )
            await anext(relay.strip_stream(held.request, iterate(frames)))
    assert not any(method == "intent.capture_batch" for method, _ in broker.calls)
    assert sum(method == "request.cancel" for method, _ in broker.calls) == 1


class PausingBroker(Broker):
    def __init__(self, pause_method):
        super().__init__()
        self.pause_method = pause_method
        self.started = asyncio.Event()
        self.resume = asyncio.Event()

    async def call(self, method, payload):
        result = await super().call(method, payload)
        if method == "request.open":
            result["request"]["binding"] = deepcopy(payload["binding"])
        if method == self.pause_method:
            self.started.set()
            await self.resume.wait()
        return result


def admission(name):
    return ModelRequest(dataclasses.replace(binding(), request_id=name), "openai_chat", {"tools": [tool()]})


async def test_expiry_skips_replaced_and_removed_handles_during_cancel():
    broker = PausingBroker("request.cancel")
    relay = adapter(broker)
    handles = [(await relay.augment(admission(name))).request for name in ("first", "removed", "reopened")]
    relay.clock = lambda: 100
    expiry = asyncio.create_task(relay._expire())
    await asyncio.wait_for(broker.started.wait(), 1)
    relay._drop(handles[1])
    replacement = dataclasses.replace(handles[2], turn_token="nt_" + "2" * 32)
    relay._requests[replacement.binding] = replacement
    relay._created[replacement.binding] = relay.clock()
    broker.resume.set()
    await expiry
    assert relay._requests == {replacement.binding: replacement}
    assert [p["request"] for method, p in broker.calls if method == "request.cancel"] == [
        dataclasses.asdict(handles[0])
    ]


async def test_inflight_admissions_reserve_capacity_and_the_exact_binding():
    broker = PausingBroker("request.open")
    relay = adapter(broker)
    openings = [asyncio.create_task(relay.augment(admission(str(i)))) for i in range(64)]
    try:
        await asyncio.wait_for(broker.started.wait(), 1)
        for name, expected in [("0", "request_conflict"), ("overflow", "native_request_capacity")]:
            with pytest.raises(NativeError) as error:
                await relay.augment(admission(name))
            assert error.value.code == expected
        assert len(broker.calls) == 64
    finally:
        broker.resume.set()
        await asyncio.gather(*openings)
    assert len(relay._requests) == 64


@pytest.mark.parametrize("stream", [False, True])
async def test_expiry_while_provider_is_running_cancels_once(stream):
    relay = adapter()
    context = RealisticRegistration()
    register_native_relay(context, relay)
    out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
    )

    class ExpiringProvider(NextModel):
        async def call(self, request):
            relay.clock = lambda: 100
            await relay._expire()
            return await super().call(request)

    provider = ExpiringProvider({}, frames=[] if stream else None)
    hook = "native-intent-stream-h2" if stream else "native-intent-h2"
    result = context.hooks[hook][0]("model", {"content": out.annotated_request}, execution(), provider)
    with pytest.raises(NativeError) as error:
        await (anext(result) if stream else result)
    assert error.value.code == "request_expired"
    assert [m for m, _ in relay.broker.calls] == ["request.open", "request.cancel"]
    assert not relay._closed


@pytest.mark.parametrize("stream", [False, True])
async def test_failed_cancellation_blocks_provider_dispatch_for_other_admission(stream):
    class Unconfirmed(Broker):
        async def call(self, method, payload):
            if method == "request.cancel":
                return {"cancelled": False}
            return await super().call(method, payload)

    relay = adapter(Unconfirmed())
    context = RealisticRegistration()
    register_native_relay(context, relay)
    out = await context.hooks["native-intent-h1"][0](
        "model", {}, {"api_specific": {"api": "openai_chat"}, "tools": [tool()]}
    )
    other = dataclasses.replace(handle(), binding=dataclasses.replace(binding(), request_id="other"))
    await relay._cancel(other, "request_expired")
    provider = NextModel()
    hook = "native-intent-stream-h2" if stream else "native-intent-h2"
    result = context.hooks[hook][0]("model", {"content": out.annotated_request}, execution(), provider)
    with pytest.raises(NativeError) as error:
        await (anext(result) if stream else result)
    assert error.value.code == "native_route_closed" and provider.calls == 0


@pytest.mark.parametrize("invalid", ["", "foreign", "duplicate", "outcome"])
async def test_catalog_pre_rpc_budget_and_certified_provider_instructions(invalid):
    ids = [f"ev_{i:032x}" for i in range(30)]

    class Catalog(Broker):
        def remaining_request_bytes(self, method, payload):
            assert method == "evidence.catalog"
            return 2 - len(payload["visible_ids"])

        async def call(self, method, payload):
            if method != "evidence.catalog":
                return await super().call(method, payload)
            self.calls.append((method, deepcopy(payload)))
            assert payload["visible_ids"] == [ids[0], ids[-1]]
            entry = {
                "evidence_id": ids[0],
                "tool_name": "toy",
                "arguments": {"value": "marker"},
                "outcome": "success",
                "created_at": 1.0,
            }
            if invalid == "foreign":
                entry["evidence_id"] = ids[1]
            if invalid == "outcome":
                entry["outcome"] = "unknown"
            return {"entries": [entry, entry] if invalid == "duplicate" else [entry]}

    broker = Catalog()
    relay = adapter(broker)
    relay.policy = dataclasses.replace(relay.policy, evidence_enabled=True)
    request = ModelRequest(
        binding(),
        "openai_chat",
        {"messages": [{"role": "user", "content": " ".join([*ids, ids[0]])}], "tools": [tool()]},
    )
    if invalid:
        with pytest.raises(NativeError) as refused:
            await relay.augment(request)
        assert refused.value.code == "broker_protocol_error"
        assert broker.calls[-1][0] == "request.cancel"
    else:
        result = await relay.augment(request)
        assert f"{ids[0]} | toy | success | certified |" in result.body["messages"][-1]["content"]
        assert "plugin-signed" not in result.body["messages"][-1]["content"]


@pytest.mark.parametrize("selection", [None, ("Workflow",), ("Bash",)])
async def test_child_session_guidance_tracks_guarded_offers(selection):
    from nemo_relay_nomos.native_contracts import CLAUDE_PROFILE

    api = "anthropic_messages"
    names = ("Bash", "Workflow")
    policy = RelayPolicy(
        selection or names,
        tuple(name for name in names if selection and name not in selection),
        names,
        False,
        (api,),
        observed_tool_inventory=True,
        guarded_tool_names=selection,
    )
    adapter = NativeRelayAdapter(
        Broker(), Resolver(), NativeLimits(), policy, lambda: 0.0, profile=CLAUDE_PROFILE
    )
    body = {"tools": [tool(api, name) for name in names], "messages": [{"role": "user", "content": "test"}]}
    result = await adapter.augment(ModelRequest(binding(), api, body))
    assert ("Do not launch Workflow." in json.dumps(result.body)) == (selection != ("Bash",))


async def test_newly_promoted_claude_tools_are_guarded_and_the_exact_response_is_captured():
    from nemo_relay_nomos.native_codec import bind_schema_token, schema_inventory
    from nemo_relay_nomos.native_contracts import CLAUDE_PROFILE

    api = "anthropic_messages"
    baseline = ("ToolSearch",)
    policy = RelayPolicy(baseline, (), baseline, False, (api,), observed_tool_inventory=True)
    broker = Broker()
    adapter = NativeRelayAdapter(
        broker, Resolver(), NativeLimits(), policy, lambda: 0.0, profile=CLAUDE_PROFILE
    )
    discovered = "mcp__example__new_tool"
    definition = {**tool(api, discovered), "defer_loading": True}
    body = {"tools": [tool(api, baseline[0]), definition], "messages": [{"role": "user", "content": "test"}]}
    out = await adapter.augment(ModelRequest(binding(), api, body))
    bind_schema_token(api, out.body, policy, handle().turn_token)
    bound = schema_inventory(api, out.body, policy, augmented=True)
    assert [row.tool_name for row in bound] == [baseline[0], discovered]
    assert all(row.guarded for row in bound)
    assert all(
        row.definition["input_schema"]["properties"]["nomos"]["properties"]["turn"]["const"]
        == handle().turn_token
        for row in bound
    )
    assert out.body["tools"][1]["defer_loading"] is True
    reply = response(api)
    reply["content"][-1]["name"] = discovered
    released = await adapter.strip_complete(handle(), ProviderResponse(api, reply))
    assert "nomos" not in released.body["content"][-1]["input"]
    captures = [data["captures"] for method, data in broker.calls if method == "intent.capture_batch"]
    assert captures[0][0]["tool_name"] == discovered


@pytest.mark.parametrize(
    "change, expected",
    [
        (None, True),
        ("trailing_system", True),
        ("fresh_user", True),
        ("free_text", False),
        ("wrong_id", False),
        ("success", False),
        ("duplicate_proposal", False),
        ("duplicate_result", False),
        ("not_adjacent", False),
        ("reversed", False),
        ("oversize", False),
    ],
)
def test_claude_continuation_accepts_only_adjacent_unique_structured_error_pair(change, expected):
    from nemo_relay_nomos.native_relay import _previous_claude_errors
    from nemo_relay_nomos.tool_call import canonical_tool_arguments
    from nemo_relay_nomos.wire import sha256_hex

    args = {"command": "pwd", "description": "Show the 日本語 directory"}
    call = {"type": "tool_use", "caller": {"type": "direct"}, "id": "toolu_1", "name": "Bash", "input": args}
    error = {
        "type": "tool_result",
        "tool_use_id": "toolu_1",
        "is_error": True,
        "content": "arbitrary wording",
    }
    assistant = {"role": "assistant", "content": [{"type": "thinking"}, call]}
    user = {"role": "user", "content": [error, {"type": "text", "text": "ordinary next request"}]}
    messages = [assistant, user]
    if change == "free_text":
        user["content"] = [{"type": "text", "text": json.dumps(error)}]
    if change == "wrong_id":
        error["tool_use_id"] = "other"
    if change == "success":
        error["is_error"] = False
    if change == "duplicate_proposal":
        assistant["content"].append(call)
    if change == "duplicate_result":
        user["content"].append(error)
    if change == "not_adjacent":
        messages.insert(1, {"role": "assistant", "content": "other"})
    if change == "trailing_system":
        messages.append({"role": "system", "content": [{"type": "text", "text": "cached session metadata"}]})
    if change == "fresh_user":
        messages.append({"role": "user", "content": "an ordinary follow-up"})
    if change == "reversed":
        messages.reverse()
    out = _previous_claude_errors({"messages": messages}, 0 if change == "oversize" else 64)
    assert out == (
        [
            {
                "tool_use_id": "toolu_1",
                "tool_name": "Bash",
                "arguments_sha256": sha256_hex(canonical_tool_arguments(args)),
            }
        ]
        if expected
        else []
    )


@pytest.mark.parametrize("raw_available", [True, False])
async def test_registered_claude_h1_joins_an_actual_error_to_the_original_native_proposal(raw_available):
    from nemo_relay_nomos.native_contracts import CLAUDE_PROFILE
    from nemo_relay_nomos.tool_call import canonical_tool_arguments
    from nemo_relay_nomos.wire import sha256_hex

    context = RealisticRegistration()
    broker = Broker()
    api = "anthropic_messages"
    policy = RelayPolicy(("toy",), (), ("toy",), False, (api,), observed_tool_inventory=True)
    relay = NativeRelayAdapter(
        broker, Resolver(), NativeLimits(), policy, lambda: 0.0, profile=CLAUDE_PROFILE
    )
    register_native_relay(context, relay)
    messages = [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "call-1", "name": "Read", "input": {"name": "42"}}],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "call-1", "is_error": True, "content": "x"},
                {"type": "text", "text": "new question"},
            ],
        },
    ]
    annotated = {"api_specific": {"api": api}, "tools": [tool()], "messages": deepcopy(messages)}
    if raw_available:
        # A lossy canonical annotation must not erase the actual provider error.
        annotated["messages"][-1]["content"][0].pop("is_error")
    raw = {"content": {"messages": messages}} if raw_available else {}
    await context.hooks["native-intent-h1"][0]("model", raw, annotated)
    assert broker.calls[0][1]["previous_tool_errors"] == [
        {
            "tool_use_id": "call-1",
            "tool_name": "Read",
            "arguments_sha256": sha256_hex(canonical_tool_arguments({"name": "42"})),
        }
    ]


# Exercise the registered Claude callbacks with the installed Messages request codec.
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


async def registered(
    profile,
    *,
    followup=False,
    observed=False,
    strict_recovery=False,
    tool_free=False,
    limits=None,
    policy=None,
    offers=None,
    choice=None,
):
    context = RealisticRegistration()
    broker = CatalogBroker()
    relay = NativeRelayAdapter(
        broker,
        Resolver(),
        limits or NativeLimits(),
        policy or RelayPolicy(("Bash",), (), ("Bash",), True, (API,), observed_tool_inventory=observed),
        lambda: 0.0,
        profile=profile,
        claude_strict_recovery_model="test" if strict_recovery else None,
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
    if choice is not None:
        request["content"]["tool_choice"] = deepcopy(choice)
    if offers is not None:
        request["content"]["tools"] = deepcopy(offers)
    if tool_free:
        del request["content"]["tools"]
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
                "name": value[0] if isinstance(value, tuple) else "Bash",
                "input": value[1] if isinstance(value, tuple) else value,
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


def without_schema_token(original):
    request = deepcopy(original)
    turn = request["content"]["tools"][0]["input_schema"]["properties"]["nomos"]["properties"]["turn"]
    assert turn.pop("const") == handle().turn_token
    return request


async def invoke(context, execution, request, model):
    if model.stream:
        return [
            part
            async for part in context.hooks["native-intent-stream-h2"][0]("test", request, execution, model)
        ]
    return await context.hooks["native-intent-h2"][0]("test", request, execution, model)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("tool_free", [False, True])
@pytest.mark.parametrize("change", ["missing", "altered"])
async def test_claude_tail_must_match_the_admitted_catalog(stream, tool_free, change):
    context, _, execution, request = await registered(CLAUDE_PROFILE, observed=True, tool_free=tool_free)
    blocks = request["content"]["messages"][-1]["content"]
    if change == "missing":
        blocks.pop()
    else:
        blocks[-1]["text"] = blocks[-1]["text"].replace(IDS[0], IDS[1])
    model = Proposals(stream, [])
    with pytest.raises(NativeError, match="native_binding_unavailable"):
        await invoke(context, execution, request, model)
    assert not model.requests


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("system_suffix", [False, True])
async def test_claude_cached_prefix_survives_turn_and_catalog_changes(stream, system_suffix):
    class ChangingCatalog(CatalogBroker):
        async def call(self, method, payload):
            reply = await super().call(method, payload)
            if method == "request.open":
                reply["request"]["turn_token"] = token
            if method == "evidence.catalog":
                reply["entries"] = reply["entries"][:count]
                reply["entries"][0]["arguments"] = {"cwd": "/work/<example>\nline"}
            return reply

    prefixes = []
    for count in (1, 2):
        token = "nt_" + str(count) * 32
        broker = ChangingCatalog()
        context = RealisticRegistration()
        codec = ExecutionCodec()
        policy = RelayPolicy(("Bash",), (), ("Bash",), True, (API,), observed_tool_inventory=True)
        relay = NativeRelayAdapter(
            broker, Resolver(), NativeLimits(), policy, lambda: 0.0, profile=CLAUDE_PROFILE
        )
        register_native_relay(context, relay)
        cache = {"type": "ephemeral"}
        result = {
            "type": "tool_result",
            "tool_use_id": "prior",
            "content": " ".join(IDS),
            "cache_control": cache,
        }
        body = {
            "model": "test",
            "max_tokens": 256,
            "system": [{"type": "text", "text": "Stable policy", "cache_control": cache}],
            "tools": [
                {"name": "Bash", "input_schema": {"type": "object", "properties": {}}, "cache_control": cache}
            ],
            "messages": [
                {"role": "user", "content": "Run the check."},
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "prior", "name": "Bash", "input": {}}],
                },
                {"role": "user", "content": [result]},
            ],
        }
        if system_suffix:
            body["messages"].append(
                {
                    "role": "system",
                    "content": [{"type": "text", "text": "Native metadata", "cache_control": cache}],
                }
            )
        original = deepcopy(body)
        raw = {"headers": {"anthropic-version": "2023-06-01"}, "content": body}
        outcome = await context.hooks["native-intent-h1"][0]("test", raw, await codec.decode(raw))
        encoded = codec.sdk.encode(
            AnnotatedLLMRequest(**outcome.annotated_request), LLMRequest(raw["headers"], body)
        )
        request = {"headers": encoded.headers, "content": encoded.content}
        model = Proposals(stream, [{"command": "pwd", "nomos": {**intent(), "turn": token}}])
        await invoke(context, SimpleNamespace(request_codec=codec, response_codec=codec), request, model)
        assert body == original
        assert broker.calls[0][1]["user_context"] == "Run the check."
        (sent,) = model.requests
        provider = sent["content"]
        if system_suffix:
            assert provider["messages"].pop() == original["messages"][-1]
        tail = provider["messages"][-1]["content"].pop()
        assert tail["type"] == "text" and "cache_control" not in tail
        assert tail["text"].startswith("Nomos turn: current oversight metadata.")
        assert token not in tail["text"]
        assert "observation=" in tail["text"] and "args=" not in tail["text"]
        assert "<example>" not in tail["text"] and r"\u003cexample\u003e\nline" in tail["text"]
        assert all(eid in tail["text"] for eid in IDS[:count])
        assert (IDS[1] in tail["text"]) == (count == 2)
        assert token not in json.dumps(provider)
        assert provider["messages"][-1]["content"] == [result]
        assert provider["tools"][0]["cache_control"] == cache
        assert provider["system"][0] == original["system"][0]
        assert "Nomos evidence catalog" not in json.dumps(provider["system"])
        assert "removes it before Claude Code sees the tool call" in json.dumps(provider["system"])
        prefixes.append(json.dumps(provider))
    assert prefixes[0] == prefixes[1]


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
    assert request == original
    assert first == without_schema_token(original)
    system1 = first["content"].pop("system")
    system2 = second["content"].pop("system")
    assert first == second
    tail = first["content"]["messages"][-1]["content"][-1]["text"]
    assert all(eid in tail and eid not in json.dumps(system1) for eid in IDS)
    assert tail.startswith("Nomos turn: " + intent()["turn"])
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


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("choice", [None, {"type": "tool", "name": "Bash"}, {"type": "none"}])
async def test_observed_provider_respects_single_claim_capacity(stream, choice):
    context, _, execution, request = await registered(CLAUDE_PROFILE, observed=True)
    if choice is not None:
        request["content"]["tool_choice"] = choice
    original = deepcopy(request)
    model = Proposals(stream, [{"command": "pwd", "nomos": intent()}])
    await invoke(context, execution, request, model)
    assert request == original
    (actual,) = model.requests
    expected = choice or {"type": "auto"}
    if expected["type"] != "none":
        expected = {**expected, "disable_parallel_tool_use": True}
    assert actual["content"]["tool_choice"] == expected
    expected_tools = without_schema_token(original)["content"]["tools"]
    oversight = expected_tools[0]["input_schema"]["properties"]["nomos"]
    del oversight["properties"]["turn"]
    oversight["required"].remove("turn")
    assert actual["content"]["tools"] == expected_tools


@pytest.mark.parametrize("failure", ["confirmed", "unverified", "other", "malformed", "lost"])
async def test_only_confirmed_precommit_reconciliation_refusal_preserves_the_claude_route(failure):
    from nemo_relay_nomos.native_contracts import CLAUDE_PROFILE, BrokerRefusal

    class Pending(Broker):
        failed = False

        async def call(self, method, payload):
            if method == "request.open" and not self.failed:
                self.failed = True
                if failure == "malformed":
                    return {"request": {"unexpected": True}}
                if failure == "lost":
                    raise OSError("lost reply")
                kind = NativeError if failure == "unverified" else BrokerRefusal
                code = "storage_unavailable" if failure == "other" else "session_requires_reconciliation"
                raise kind(code, "unknown", "refused")
            return await super().call(method, payload)

    from nemo_relay_nomos.worker import _NativeCancellationBroker

    broker = Pending()
    policy = RelayPolicy(("toy",), (), ("toy",), False, ("anthropic_messages",), observed_tool_inventory=True)
    relay = NativeRelayAdapter(
        _NativeCancellationBroker(broker),
        Resolver(),
        NativeLimits(),
        policy,
        lambda: 0.0,
        profile=CLAUDE_PROFILE,
    )
    request = ModelRequest(
        binding(), "anthropic_messages", {"tools": [tool("anthropic_messages")], "messages": []}
    )
    with pytest.raises(NativeError):
        await relay.augment(request)
    errors = [{"tool_use_id": "call-pending", "tool_name": "toy", "arguments_sha256": "33" * 32}]
    if failure == "confirmed":
        result = await relay.augment(request, previous_tool_errors=errors)
        assert result.request == handle()
        assert broker.calls[0][1]["previous_tool_errors"] == errors
    else:
        with pytest.raises(NativeError):
            await relay.augment(request, previous_tool_errors=errors)
        assert not broker.calls


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "case", ["exact", "changed", "unknown_citation", "unsupported_provider", "changed_model"]
)
async def test_observed_claude_strict_repair_only_releases_exact_local_business_arguments(stream, case):
    strict = case != "unsupported_provider"
    context, broker, execution, request = await registered(
        CLAUDE_PROFILE, observed=True, strict_recovery=strict
    )
    if case == "changed_model":
        request["content"]["model"] = "different"
    command = "printf 'private-marker-42'"
    first = {"command": command}
    second = {
        "command": command if case != "changed" else "different",
        "nomos": {**intent(), "evidence": ["ev_" + "9" * 32] if case == "unknown_citation" else [IDS[0]]},
    }
    model = Proposals(stream, [first, second])
    out = await invoke(context, execution, request, model)
    assert len(model.requests) == 2
    retry = model.requests[1]["content"]
    assert command not in json.dumps(retry["tools"]) and command not in json.dumps(retry["system"])
    only = retry["tools"][0]
    if strict and case != "changed_model":
        assert only["name"] == "Bash" and only["strict"] is True
        assert set(only["input_schema"]["required"]) == {"nomos"}
        assert retry["messages"][-1]["content"][:-1] == request["content"]["messages"][-1]["content"][:-1]
        assert command in retry["messages"][-1]["content"][-1]["text"]
    else:
        assert only.get("strict") is not True
    captures = [p["captures"] for m, p in broker.calls if m == "intent.capture_batch"]
    if case in ("changed", "unknown_citation"):
        assert not captures and "Nomos withheld" in json.dumps(out)
        assert any(m == "request.cancel" for m, _ in broker.calls)
    else:
        assert captures[0][0]["business_arguments"] == first
        assert captures[0][0]["key"]["provider_response_id"] == "msg_2"


@pytest.mark.parametrize(
    "choice, strict",
    [
        ({"type": "auto", "disable_parallel_tool_use": True}, True),
        ({"type": "tool", "name": "Selected"}, True),
        ({"type": "tool", "name": "Discovery"}, False),
        ({"type": "future_provider_choice", "options": ["Discovery"]}, False),
    ],
)
def test_strict_correction_preserves_discovery_transcript_other_tools_and_provider_choice(choice, strict):
    from nemo_relay_nomos.native_relay import _correction_request

    tool = {
        "name": "Selected",
        "input_schema": {"type": "object", "properties": {"label": {"type": "string"}}},
        "defer_loading": True,
    }
    discovery = {"name": "Discovery", "input_schema": {"type": "object", "properties": {}}}
    reference = {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "prev",
                "content": [{"type": "tool_reference", "tool_name": "Selected"}],
            }
        ],
    }
    system = {"role": "system", "content": [{"type": "text", "text": "native trailing metadata"}]}
    body = {"tools": [discovery, tool], "messages": [reference, system], "tool_choice": choice}
    original = deepcopy(body)
    corrected = _correction_request(
        {"content": body},
        "nt_" + "a" * 32,
        proposals=(("Selected", b'{"label":"private"}'),),
        strict_recovery=True,
        evidence=True,
    )["content"]
    assert corrected["tool_choice"] == choice
    assert body == original
    assert [message["role"] for message in corrected["messages"]] == ["user", "system"]
    assert corrected["messages"][1] == system
    assert corrected["messages"][0]["content"][0] == reference["content"][0]
    assert corrected["messages"] == original["messages"]
    assert corrected["tools"][0] == discovery
    assert corrected["tools"][1]["defer_loading"] is True
    assert (corrected["tools"][1].get("strict") is True) == strict
    assert "private" not in json.dumps(corrected["tools"])


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("selection", [None, ("Bash", "Edit", "Write")])
async def test_registered_observed_tool_free_turn_round_trips_with_catalog(stream, selection):
    policy = RelayPolicy(
        ("Bash",), (), ("Bash",), True, (API,), observed_tool_inventory=True, guarded_tool_names=selection
    )
    context, broker, execution, request = await registered(
        CLAUDE_PROFILE, observed=True, tool_free=True, policy=policy
    )
    frames = [
        ProviderFrame(API, "message_start", {"message": {"id": "m1"}}),
        ProviderFrame(
            API, "content_block_start", {"index": 0, "content_block": {"type": "text", "text": "done"}}
        ),
        ProviderFrame(API, "content_block_stop", {"index": 0}),
        ProviderFrame(API, "message_delta", {"delta": {"stop_reason": "end_turn"}}),
        ProviderFrame(API, "message_stop", {}),
    ]
    response = {
        "type": "message",
        "id": "m1",
        "content": [{"type": "text", "text": "done"}],
        "stop_reason": "end_turn",
    }
    model = NextModel(response, frames if stream else None)
    key = "native-intent-stream-h2" if stream else "native-intent-h2"
    result = context.hooks[key][0]("test", request, execution, model)
    actual = [frame async for frame in result] if stream else await result
    assert "done" in json.dumps(actual)
    assert model.calls == 1
    assert [p["schemas"] for m, p in broker.calls if m == "request.open"] == [[]]
    assert not any(m == "intent.capture_batch" for m, _ in broker.calls)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "failure", ["sdk", "program", "internal", "deadline", "cancelled", "cancel_unconfirmed"]
)
async def test_unverified_strict_correction_never_retries_or_releases(stream, failure):
    from grpc import StatusCode
    from grpc.aio import AioRpcError, Metadata
    from nemo_relay_plugin import WorkerSdkError

    class Gateway(Proposals):
        def call(self, request):
            if not self.requests:
                return super().call(request)
            self.requests.append(deepcopy(request))
            if failure in ("sdk", "cancel_unconfirmed"):
                error = WorkerSdkError("provider unavailable")
            elif failure == "program":
                error = ValueError("invalid program")
            else:
                statuses = {
                    "internal": StatusCode.INTERNAL,
                    "deadline": StatusCode.DEADLINE_EXCEEDED,
                    "cancelled": StatusCode.CANCELLED,
                }
                error = AioRpcError(statuses[failure], Metadata(), Metadata())

            if self.stream:

                async def refused_frames():
                    raise error
                    yield  # An async generator that errors before its first frame.

                return refused_frames()

            async def refused():
                raise error

            return refused()

    context, broker, execution, request = await registered(
        CLAUDE_PROFILE, observed=True, strict_recovery=True
    )
    model = Gateway(stream, [{"command": "pwd"}])
    if failure == "cancel_unconfirmed":
        call = broker.call

        async def unacknowledged(method, payload):
            if method == "request.cancel":
                return {"cancelled": False}
            return await call(method, payload)

        broker.call = unacknowledged
    if failure == "sdk" or (failure == "internal" and stream):
        out = await invoke(context, execution, request, model)
        assert "could not verify the model correction" in json.dumps(out)
    else:
        with pytest.raises(NativeError):
            await invoke(context, execution, request, model)
    assert len(model.requests) == 2
    assert model.requests[1]["content"]["tools"][0]["strict"] is True
    assert all(m != "intent.capture_batch" for m, _ in broker.calls)


async def test_partial_strict_stream_is_never_replayed_on_late_schema_error():
    from nemo_relay_plugin import WorkerSdkError

    class Partial(Proposals):
        def call(self, request):
            if not self.requests:
                return super().call(request)
            self.requests.append(deepcopy(request))

            async def events():
                yield {"type": "message_start", "message": {"id": "partial", "content": []}}
                raise WorkerSdkError('HTTP 400: {"type":"error","error":{"type":"invalid_request_error"}}')

            return events()

    context, broker, execution, request = await registered(
        CLAUDE_PROFILE, observed=True, strict_recovery=True
    )
    model = Partial(True, [{"command": "pwd"}])
    with pytest.raises(NativeError):
        await invoke(context, execution, request, model)
    assert len(model.requests) == 2 and all(m != "intent.capture_batch" for m, _ in broker.calls)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("acknowledged", [False, True])
async def test_concurrent_optional_corrections_wait_for_exact_broker_cancellation(stream, acknowledged):
    from nemo_relay_plugin import WorkerSdkError

    class FailedCorrection(Proposals):
        def __init__(self):
            super().__init__(stream, [{"command": "pwd"}])
            self.at_correction = asyncio.Event()
            self.release = asyncio.Event()
            self.failed = asyncio.Event()

        def call(self, request):
            if not self.requests:
                return super().call(request)
            self.requests.append(deepcopy(request))

            async def fail():
                self.at_correction.set()
                await self.release.wait()
                self.failed.set()
                raise WorkerSdkError("unconfirmed upstream correction")

            if stream:

                async def empty():
                    await fail()
                    yield  # The failure occurs before any provider frame.

                return empty()
            return fail()

    context, broker, execution, request = await registered(
        CLAUDE_PROFILE, observed=True, strict_recovery=True
    )
    original = broker.call
    cancel_started = asyncio.Event()
    ack = asyncio.Event()
    cancellations = []

    async def pause_ack(method, payload):
        if method != "request.cancel":
            return await original(method, payload)
        cancellations.append(payload)
        cancel_started.set()
        await ack.wait()
        return {"cancelled": acknowledged}

    broker.call = pause_ack
    first, second = FailedCorrection(), FailedCorrection()
    jobs = [asyncio.create_task(invoke(context, execution, request, model)) for model in (first, second)]
    try:
        await asyncio.wait_for(asyncio.gather(first.at_correction.wait(), second.at_correction.wait()), 2)
        first.release.set()
        await asyncio.wait_for(cancel_started.wait(), 2)
        second.release.set()
        await asyncio.wait_for(second.failed.wait(), 2)
        assert not any(job.done() for job in jobs) and len(cancellations) == 1
    finally:
        first.release.set()
        second.release.set()
        ack.set()
        outcomes = await asyncio.gather(*jobs, return_exceptions=True)
    assert len(cancellations) == 1
    assert all(method != "intent.capture_batch" for method, _ in broker.calls)
    if acknowledged:
        assert all("could not verify the model correction" in json.dumps(outcome) for outcome in outcomes)
    else:
        assert all(isinstance(outcome, NativeError) for outcome in outcomes)


@pytest.mark.parametrize("interrupt_owner", [False, True])
async def test_waiter_cancellation_does_not_erase_or_repeat_the_owner_ack(interrupt_owner):
    import gc
    import weakref

    broker = PausingBroker("request.cancel")
    relay = adapter(broker)
    exact = (await asyncio.wait_for(relay.augment(admission("same")), 2)).request
    marker = weakref.ref(exact)
    waiter_started = asyncio.Event()

    async def join_cancellation(request):
        waiter_started.set()
        return await relay._cancel(request, "late")

    tasks = []

    def start(awaitable):
        task = asyncio.create_task(awaitable)
        tasks.append(task)
        return task

    async def exercise(request):
        owner = start(relay._cancel(request, "first"))
        await broker.started.wait()
        with pytest.raises(NativeError, match="request_conflict"):
            await relay.augment(admission("same"))
        interrupted_waiter = start(join_cancellation(request))
        await waiter_started.wait()
        interrupted_waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await interrupted_waiter
        waiter = start(relay._cancel(request, "last"))
        await asyncio.sleep(0)
        assert not waiter.done() and not owner.done()
        if interrupt_owner:
            owner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await owner
        else:
            broker.resume.set()
            assert await owner
        assert await waiter is not interrupt_owner
        assert (await relay._cancel(request, "duplicate")) is not interrupt_owner
        assert relay._closed is interrupt_owner and not relay._pending_cancellations
        assert [m for m, _ in broker.calls].count("request.cancel") == 1

    scenario = start(exercise(exact))
    try:
        # A hard deadline on the entire interleaving also bounds a broken owner
        # that waits forever or suppresses cancellation while a waiter joins it.
        done, _ = await asyncio.wait([scenario], timeout=2)
        assert done, "Cancellation participants did not finish within the test deadline"
        scenario.result()
    finally:
        broker.resume.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        settled, pending = await asyncio.wait(tasks, timeout=2)
        for task in settled:
            if not task.cancelled():
                task.exception()
        assert not pending, "Cancellation test tasks did not terminate during cleanup"

    # The completed receipt cannot keep the handle or future alive after all
    # callbacks finish; a distinct handle never inherits another identity's result.
    tasks.clear()
    del exact, done, settled, task, scenario
    await asyncio.sleep(0)
    gc.collect()
    assert marker() is None and not relay._cancelled


async def assert_first_client_frame_refused(context, execution, request, model):
    client = context.hooks["native-intent-stream-h2"][0]("test", request, execution, model)
    try:
        # A later error after a leaked prefix would also break a list comprehension.
        # The client's very first read must itself raise the native refusal.
        with pytest.raises(NativeError):
            await asyncio.wait_for(anext(client), 1)
    finally:
        await asyncio.wait_for(client.aclose(), 1)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("terminal", ["acknowledged", "broker_refused", "retirement_lost"])
async def test_observed_claude_expiry_at_real_terminal_join_preserves_only_a_confirmed_route(
    stream, terminal
):
    from uuid import uuid4

    from nemo_relay_nomos.native_contracts import Activation
    from nemo_relay_nomos.worker import _NativeBindingResolver, _NativeCancellationBroker

    class Held(Broker):
        def __init__(self):
            super().__init__()
            self.opens = 0

        async def call(self, method, payload):
            value = await super().call(method, payload)
            if method == "request.open":
                self.opens += 1
                value["request"]["binding"] = payload["binding"]
                value["request"]["turn_token"] = "nt_" + f"{self.opens:032x}"
            if method == "request.cancel" and terminal == "broker_refused":
                return {"cancelled": False}
            return value

    now = 0.0
    real_broker = Held()
    broker = _NativeCancellationBroker(real_broker)
    limits = NativeLimits(response_seconds=1)
    session = binding().session
    policy = RelayPolicy(("Bash",), (), ("Bash",), False, (API,), observed_tool_inventory=True)

    class FinalJoin(_NativeBindingResolver):
        async def resolve(self, scope):
            if terminal == "retirement_lost" and scope["phase"] == "cancelled":
                raise NativeError("native_binding_unavailable", "unknown", "unconfirmed retirement")
            return await super().resolve(scope)

    resolver = FinalJoin(
        broker,
        activation=Activation(session.activation_id, session.epoch, CLAUDE_PROFILE, "cooperative"),
        session=session,
        route_id="route",
        limits=limits,
        policy=policy,
        clock=lambda: now,
        random_id=lambda: str(uuid4()),
    )
    relay = NativeRelayAdapter(broker, resolver, limits, policy, lambda: now, profile=CLAUDE_PROFILE)
    context = RealisticRegistration()
    register_native_relay(context, relay)
    codec = ExecutionCodec()
    execution_context = SimpleNamespace(request_codec=codec, response_codec=codec)

    class Provider(Proposals):
        def call(self, request):
            nonlocal now
            if not self.requests:
                # H2 entered on time but the H1 resolver admission expires while
                # the first otherwise-valid tool proposal is being generated.
                now += limits.response_seconds
            return super().call(request)

    # A single provider assigns distinct message and call identities across turns.
    provider = Provider(
        stream,
        [
            {"command": "pwd", "nomos": {**intent(), "turn": "nt_" + f"{turn_number:032x}"}}
            for turn_number in (1, 2)
        ],
    )

    async def turn():
        request = {
            "headers": {},
            "content": {
                "model": "test",
                "messages": [{"role": "user", "content": "Read."}],
                "tools": [
                    {
                        "name": "Bash",
                        "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}},
                    }
                ],
            },
        }
        effective = await context.hooks["native-intent-h1"][0]("test", request, await codec.decode(request))
        encoded = codec.sdk.encode(
            AnnotatedLLMRequest(**effective.annotated_request),
            LLMRequest(request["headers"], request["content"]),
        )

        request = {"headers": encoded.headers, "content": encoded.content}
        if stream and terminal != "acknowledged":
            return await assert_first_client_frame_refused(context, execution_context, request, provider)
        return await invoke(context, execution_context, request, provider)

    if terminal == "acknowledged":
        reply = json.dumps(await turn())
        assert "reached the time limit" in reply and "tool_use" not in reply and not relay._closed
        fresh = json.dumps(await turn())
        assert "tool_use" in fresh and "nomos" not in fresh
        assert '"toolu_2"' in fresh and '"toolu_1"' not in fresh
    else:
        if stream:
            await turn()  # The first H2 read must fail, without any output prefix.
        else:
            with pytest.raises(NativeError):
                await turn()
        assert relay._closed
        with pytest.raises(NativeError):
            await turn()  # H1 refuses the next turn before provider dispatch.

    captures = [
        capture
        for method, payload in real_broker.calls
        if method == "intent.capture_batch"
        for capture in payload["captures"]
    ]
    count = 2 if terminal == "acknowledged" else 1
    assert [capture["native_call_alias"] for capture in captures] == [
        f"toolu_{n}" for n in range(1, count + 1)
    ]
    assert [capture["key"]["provider_call_id"] for capture in captures] == [
        capture["native_call_alias"] for capture in captures
    ]
    assert [capture["key"]["provider_response_id"] for capture in captures] == [
        f"msg_{n}" for n in range(1, count + 1)
    ]
    assert len({capture["key"]["request"]["request_id"] for capture in captures}) == count
    assert len([entry for method, entry in real_broker.calls if method == "request.cancel"]) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_observed_claude_generation_timeout_before_response_confirms_no_release(stream):
    context, broker, execution, request = await registered(
        CLAUDE_PROFILE, observed=True, limits=NativeLimits(response_seconds=0.05)
    )

    class Slow:
        def __init__(self):
            self.stream = stream
            self.closed = False

        def call(self, request):
            async def wait():
                try:
                    await asyncio.Event().wait()
                finally:
                    self.closed = True

            if stream:

                async def first_frame():
                    await wait()
                    yield {}

                return first_frame()
            return wait()

    provider = Slow()
    reply = await asyncio.wait_for(invoke(context, execution, request, provider), 1)
    assert (
        provider.closed
        and "reached the time limit" in json.dumps(reply)
        and "tool_use" not in json.dumps(reply)
    )
    assert [m for m, _ in broker.calls].count("request.cancel") == 1
    assert all(m != "intent.capture_batch" for m, _ in broker.calls)


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("close_fails", [False, True])
async def test_timed_out_claude_stream_does_not_poison_followup_after_confirmed_close(partial, close_fails):
    context, broker, execution, request = await registered(
        CLAUDE_PROFILE, observed=True, limits=NativeLimits(response_seconds=0.05)
    )

    class SlowProvider:
        stream = True
        returned_frame = False
        close_attempts = 0
        closed = False

        def call(self, request):
            return self

        def __aiter__(self):
            return self

        async def __anext__(self):
            if partial and not self.returned_frame:
                self.returned_frame = True
                return {"type": "message_start", "message": {"id": "msg_partial", "content": []}}
            await asyncio.Event().wait()

        async def aclose(self):
            self.close_attempts += 1
            # Closing this transport requires an event-loop turn after expiry.
            await asyncio.sleep(0)
            if close_fails:
                raise RuntimeError("fixture transport cleanup failed")
            self.closed = True

    provider = SlowProvider()
    if partial or close_fails:
        await assert_first_client_frame_refused(context, execution, request, provider)
    else:
        out = await asyncio.wait_for(invoke(context, execution, request, provider), 1)
        assert "reached the time limit" in json.dumps(out) and "tool_use" not in json.dumps(out)
    assert provider.close_attempts == 1
    assert provider.closed is not close_fails
    assert [m for m, _ in broker.calls].count("request.cancel") == 1
    assert all(m != "intent.capture_batch" for m, _ in broker.calls)

    raw = {
        "headers": {},
        "content": {
            "model": "test",
            "messages": [{"role": "user", "content": "Fresh request " + " ".join(IDS)}],
            "tools": [
                {
                    "name": "Bash",
                    "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}},
                }
            ],
        },
    }
    codec = execution.request_codec
    annotated = await codec.decode(raw)
    hook = context.hooks["native-intent-h1"][0]
    if close_fails:
        with pytest.raises(NativeError, match="native_route_closed"):
            await hook("test", raw, annotated)
        assert [m for m, _ in broker.calls].count("request.open") == 1
    else:
        entry = await hook("test", raw, annotated)
        encoded = codec.sdk.encode(
            AnnotatedLLMRequest(**entry.annotated_request), LLMRequest(raw["headers"], raw["content"])
        )
        actual = await invoke(
            context,
            execution,
            {"headers": encoded.headers, "content": encoded.content},
            Proposals(True, [{"command": "pwd", "nomos": intent()}]),
        )
        assert "tool_use" in json.dumps(actual)
        assert [m for m, _ in broker.calls].count("request.open") == 2


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "case", ["native", "fixed_native", "mixed", "mixed_repair", "changed_native", "promoted"]
)
async def test_exact_claude_scope_owns_only_selected_tools_and_mixed_repairs(stream, case):
    native = {
        "name": "McpDeferred",
        "description": "Previously unknown local tool.",
        "defer_loading": True,
        "input_schema": {
            "type": "object",
            "properties": {"nomos": {"type": "string"}},
            "required": ["nomos"],
        },
    }
    guarded = {
        "name": "Edit",
        "description": "Newly promoted edit tool.",
        "input_schema": {"type": "object", "properties": {"filename": {"type": "string"}}},
    }
    selected = ("Bash", "Edit", "Write")
    # Initial offered tool 'Read' is native-only. Neither promoted tool had to exist at launch.
    policy = RelayPolicy(
        (), ("Read",), ("Read",), True, (API,), observed_tool_inventory=True, guarded_tool_names=selected
    )
    offers = [native] if case == "native" else [native, guarded]
    context, broker, execution, request = await registered(
        CLAUDE_PROFILE, strict_recovery=True, policy=policy, offers=offers
    )
    native_input = {"nomos": "original-native-business-field"}
    native_call = ("McpDeferred", native_input)
    selected_args = {"filename": "demo", "nomos": {**intent(), "evidence": [IDS[0]]}}
    clean = ("Edit", selected_args)
    if case == "fixed_native":
        request["content"]["tool_choice"] = {"type": "tool", "name": "McpDeferred"}
    plans = {
        "native": [native_call],
        "fixed_native": [native_call],
        "mixed": [[native_call, clean]],
        "mixed_repair": [[native_call, ("Edit", {"filename": "demo"})], [native_call, clean]],
        "changed_native": [
            [native_call, ("Edit", {"filename": "demo"})],
            [("McpDeferred", {"nomos": "changed"}), clean],
        ],
        "promoted": [("Edit", {"filename": "demo"}), clean],
    }
    model = Proposals(stream, plans[case])
    output = json.dumps(await invoke(context, execution, request, model))
    assert len(model.requests) == len(plans[case])
    original_offer = model.requests[0]["content"]
    assert original_offer["tools"][0] == native
    if case in ("native", "fixed_native"):
        assert original_offer.get("tool_choice") == request["content"].get("tool_choice")
    if len(offers) > 1:
        assert "nomos" in original_offer["tools"][1]["input_schema"]["required"]
    captures = [
        call
        for method, payload in broker.calls
        if method == "intent.capture_batch"
        for call in payload["captures"]
    ]
    expected = [] if case in ("native", "fixed_native", "changed_native") else ["Edit"]
    assert [call["tool_name"] for call in captures] == expected
    if captures:
        assert captures[0]["intent"]["evidence"] == [IDS[0]] and captures[0]["business_arguments"] == {
            "filename": "demo"
        }
    if case == "changed_native":
        assert "Nomos withheld" in output and "tool_use" not in output
    elif case != "promoted":
        assert native_input["nomos"] in output
    if case in ("mixed_repair", "changed_native", "promoted"):
        assert model.requests[1]["content"]["tools"][0] == native
        assert (model.requests[1]["content"]["tools"][1].get("strict") is True) == (case == "promoted")


def stock_edit_tool():
    strings = ["file_path", "old_string", "new_string"]
    return {
        "name": "Edit",
        "input_schema": {
            "type": "object",
            "properties": {
                **{key: {"type": "string"} for key in strings},
                "replace_all": {"type": "boolean", "default": False},
            },
            "required": strings,
            "additionalProperties": False,
        },
    }


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "case", ["false", "true", "explicit_true", "omitted", "file", "text", "added", "abstain"]
)
async def test_edit_repair_requires_explicit_default_and_exact_arguments(stream, case):
    offered = stock_edit_tool()
    context, broker, execution, request = await registered(
        CLAUDE_PROFILE, observed=True, offers=[offered], strict_recovery=True
    )
    (record,) = [p["schemas"][0] for m, p in broker.calls if m == "request.open"]
    assert record["definition"] == offered
    assert request["content"]["tools"][0]["input_schema"]["required"] == [
        "file_path",
        "old_string",
        "new_string",
        "replace_all",
        "nomos",
    ]
    original = {"file_path": "/demo", "old_string": "old", "new_string": "new", "nomos": intent()}
    if case == "explicit_true":
        original["replace_all"] = True
    fixed = {**original, "replace_all": case == "true"}
    if case == "omitted":
        del fixed["replace_all"]
    if case == "file":
        fixed["file_path"] = "/different"
    if case == "text":
        fixed["new_string"] = "different"
    second = [("Edit", fixed)] * (2 if case == "added" else 1)
    if case == "abstain":
        second = []

    class Model(Proposals):
        def call(self, request):
            if self.requests and case == "abstain":
                self.stop = "end_turn"
            return super().call(request)

    model = Model(stream, [("Edit", original), second])
    output = json.dumps(await invoke(context, execution, request, model))
    captures = [p["captures"] for m, p in broker.calls if m == "intent.capture_batch"]
    assert len(model.requests) == (1 if case == "explicit_true" else 2)
    if case != "explicit_true":
        retry = model.requests[1]["content"]
        assert "replace_all" in retry["tools"][0]["input_schema"]["required"]
        assert retry["messages"][-1]["content"][:-1] == request["content"]["messages"][-1]["content"][:-1]
        assert '"replace_all":false' in retry["messages"][-1]["content"][-1]["text"]
        assert "edit_replace_all_missing" in json.dumps(retry["system"])
    if case in ("false", "explicit_true"):
        assert "toolu_" in output and "nomos" not in output
        assert len(captures) == 1 and len(captures[0]) == 1
        assert captures[0][0]["business_arguments"] == {
            "file_path": "/demo",
            "old_string": "old",
            "new_string": "new",
            "replace_all": case == "explicit_true",
        }
    else:
        assert not captures and "toolu_" not in output
        if case == "abstain":
            assert not any(m == "request.cancel" for m, p in broker.calls)
        else:
            diagnostic = "edit_replace_all_missing" if case == "omitted" else "proposal_changed"
            assert diagnostic in output and "[Nomos wrapper status]" in output and "not_executed" in output
            assert "proposal_withheld" in output and handle().turn_token not in output
            assert [p["reason"] for m, p in broker.calls if m == "request.cancel"] == [
                "proposal_withheld:" + diagnostic
            ]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("case", ["valid", "off_catalog", "duplicate", "repair", "omit"])
async def test_observed_catalog_frozen_and_enforced_before_first_capture(stream, case):
    context, broker, execution, request = await registered(CLAUDE_PROFILE, observed=True)
    catalog = [p for m, p in broker.calls if m == "evidence.catalog"]
    assert len(catalog) == 1 and catalog[0]["request"] == dataclasses.asdict(handle())
    ids = {"valid": [IDS[0]], "duplicate": [IDS[1], IDS[1]]}.get(case, ["ev_" + "9" * 32])
    first = {"command": "pwd", "nomos": {**intent(), "evidence": ids}}
    second = deepcopy(first)
    if case == "repair":
        second["nomos"]["evidence"] = [IDS[0]]
    if case == "omit":
        del second["nomos"]["evidence"]
    model = Proposals(stream, [first, second])
    output = json.dumps(await invoke(context, execution, request, model))
    assert len(model.requests) == (1 if case == "valid" else 2)
    captures = [p["captures"][0] for m, p in broker.calls if m == "intent.capture_batch"]
    if case in ("duplicate", "off_catalog"):
        assert not captures and "toolu_" not in output
        assert ("evidence_duplicate" if case == "duplicate" else "evidence_not_offered") in output
    else:
        assert len(captures) == 1 and captures[0]["intent"] == second["nomos"]
        assert captures[0]["key"]["provider_call_id"] == ("toolu_1" if case == "valid" else "toolu_2")


@pytest.mark.parametrize("choice_type", ["auto", "any", "tool"])
@pytest.mark.parametrize("preference", [True, False, None])
@pytest.mark.parametrize("mixed", [True, False])
async def test_sdk_explicit_custom_deferred_offers_and_parallel_preference(choice_type, preference, mixed):
    native = {
        "name": "Read",
        "type": "custom",
        "defer_loading": True,
        "input_schema": {"type": "object", "properties": {"nomos": {"type": "string"}}},
        "input_examples": [{"nomos": "business"}],
    }
    edit = {
        **stock_edit_tool(),
        "type": "custom",
        "defer_loading": True,
        "input_examples": [{"file_path": "/demo"}],
    }
    offers = [native, edit] if mixed else [native]
    policy = RelayPolicy(
        (), ("Read",), ("Read",), True, (API,), observed_tool_inventory=True, guarded_tool_names=("Edit",)
    )
    choice = {"type": choice_type}
    if choice_type == "tool":
        choice["name"] = "Read"
    if preference is not None:
        choice["disable_parallel_tool_use"] = preference
    context, broker, execution, request = await registered(
        CLAUDE_PROFILE, policy=policy, offers=offers, choice=choice
    )
    assert [p["schemas"] for m, p in broker.calls if m == "request.open"] == [
        [{"tool_name": item["name"], "definition": item, "guarded": item is edit} for item in offers]
    ]
    model = Proposals(False, [("Read", {"nomos": "business"})])
    await invoke(context, execution, request, model)
    outbound = model.requests[0]["content"]
    assert outbound["tools"][0] == native
    if mixed:
        guarded = outbound["tools"][1]
        assert guarded["type"] == "custom" and guarded["defer_loading"] and "input_examples" not in guarded
        assert "nomos" in guarded["input_schema"]["required"]
    if mixed and choice_type != "tool":
        choice["disable_parallel_tool_use"] = True
    assert outbound["tool_choice"] == choice


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reason", ["end_turn", "stop_sequence", "max_tokens", None])
async def test_observed_tool_with_bad_terminal_is_cancelled_before_release(stream, reason):
    context, broker, execution, request = await registered(CLAUDE_PROFILE, observed=True)
    model = Proposals(stream, [{"command": "pwd", "nomos": intent()}], stop=reason)
    output = json.dumps(await invoke(context, execution, request, model))
    assert "toolu_" not in output and "provider_incomplete" in output
    assert ("stream_refused" if stream else "response_refused") in output
    assert "not_executed" in output
    assert [m for m, _ in broker.calls] == ["request.open", "evidence.catalog", "request.cancel"]


@pytest.mark.parametrize(
    "case",
    [
        "duplicate",
        "conflict",
        "premature",
        "missing",
        "incomplete",
        "partial",
        "early_start",
        "extra_terminal",
    ],
)
async def test_observed_stream_terminal_requires_one_final_reason_and_closed_blocks(case):
    class Model(Proposals):
        def call(self, request):
            events = super().call(request)

            async def send():
                async for event in events:
                    if case == "extra_terminal" and event["type"] == "message_stop":
                        event["stop_reason"] = "end_turn"
                    if case == "early_start" and event["type"] == "message_start":
                        event["message"]["stop_reason"] = "tool_use"
                    if case == "premature" and event["type"] == "content_block_stop":
                        yield {"type": "message_delta", "delta": {"stop_reason": "tool_use"}}
                    if event["type"] == "message_delta":
                        if case == "missing":
                            continue
                        if case in ("duplicate", "partial"):
                            yield {
                                "type": "message_delta",
                                "delta": {"stop_reason": None if case == "partial" else "tool_use"},
                            }
                        if case == "conflict":
                            yield event
                            yield {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}
                            continue
                    if case == "incomplete" and event["type"] == "message_stop":
                        break
                    yield event

            return send()

    context, broker, execution, request = await registered(CLAUDE_PROFILE, observed=True)
    model = Model(True, [{"command": "pwd", "nomos": intent()}])
    output = json.dumps(await invoke(context, execution, request, model))
    assert len(model.requests) == 1
    if case == "partial":
        assert "toolu_1" in output and broker.calls[-1][0] == "intent.capture_batch"
    else:
        assert "toolu_" not in output and "not_executed" in output
        assert [m for m, _ in broker.calls] == ["request.open", "evidence.catalog", "request.cancel"]
        # Reuse the same worker for a fresh admission immediately after confirmed cancellation.
        fresh = {
            "headers": {},
            "content": {
                "model": "test",
                "max_tokens": 32,
                "messages": [{"role": "user", "content": ", ".join(IDS)}],
                "tools": [tool(API, "Bash")],
            },
        }
        codec = execution.request_codec
        effective = await context.hooks["native-intent-h1"][0]("test", fresh, await codec.decode(fresh))
        encoded = codec.sdk.encode(
            AnnotatedLLMRequest(**effective.annotated_request), LLMRequest(fresh["headers"], fresh["content"])
        )
        good = Proposals(True, [{"command": "pwd", "nomos": intent()}])
        out = await invoke(context, execution, {"headers": encoded.headers, "content": encoded.content}, good)
        assert "toolu_1" in json.dumps(out) and broker.calls[-1][0] == "intent.capture_batch"


async def test_observed_oversized_messages_keep_full_history_and_bound_legacy_preview():
    broker = Broker()
    policy = RelayPolicy(("Bash",), (), ("Bash",), False, (API,), observed_tool_inventory=True)
    relay = NativeRelayAdapter(
        broker, Resolver(), NativeLimits(), policy, lambda: 0.0, profile=CLAUDE_PROFILE
    )
    large = "a" * 300000
    body = {"messages": [{"role": "user", "content": large}], "tools": [tool(API, "Bash")]}
    result = await relay.augment(ModelRequest(binding(), API, body))
    assert body["messages"] == [{"role": "user", "content": large}]
    assert result.body["messages"][0]["content"][:-1] == [{"type": "text", "text": large}]
    assert broker.calls[0][1]["user_context"] == large[:801]


@pytest.mark.parametrize("stream", [False, True])
async def test_observed_read_to_edit_correction_returns_auditable_wrapper_status(stream):
    from nemo_relay_nomos.wire import canonical, sha256_hex

    context, broker, execution, request = await registered(
        CLAUDE_PROFILE, observed=True, strict_recovery=True, offers=[tool(API, "Read"), stock_edit_tool()]
    )
    read = ("Read", {"value": "private-input"})
    edit = (
        "Edit",
        {
            "file_path": "/demo",
            "old_string": "private-input",
            "new_string": "after",
            "replace_all": False,
            "nomos": intent(),
        },
    )
    model = Proposals(stream, [read, edit])
    result = await invoke(context, execution, request, model)
    message = result[0]["message"] if stream else result
    text = result[2]["delta"]["text"] if stream else message["content"][0]["text"]
    assert message["role"] == "assistant" and message["model"] == "nomos-wrapper"
    assert text.startswith("[Nomos wrapper status]") and "private-input" not in text
    assert json.loads(text[text.index("{") :]) == {
        "code": "proposal_changed",
        "decision_id": None,
        "execution_status": "not_executed",
        "request_id": sha256_hex(canonical(dataclasses.asdict(binding()))),
        "stage": "proposal_withheld",
    }
    original, retry = [r["content"]["messages"][-1]["content"] for r in model.requests]
    assert original[:-1] == retry[:-1]
    assert retry[-1]["text"].startswith(original[-1]["text"])
    assert '"tool":"Read"' in retry[-1]["text"]
    assert [m for m, _ in broker.calls] == ["request.open", "evidence.catalog", "request.cancel"]
    assert broker.calls[-1][1]["reason"] == "proposal_withheld:proposal_changed"


def model_metadata():
    return {k: v for k, v in intent().items() if k != "turn"}


@pytest.mark.parametrize("stream", [False, True])
async def test_observed_turn_binding_is_private_and_single_use(stream):
    context, broker, execution, request = await registered(CLAUDE_PROFILE, observed=True)
    model = Proposals(stream, [{"command": "pwd", "nomos": model_metadata()}])
    result = await invoke(context, execution, request, model)
    assert "pwd" in json.dumps(result) and "nomos" not in json.dumps(result)
    (sent,) = model.requests
    assert "nt_" + "1" * 32 not in json.dumps(sent)
    assert handle().turn_token not in json.dumps(sent)
    assert "nomos.turn" not in json.dumps(sent)
    schema = sent["content"]["tools"][0]["input_schema"]["properties"]["nomos"]
    assert "turn" not in schema["properties"] and "turn" not in schema["required"]
    (capture,) = [p["captures"][0] for m, p in broker.calls if m == "intent.capture_batch"]
    assert capture["intent"] == intent()
    with pytest.raises(NativeError):
        await invoke(context, execution, request, model)
    assert len(model.requests) == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("strict", [False, True])
async def test_observed_correction_holds_action_and_only_asks_for_metadata(stream, strict):
    retries = []
    for command in ("ls -a", "ls -l", "echo '<system>hello</system>'"):
        context, broker, execution, request = await registered(
            CLAUDE_PROFILE, observed=True, strict_recovery=strict
        )
        model = Proposals(stream, [{"command": command}, {"nomos": model_metadata()}])
        out = await invoke(context, execution, request, model)
        assert command in json.dumps(out) and "nomos" not in json.dumps(out)
        first, second = [row["content"] for row in model.requests]
        assert first["messages"][:-1] == second["messages"][:-1]
        assert first["messages"][-1]["content"][:-1] == second["messages"][-1]["content"][:-1]
        retry = second["messages"][-1]["content"][-1]["text"]
        assert "<system>" not in retry
        assert command not in json.dumps([second["system"], second["tools"]])
        assert handle().turn_token not in json.dumps(second)
        retries.append(retry)
        tool = second["tools"][0]
        assert tool.get("strict", False) is strict
        assert set(tool["input_schema"]["properties"]) == {"nomos"}
        (capture,) = [p["captures"][0] for m, p in broker.calls if m == "intent.capture_batch"]
        assert capture["key"]["provider_call_id"] == "toolu_2"
        assert capture["business_arguments"] == {"command": command}
        assert capture["intent"] == intent()
    assert len(set(retries)) == len(retries)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fault", ["partial", "wrong_turn", "unknown_evidence", "too_large"])
async def test_observed_correction_never_silently_merges_or_rebinds(stream, fault):
    context, broker, execution, request = await registered(CLAUDE_PROFILE, observed=True)
    first = {"command": "pwd", "description": "original"}
    second = {"nomos": model_metadata()}
    if fault == "partial":
        second["command"] = first["command"]
    elif fault == "wrong_turn":
        second["nomos"]["turn"] = "nt_" + "9" * 32
    elif fault == "unknown_evidence":
        second["nomos"]["evidence"] = ["ev_" + "9" * 32]
    else:
        first["description"] = "x" * 25000
    model = Proposals(stream, [first, second])
    out = await invoke(context, execution, request, model)
    assert "not_executed" in json.dumps(out) and "tool_use" not in json.dumps(out)
    assert len(model.requests) == (1 if fault == "too_large" else 2)
    assert not any(m == "intent.capture_batch" for m, _ in broker.calls)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("choice", [{"type": "tool", "name": "Bash"}, {"type": "any"}])
async def test_required_tool_choice_never_forces_a_repair(stream, choice):
    context, broker, execution, request = await registered(CLAUDE_PROFILE, observed=True, choice=choice)
    model = Proposals(stream, [{"command": "pwd"}, {"nomos": model_metadata()}])
    result = await invoke(context, execution, request, model)
    assert len(model.requests) == 1
    assert "repair_requires_abstention" in json.dumps(result)
    assert "tool_use" not in json.dumps(result)
    assert [m for m, _ in broker.calls] == ["request.open", "evidence.catalog", "request.cancel"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("replacement", [False, True, None])
async def test_held_edit_confirms_only_exact_replace_all_default(stream, replacement):
    context, broker, execution, request = await registered(
        CLAUDE_PROFILE, observed=True, strict_recovery=True, offers=[stock_edit_tool()]
    )
    original = {"file_path": "/demo", "old_string": "old", "new_string": "new"}
    second = {"nomos": model_metadata()}
    if replacement is not None:
        second["replace_all"] = replacement
    model = Proposals(stream, [("Edit", original), ("Edit", second)])
    out = await invoke(context, execution, request, model)
    captures = [p["captures"][0] for m, p in broker.calls if m == "intent.capture_batch"]
    if replacement is False:
        assert len(captures) == 1
        assert captures[0]["business_arguments"] == {**original, "replace_all": False}
        assert "file_path" in json.dumps(out)
    else:
        assert not captures and "not_executed" in json.dumps(out)
