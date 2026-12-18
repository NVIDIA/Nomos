# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Own RPC tests against actual local Unix sockets and adversarial frames."""

import asyncio
import base64
import dataclasses
import json
import struct
from contextlib import asynccontextmanager

import pytest
from native_test_paths import native_test_directory

from nemo_relay_nomos.native_contracts import Activation, NativeError, NativeLimits, NativeObservation
from nemo_relay_nomos.native_rpc import BrokerClient, _encode, _marshal, _record


@asynccontextmanager
async def peer(reply):
    with native_test_directory() as root:
        socket = root / "rpc-test.sock"
        seen = []

        async def handle(reader, writer):
            try:
                size = struct.unpack("!I", await reader.readexactly(4))[0]
                request = json.loads(await reader.readexactly(size))
                seen.append(request)
                await reader.read()
                raw = reply(request)
                if raw is not None:
                    writer.write(raw)
                    await writer.drain()
                else:
                    await asyncio.sleep(0.2)
            finally:
                writer.close()
                await writer.wait_closed()

        tasks = set()

        def connected(reader, writer):
            task = asyncio.create_task(handle(reader, writer))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

        server = await asyncio.start_unix_server(connected, str(socket))
        try:
            yield str(socket), seen
        finally:
            server.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await server.wait_closed()
            socket.unlink(missing_ok=True)


def envelope(request, result=None, error=None):
    return {
        "v": "nomos-native-rpc/v1",
        "id": request["id"],
        "ok": error is None,
        "result": result,
        "error": error,
    }


def client(path, seconds=1.0):
    return BrokerClient(
        path,
        "native",
        b"dummy-rpc-secret",
        Activation("a", "e", "profile", "cooperative"),
        dataclasses.replace(NativeLimits(), rpc_seconds=seconds),
    )


async def test_client_sends_exact_scope_and_auth_and_returns_typed_result():
    async with peer(
        lambda req: _encode(
            envelope(
                req,
                {
                    "binding": {
                        "call": {
                            "request": {
                                "session": {
                                    "activation_id": "a",
                                    "epoch": "e",
                                    "subject": "s",
                                    "native_session_id": "session",
                                    "native_agent_id": "root",
                                },
                                "request_id": "r",
                                "attempt_id": "t",
                                "route_id": "route",
                            },
                            "provider_response_id": "p",
                            "provider_call_id": "c",
                        },
                        "native": None,
                        "claim_id": None,
                    }
                },
                None,
            ),
            NativeLimits(),
        )
    ) as (path, seen):
        result = await client(path).call("native.resolve", {"binding": {}, "native_call_id": "c"})
    assert result["binding"]["call"]["provider_call_id"] == "c"
    assert set(seen[0]) == {"v", "id", "method", "activation", "epoch", "role", "payload", "auth"}
    assert seen[0]["activation"] == "a" and seen[0]["epoch"] == "e"
    assert seen[0]["auth"] == base64.b64encode(b"dummy-rpc-secret").decode()
    assert len(seen[0]["id"]) == 32


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        struct.pack("!I", 0),
        struct.pack("!I", 1048577),
        struct.pack("!I", 2) + b"[]",
        struct.pack("!I", 2) + b"{}",
        struct.pack("!I", 13) + b'{"x":1,"x":2}',
        struct.pack("!I", 9) + b'{"x":NaN}',
    ],
)
async def test_malformed_or_oversized_reply_never_allows(raw):
    async with peer(lambda req: raw) as (path, _):
        with pytest.raises(NativeError) as error:
            await client(path).call("call.claim", {})
        assert error.value.execution_status == "unknown"


@pytest.mark.parametrize("change", ["id", "ok", "extra", "result", "error", "trailing", "permit"])
async def test_protocol_and_authorized_decision_mismatches_deny(change):
    def reply(req):
        response = envelope(
            req,
            {
                "decision": {
                    "status": "authorized",
                    "feedback": {},
                    "permit_id": "permit",
                    "writ_sha256": "01" * 32,
                    "guarantee_level": "cooperative",
                }
            },
        )
        if change == "id":
            response["id"] = "other"
        if change == "ok":
            response["ok"] = 1
        if change == "extra":
            response["extra"] = True
        if change == "result":
            response["result"] = []
        if change == "error":
            response["error"] = {"code": "conflict"}
        if change == "permit":
            response["result"]["decision"]["permit_id"] = None
        raw = _encode(response, NativeLimits())
        return raw + b"x" if change == "trailing" else raw

    async with peer(reply) as (path, _):
        with pytest.raises(NativeError) as error:
            await client(path).call("call.authorize", {})
        assert error.value.execution_status == "unknown"


async def test_timeout_and_lost_reply_are_uncertain():
    async with peer(lambda req: None) as (path, _):
        with pytest.raises(NativeError) as caught:
            await client(path, 0.02).call("call.claim", {})
    assert caught.value.execution_status == "unknown"
    assert "dummy-rpc-secret" not in str(caught.value)


@pytest.mark.parametrize("status", ["unknown", "not_executed"])
async def test_broker_error_remains_refusal(status):
    async with peer(
        lambda req: _encode(
            envelope(
                req,
                error={
                    "code": "already_claimed",
                    "execution_status": status,
                    "message": "Test refusal",
                },
            ),
            NativeLimits(),
        )
    ) as (path, _):
        with pytest.raises(NativeError) as caught:
            await client(path).call("call.claim", {})
    assert caught.value.code == "already_claimed"
    assert caught.value.execution_status == status


@pytest.mark.parametrize("close_mode", ["error", "timeout"])
async def test_cleanup_preserves_lost_claim_outcome(monkeypatch, close_mode):
    from unittest.mock import AsyncMock, Mock

    reader, writer = asyncio.StreamReader(), Mock()
    reader.feed_eof()
    writer.drain = AsyncMock()
    if close_mode == "error":
        writer.wait_closed = AsyncMock(side_effect=ConnectionResetError)
    else:
        writer.wait_closed = asyncio.Event().wait
    monkeypatch.setattr(asyncio, "open_unix_connection", AsyncMock(return_value=(reader, writer)))
    with pytest.raises(NativeError) as error:
        await asyncio.wait_for(client("/unused.sock", 0.02).call("call.claim", {}), 1)
    assert error.value.code == "broker_unavailable" and error.value.execution_status == "unknown"
    writer.transport.abort.assert_called_once()


async def test_frame_budget_counts_authenticated_envelope_and_utf8():
    method, payload = "native.resolve", {"binding": {"subject": "μ"}, "native_call_id": "a"}
    async with peer(
        lambda req: _encode(
            envelope(
                req, error={"code": "refused", "execution_status": "not_executed", "message": "stopped"}
            ),
            NativeLimits(),
        )
    ) as (path, seen):
        native = client(path)
        with pytest.raises(NativeError):
            await native.call(method, payload)
    actual = len(_encode(seen[0], native.limits)) - 4
    assert native.remaining_request_bytes(method, payload) == native.limits.rpc_bytes - actual


@pytest.mark.parametrize("value", [float("nan"), {"bad": object()}, {"x": "\ud800"}, {"x": [0] * 1025}])
def test_encode_rejects_non_json_or_unbounded_values(value):
    with pytest.raises(NativeError):
        _encode({"value": value}, NativeLimits())


def test_observation_codec_preserves_binary_and_rejects_unknown_fields():
    from nemo_relay_nomos.native_contracts import CallKey, NativeKey, RequestBinding, SessionBinding

    session = SessionBinding("a", "e", "s", "native", "root")
    observation = NativeObservation(
        CallKey(RequestBinding(session, "r", "t", "route"), "p", "c"),
        NativeKey(session, "c", "attempt"),
        "claim",
        "event",
        "claude.PostToolUse",
        "success",
        "hook_preview",
        b"\x00\xff",
        False,
        True,
        None,
        "terminal",
        None,
    )
    encoded = _marshal(observation)
    assert encoded["captured_base64"] == "AP8=" and "captured" not in encoded
    assert _record(NativeObservation, encoded) == observation
    with pytest.raises(NativeError):
        _record(NativeObservation, {**encoded, "unknown": True})
    with pytest.raises(NativeError):
        _record(NativeObservation, {**encoded, "captured_base64": "***"})


@pytest.mark.parametrize("value", [True, 10**640, float("inf"), {1: "bad-key"}, list(range(1025))])
def test_invalid_object_values_fail_strict_json(value):
    from nemo_relay_nomos.native_rpc import _json

    with pytest.raises((NativeError, UnicodeError)):
        _json(value if value is not True else {"a": {"b": value}}, depth=33 if value is True else 0)


def test_strict_json_node_budget_and_raw_unicode():
    from nemo_relay_nomos.native_rpc import _decode, _json

    with pytest.raises(NativeError):
        _json({"many": [[0] * 1000] * 11})
    for raw in (b"\xff", b"null", b"1", b"{}{}"):
        with pytest.raises(NativeError):
            _decode(raw, NativeLimits())
    with pytest.raises(NativeError):
        _encode({}, dataclasses.replace(NativeLimits(), rpc_bytes=1))
    with pytest.raises(NativeError):
        _encode([], NativeLimits())


def test_legacy_native_store_limits_use_the_original_replay_reservation():
    from nemo_relay_nomos import native_contracts as c

    limits = c.StoreLimits()
    legacy = _marshal(limits)
    del legacy["langchain_results"]
    assert _record(c.StoreLimits, legacy) == limits
    with pytest.raises(NativeError):
        _record(c.StoreLimits, {**legacy, "langchain_results": "false"})
    with pytest.raises(NativeError):
        _record(c.StoreLimits, {**legacy, "unknown_limit": 1})


def test_record_type_validation_and_result_contracts():
    from nemo_relay_nomos import native_contracts as c
    from nemo_relay_nomos.native_rpc import _result

    assert _record(c.NativeLimits, _marshal(c.NativeLimits())).rpc_bytes == 1048576
    policy = c.RelayPolicy(("toy",), (), ("toy",), True, ("openai_responses",))
    encoded_policy = _marshal(policy)
    assert _record(c.RelayPolicy, encoded_policy) == policy
    del encoded_policy["guarded_tool_names"]
    assert _record(c.RelayPolicy, encoded_policy) == policy
    assert _record(c.RelayPolicy, {**encoded_policy, "guarded_tool_names": ["Bash"]}).guarded_tool_names == (
        "Bash",
    )
    assert (
        _record(
            c.EvidenceEntry,
            {
                "evidence_id": "ev",
                "tool_name": "toy",
                "arguments": {"nested": [1, 1.5, True, None, {"v": "μ"}]},
                "outcome": "success",
                "created_at": 1001,
            },
        ).created_at
        == 1001.0
    )
    assert _result("request.cancel", {"cancelled": True}) == {"cancelled": True}
    assert _result("activation.close", {"closed": True}) == {"closed": True}
    assert _result("evidence.catalog", {"entries": []}) == {"entries": []}
    assert _result("intent.capture_batch", {"receipts": []}) == {"receipts": []}
    for cls, value in (
        (c.NativeLimits, []),
        (c.NativeLimits, {**_marshal(c.NativeLimits()), "rpc_bytes": True}),
        (c.RelayPolicy, {**_marshal(policy), "allowed_apis": ["unknown"]}),
        (c.RelayPolicy, {**_marshal(policy), "guarded_tools": {}}),
    ):
        with pytest.raises(NativeError):
            _record(cls, value)
    for method, value in (
        ("unknown", {}),
        ("request.cancel", {"cancelled": False}),
        ("native.resolve", {"wrong": {}}),
        ("evidence.catalog", {"entries": {}}),
        (
            "result.observe",
            {
                "receipt": {
                    "observation_id": "o",
                    "evidence_id": "ev",
                    "evidence_status": "signed_unaccepted",
                    "captured_sha256": "00" * 32,
                    "citable": True,
                }
            },
        ),
    ):
        with pytest.raises(NativeError):
            _result(method, value)


@pytest.mark.parametrize(
    "path,role,key,limits",
    [
        ("relative", "native", b"key", NativeLimits()),
        ("/" + "x" * 101, "native", b"key", NativeLimits()),
        ("/fixture", "unknown", b"key", NativeLimits()),
        ("/fixture", "native", b"", NativeLimits()),
        ("/fixture", "native", b"key", dataclasses.replace(NativeLimits(), rpc_seconds=16)),
    ],
)
def test_invalid_client_configuration_refuses(path, role, key, limits):
    with pytest.raises(NativeError):
        BrokerClient(path, role, key, None, limits)


async def test_missing_activation_role_method_and_unavailable_socket():
    with pytest.raises(NativeError):
        await BrokerClient("/fixture", "native", b"key", None, NativeLimits()).call("native.resolve", {})
    with pytest.raises(NativeError):
        await client("/fixture").call("activation.open", {})
    with pytest.raises(NativeError) as caught:
        await client("/fixture/no-socket").call("native.resolve", {})
    assert caught.value.execution_status == "not_executed"


@pytest.mark.parametrize(
    "error",
    [
        None,
        {},
        {"code": 1, "execution_status": "unknown", "message": "bad"},
        {"code": "error", "execution_status": "invalid", "message": "bad"},
    ],
)
async def test_malformed_error_is_protocol_refusal(error):
    def reply(req):
        data = envelope(req, error=error)
        data["ok"] = False
        return _encode(data, NativeLimits())

    async with peer(reply) as (path, _):
        with pytest.raises(NativeError) as caught:
            await client(path).call("call.claim", {})
    assert caught.value.code == "invalid_broker_protocol"


@pytest.mark.parametrize("reply_bytes", [511, 512])
async def test_generic_transport_object_at_exact_reply_byte_budget(reply_bytes):
    def reply(req):
        response = envelope(req, {"safe": True, "padding": ""})
        size = len(_encode(response, NativeLimits())) - 4
        response["result"]["padding"] = "x" * (reply_bytes - size)
        raw = _encode(response, NativeLimits())
        assert len(raw) - 4 == reply_bytes
        return raw

    async with peer(reply) as (path, _):
        supervisor = BrokerClient(
            path, "supervisor", b"dummy-probe-key", None, dataclasses.replace(NativeLimits(), rpc_bytes=512)
        )
        result = await supervisor.call("activation.open", {"probe": "toy"})
    assert result["safe"] is True


@pytest.mark.parametrize("system,peercred", [("darwin", True), ("linux", False)])
def test_unsupported_native_hosts_refuse_before_socket_use(monkeypatch, system, peercred):
    from nemo_relay_nomos import native_rpc

    monkeypatch.setattr(native_rpc.sys, "platform", system)
    if not peercred:
        monkeypatch.delattr(native_rpc.socket, "SO_PEERCRED", raising=False)
    with pytest.raises(NativeError, match="Linux SO_PEERCRED"):
        native_rpc.require_native_host()


def test_only_claude_authorization_receives_deliberation_deadline():
    from nemo_relay_nomos.native_contracts import CLAUDE_PROFILE

    limits = NativeLimits.for_profile(CLAUDE_PROFILE)
    assert limits.rpc_timeout("call.authorize") == limits.council_seconds + limits.rpc_seconds
    for method in ("native.resolve", "call.claim", "result.observe"):
        assert limits.rpc_timeout(method) == limits.rpc_seconds
    assert NativeLimits.for_profile("other").rpc_timeout("call.authorize") == NativeLimits().rpc_seconds
    with pytest.raises(NativeError):
        BrokerClient(
            "/unused.sock",
            "native",
            b"fixture",
            Activation("a", "e", CLAUDE_PROFILE, "cooperative"),
            dataclasses.replace(limits, council_seconds=float("inf")),
        )
