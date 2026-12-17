# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exact private worker transport joins from the frozen operator recipe."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import asdict, replace
from itertools import count
from uuid import UUID

import pytest

from nemo_relay_nomos import worker
from nemo_relay_nomos.llm_request import nomos_field
from nemo_relay_nomos.native_contracts import (
    Activation,
    CallKey,
    CapturedCall,
    ExcludedToolOffer,
    NativeError,
    NativeLimits,
    RelayPolicy,
    RequestHandle,
    SessionBinding,
)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class Broker:
    def __init__(self):
        self.calls = []
        self.failure = False

    async def call(self, method, payload):
        self.calls.append((method, deepcopy(payload)))
        if self.failure:
            raise OSError("private transport detail")
        return {"cancelled": True}


def setup_resolver(*, random_id=None, observed=False, **limits):
    clock, broker = Clock(), Broker()
    serial = count(1)
    activation = Activation("activation", "epoch", "native-claude-2.1.318-cooperative-v1", "cooperative")
    session = SessionBinding("activation", "epoch", "subject", "session", "agent")
    policy = RelayPolicy(("toy_append",), ("toy_read",), ("toy_append", "toy_read"), False, ("openai_chat",))
    if observed:
        policy = RelayPolicy(
            ("initial",), (), ("initial",), False, ("anthropic_messages",), observed_tool_inventory=True
        )
    resolver = worker._NativeBindingResolver(
        broker,
        activation=activation,
        session=session,
        route_id="route",
        limits=NativeLimits(**limits),
        policy=policy,
        clock=clock,
        random_id=random_id or (lambda: str(UUID(int=next(serial)))),
    )
    return resolver, clock, broker


def scope(phase, **fields):
    return {
        "phase": phase,
        "scope_stack_id": "opaque-stack",
        "parent_scope_id": None,
        "scopes": [{"scope_id": str(UUID(int=10000)), "scope_type": "session"}],
        **fields,
    }


def original_schemas():
    return [
        {
            "tool_name": "toy_append",
            "guarded": True,
            "definition": {
                "type": "function",
                "function": {
                    "name": "toy_append",
                    "description": "opaque description",
                    "parameters": {
                        "type": "object",
                        "properties": {"value": {"type": "string"}},
                        "required": ["value"],
                        "additionalProperties": False,
                    },
                },
            },
        }
    ]


def augmented_schemas(original, token):
    result = deepcopy(original)
    for item in result:
        params = item["definition"]["function"]["parameters"]
        params.setdefault("properties", {})
        params.setdefault("required", [])
        if item["guarded"]:
            params["properties"]["nomos"] = deepcopy(nomos_field(False, require_turn=True))
            params["properties"]["nomos"]["properties"]["turn"]["const"] = token
            params["required"].append("nomos")
    return result


async def admitted(resolver, number=1):
    original = original_schemas()
    binding = await resolver.resolve(scope("request", original_schemas=original))
    token = "nt_" + f"{number:032x}"
    handle = RequestHandle(binding, token, "11" * 32, "22" * 32, "33" * 32)
    augmented = augmented_schemas(original, token)
    assert (
        await resolver.resolve(
            scope(
                "request_bound",
                request=asdict(handle),
                original_schemas=original,
                augmented_schemas=augmented,
            )
        )
        == binding
    )
    return handle, augmented


async def test_worker_request_and_attempt_ids_are_owned_and_join_is_exact():
    resolver, _, broker = setup_resolver()
    handle, schemas = await admitted(resolver)
    assert handle.binding.request_id != handle.binding.attempt_id
    assert await resolver.resolve(scope("complete", augmented_schemas=schemas)) == handle.binding
    assert await resolver.resolve(scope("finished", request=asdict(handle))) == handle.binding
    assert broker.calls == []
    with pytest.raises(NativeError) as error:
        await resolver.resolve(scope("complete", augmented_schemas=schemas))
    assert error.value.code == "native_binding_replayed"


async def test_worker_equal_schemas_have_distinct_live_bindings():
    resolver, _, _ = setup_resolver()
    first, a = await admitted(resolver, 1)
    second, b = await admitted(resolver, 2)
    assert first.binding != second.binding
    assert await resolver.resolve(scope("stream", augmented_schemas=b)) == second.binding
    assert await resolver.resolve(scope("complete", augmented_schemas=a)) == first.binding


async def test_worker_rejects_preinstalled_nomos_before_opening_or_allocating():
    resolver, _, broker = setup_resolver()
    bad = original_schemas()
    bad[0]["definition"]["function"]["parameters"]["properties"]["nomos"] = nomos_field(
        False, require_turn=True
    )
    with pytest.raises(NativeError):
        await resolver.resolve(scope("request", original_schemas=bad))
    assert broker.calls == []
    handle, _ = await admitted(resolver)
    assert handle.binding.request_id == str(UUID(int=1))


@pytest.mark.parametrize("change", ["business", "opaque", "intent", "required"])
async def test_worker_h1_bound_schema_recomputed_in_full(change):
    resolver, _, broker = setup_resolver()
    original = original_schemas()
    binding = await resolver.resolve(scope("request", original_schemas=original))
    handle = RequestHandle(binding, "nt_" + "1" * 32, "11" * 32, "22" * 32, "33" * 32)
    augmented = augmented_schemas(original, handle.turn_token)
    fn = augmented[0]["definition"]["function"]
    if change == "business":
        fn["parameters"]["properties"]["value"]["type"] = "number"
    elif change == "opaque":
        fn["description"] = "changed"
    elif change == "intent":
        fn["parameters"]["properties"]["nomos"]["additionalProperties"] = True
    else:
        fn["parameters"]["required"] = ["nomos"]
    with pytest.raises(NativeError):
        await resolver.resolve(
            scope(
                "request_bound",
                request=asdict(handle),
                original_schemas=original,
                augmented_schemas=augmented,
            )
        )
    assert broker.calls == []


async def test_worker_changed_h2_schema_cannot_select_or_cancel_another_request():
    resolver, _, broker = setup_resolver()
    handle, schemas = await admitted(resolver)
    changed = deepcopy(schemas)
    changed[0]["definition"]["function"]["description"] = "changed"
    with pytest.raises(NativeError):
        await resolver.resolve(scope("complete", augmented_schemas=changed))
    assert broker.calls == []
    assert await resolver.resolve(scope("complete", augmented_schemas=schemas)) == handle.binding


async def test_worker_foreign_token_never_joins_and_never_cancels():
    resolver, _, broker = setup_resolver()
    _, schemas = await admitted(resolver)
    schemas[0]["definition"]["function"]["parameters"]["properties"]["nomos"]["properties"]["turn"][
        "const"
    ] = "nt_" + "f" * 32
    with pytest.raises(NativeError) as error:
        await resolver.resolve(scope("stream", augmented_schemas=schemas))
    assert error.value.code == "native_binding_unavailable"
    assert broker.calls == []


async def test_worker_h2_admission_is_single_use_under_concurrency():
    resolver, _, _ = setup_resolver()
    _, schemas = await admitted(resolver)
    results = await asyncio.gather(
        resolver.resolve(scope("complete", augmented_schemas=schemas)),
        resolver.resolve(scope("complete", augmented_schemas=schemas)),
        return_exceptions=True,
    )
    assert sum(not isinstance(item, BaseException) for item in results) == 1
    assert sum(isinstance(item, NativeError) for item in results) == 1


async def test_worker_expiry_cancels_exact_broker_handle():
    resolver, clock, broker = setup_resolver(response_seconds=1)
    handle, schemas = await admitted(resolver)
    clock.now = 1.0
    with pytest.raises(NativeError) as error:
        await resolver.resolve(scope("complete", augmented_schemas=schemas))
    assert error.value.code == "native_binding_expired"
    assert broker.calls == [
        ("request.cancel", {"request": asdict(handle), "reason": "native_binding_expired"})
    ]


async def test_worker_cancelled_notification_retires_exact_handle_without_rpc():
    resolver, _, broker = setup_resolver()
    handle, schemas = await admitted(resolver)
    assert await resolver.resolve(scope("cancelled", request=asdict(handle))) == handle.binding
    assert broker.calls == []  # Adapter completed cancellation before this notification.
    with pytest.raises(NativeError):
        await resolver.resolve(scope("complete", augmented_schemas=schemas))


async def test_worker_uncertain_cancellation_poison_is_sticky_and_safe():
    resolver, _, broker = setup_resolver()
    handle, _ = await admitted(resolver)
    broker.failure = True
    with pytest.raises(NativeError) as error:
        await resolver.close()
    assert error.value.code == "native_binding_uncertain"
    assert error.value.execution_status == "unknown"
    assert "private transport detail" not in str(error.value)
    with pytest.raises(NativeError) as second:
        await resolver.resolve(scope("request", original_schemas=original_schemas()))
    assert second.value.code == "native_binding_uncertain"


@pytest.mark.parametrize("mode", ["unknown_phase", "extra", "bad_scope", "empty_guarded"])
async def test_worker_malformed_phases_cannot_mutate_or_call_broker(mode):
    resolver, _, broker = setup_resolver()
    request = scope("request", original_schemas=original_schemas())
    if mode == "unknown_phase":
        request["phase"] = "latest"
    elif mode == "extra":
        request["native_call_id"] = "untrusted"
    elif mode == "bad_scope":
        request["scopes"] = [{"scope_id": True, "scope_type": "session"}]
    else:
        request["original_schemas"] = []
    with pytest.raises(NativeError):
        await resolver.resolve(request)
    assert broker.calls == []
    handle, _ = await admitted(resolver)
    assert handle.binding.request_id == str(UUID(int=1))


async def test_worker_live_capacity_has_no_eviction():
    resolver, _, broker = setup_resolver()
    for _ in range(64):
        await resolver.resolve(scope("request", original_schemas=original_schemas()))
    with pytest.raises(NativeError) as error:
        await resolver.resolve(scope("request", original_schemas=original_schemas()))
    assert error.value.code == "native_binding_capacity"
    assert broker.calls == []


async def test_worker_byte_capacity_is_checked_before_admission():
    resolver, _, broker = setup_resolver(rpc_bytes=100)
    with pytest.raises(NativeError) as error:
        await resolver.resolve(scope("request", original_schemas=original_schemas()))
    assert error.value.code == "native_binding_capacity"
    assert broker.calls == []


async def test_worker_completed_entries_do_not_release_lifetime_admission_fence():
    resolver, _, _ = setup_resolver()
    for i in range(1, 1025):
        handle, schemas = await admitted(resolver, i)
        await resolver.resolve(scope("complete", augmented_schemas=schemas))
        await resolver.resolve(scope("finished", request=asdict(handle)))
    with pytest.raises(NativeError) as error:
        await resolver.resolve(scope("request", original_schemas=original_schemas()))
    assert error.value.code == "native_binding_capacity"


async def test_worker_fresh_resolver_cannot_recover_old_schema_token():
    first, _, _ = setup_resolver()
    _, schemas = await admitted(first)
    second, _, broker = setup_resolver()
    with pytest.raises(NativeError):
        await second.resolve(scope("complete", augmented_schemas=schemas))
    assert broker.calls == []


@pytest.mark.parametrize("bad_clock", [-1, float("nan"), float("inf")])
async def test_worker_invalid_monotonic_clock_poison_refuses_future_work(bad_clock):
    resolver, clock, _ = setup_resolver()
    await admitted(resolver)
    clock.now = bad_clock
    with pytest.raises(NativeError):
        await resolver.resolve(scope("request", original_schemas=original_schemas()))
    clock.now = 2.0
    with pytest.raises(NativeError) as error:
        await resolver.resolve(scope("request", original_schemas=original_schemas()))
    assert error.value.code == "native_binding_uncertain"


@pytest.mark.parametrize("bad", [None, [], True, {"phase": []}, {"phase": "request"}])
async def test_worker_rejects_malformed_top_level_scope_without_rpc(bad):
    resolver, _, broker = setup_resolver()
    with pytest.raises(NativeError):
        await resolver.resolve(bad)
    assert broker.calls == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("scope_stack_id", ""),
        ("scope_stack_id", True),
        ("scope_stack_id", "\ud800"),
        ("scopes", {}),
        ("scopes", [{"scope_id": "id", "scope_type": ""}]),
    ],
)
async def test_worker_scope_primitive_validation_has_no_side_effect(field, value):
    resolver, _, broker = setup_resolver()
    bad = scope("request", original_schemas=original_schemas())
    bad[field] = value
    with pytest.raises(NativeError):
        await resolver.resolve(bad)
    assert broker.calls == []


@pytest.mark.parametrize("value", [float("nan"), float("inf"), object(), (1,), {1: "value"}, 10**641])
async def test_worker_schema_json_rejects_nonfinite_nonwire_or_oversize_integer(value):
    resolver, _, broker = setup_resolver()
    original = original_schemas()
    original[0]["definition"]["opaque"] = value
    with pytest.raises(NativeError):
        await resolver.resolve(scope("request", original_schemas=original))
    assert broker.calls == []


async def test_worker_excessive_schema_nesting_refuses_without_recursion_escape():
    resolver, _, broker = setup_resolver()
    original = original_schemas()
    value = {}
    for _ in range(70):
        value = {"nested": value}
    original[0]["definition"]["opaque"] = value
    with pytest.raises(NativeError):
        await resolver.resolve(scope("request", original_schemas=original))
    assert broker.calls == []


@pytest.mark.parametrize(
    "change",
    [
        "row_extra",
        "guard_bool",
        "name",
        "definition",
        "type",
        "properties",
        "required",
        "duplicate_required",
        "required_type",
        "duplicate_name",
    ],
)
async def test_worker_tool_schema_contract_errors_deny_before_id_allocation(change):
    resolver, _, broker = setup_resolver()
    original = original_schemas()
    row = original[0]
    params = row["definition"]["function"]["parameters"]
    if change == "row_extra":
        row["extra"] = True
    elif change == "guard_bool":
        row["guarded"] = 1
    elif change == "name":
        row["tool_name"] = "unknown"
    elif change == "definition":
        row["definition"] = []
    elif change == "type":
        row["definition"]["type"] = "hosted"
    elif change == "properties":
        params["properties"] = []
    elif change == "required":
        params["required"] = True
    elif change == "duplicate_required":
        params["required"] = ["value", "value"]
    elif change == "required_type":
        params["required"] = [1]
    else:
        original.append(deepcopy(row))
    with pytest.raises(NativeError):
        await resolver.resolve(scope("request", original_schemas=original))
    assert broker.calls == []
    handle, _ = await admitted(resolver)
    assert handle.binding.request_id == str(UUID(int=1))


@pytest.mark.parametrize(
    "change",
    [
        "activation",
        "session",
        "limit_type",
        "limit_high",
        "limit_nan",
        "duplicate_tools",
        "overlap",
        "unknown_api",
        "evidence_type",
    ],
)
def test_worker_constructor_refuses_invalid_frozen_policy_or_authority(change):
    activation = Activation("activation", "epoch", "native-claude-2.1.318-cooperative-v1", "cooperative")
    session = SessionBinding("activation", "epoch", "subject", "session", "agent")
    limits = NativeLimits()
    policy = RelayPolicy(("toy_append",), (), ("toy_append",), False, ("openai_chat",))
    if change == "activation":
        activation = Activation("activation", "epoch", activation.profile, "enforced")
    elif change == "session":
        session = SessionBinding("foreign", "epoch", "subject", "session", "agent")
    elif change == "limit_type":
        limits = NativeLimits(rpc_bytes=True)
    elif change == "limit_high":
        limits = NativeLimits(rpc_bytes=1048577)
    elif change == "limit_nan":
        limits = NativeLimits(response_seconds=float("nan"))
    elif change == "duplicate_tools":
        policy = RelayPolicy(("toy_append", "toy_append"), (), ("toy_append",), False, ("openai_chat",))
    elif change == "overlap":
        policy = RelayPolicy(("toy_append",), ("toy_append",), ("toy_append",), False, ("openai_chat",))
    elif change == "unknown_api":
        policy = RelayPolicy(("toy_append",), (), ("toy_append",), False, ("hosted",))
    else:
        policy = RelayPolicy(("toy_append",), (), ("toy_append",), 1, ("openai_chat",))
    broker = Broker()
    with pytest.raises(NativeError):
        worker._NativeBindingResolver(
            broker,
            activation=activation,
            session=session,
            route_id="route",
            limits=limits,
            policy=policy,
            clock=Clock(),
            random_id=lambda: str(UUID(int=1)),
        )
    assert broker.calls == []


@pytest.mark.parametrize(
    "change", ["extra", "token", "digest", "session", "route", "empty_id", "missing_session"]
)
async def test_worker_handle_shape_or_owner_mismatch_cannot_cancel_live_request(change):
    resolver, _, broker = setup_resolver()
    handle, schemas = await admitted(resolver)
    bad = asdict(handle)
    if change == "extra":
        bad["extra"] = True
    elif change == "token":
        bad["turn_token"] = "foreign-token"
    elif change == "digest":
        bad["schemas_sha256"] = "bad"
    elif change == "session":
        bad["binding"]["session"]["epoch"] = "foreign"
    elif change == "route":
        bad["binding"]["route_id"] = "foreign"
    elif change == "empty_id":
        bad["binding"]["request_id"] = ""
    else:
        del bad["binding"]["session"]["subject"]
    with pytest.raises(NativeError):
        await resolver.resolve(scope("cancelled", request=bad))
    assert broker.calls == []
    assert await resolver.resolve(scope("complete", augmented_schemas=schemas)) == handle.binding


async def test_worker_unknown_handle_cannot_finish_executing_entry():
    resolver, _, broker = setup_resolver()
    handle, schemas = await admitted(resolver)
    assert await resolver.resolve(scope("complete", augmented_schemas=schemas)) == handle.binding
    bad = asdict(handle)
    bad["binding"]["request_id"] = str(UUID(int=9000))
    with pytest.raises(NativeError) as error:
        await resolver.resolve(scope("finished", request=bad))
    assert error.value.code == "native_binding_unavailable"
    assert await resolver.resolve(scope("finished", request=asdict(handle))) == handle.binding
    assert broker.calls == []


async def test_worker_completion_requires_prior_h2_admission():
    resolver, _, broker = setup_resolver()
    handle, schemas = await admitted(resolver)
    with pytest.raises(NativeError):
        await resolver.resolve(scope("finished", request=asdict(handle)))
    assert broker.calls == []
    await resolver.resolve(scope("complete", augmented_schemas=schemas))
    await resolver.resolve(scope("finished", request=asdict(handle)))
    with pytest.raises(NativeError):
        await resolver.resolve(scope("finished", request=asdict(handle)))


@pytest.mark.parametrize("value", ["", "not-a-uuid", str(UUID(int=1))])
async def test_worker_invalid_or_repeated_trusted_random_ids_deny_before_broker(value):
    resolver, _, broker = setup_resolver(random_id=lambda: value)
    with pytest.raises(NativeError):
        await resolver.resolve(scope("request", original_schemas=original_schemas()))
    assert broker.calls == []


async def test_worker_random_failure_never_exposes_generator_details():
    def broken():
        raise OSError("private entropy detail")

    resolver, _, broker = setup_resolver(random_id=broken)
    with pytest.raises(NativeError) as error:
        await resolver.resolve(scope("request", original_schemas=original_schemas()))
    assert "private entropy detail" not in str(error.value)
    assert broker.calls == []


@pytest.mark.parametrize("api", ["openai_responses", "anthropic_messages"])
async def test_worker_schema_join_is_independent_of_canonical_provider_tool_form(api):
    resolver, _, _ = setup_resolver()
    original = original_schemas()
    fn = original[0]["definition"]["function"]
    if api == "openai_responses":
        definition = {
            "type": "function",
            "name": fn["name"],
            "description": fn["description"],
            "parameters": fn["parameters"],
        }
        key = "parameters"
    else:
        definition = {"name": fn["name"], "description": fn["description"], "input_schema": fn["parameters"]}
        key = "input_schema"
    original[0]["definition"] = definition
    binding = await resolver.resolve(scope("request", original_schemas=original))
    handle = RequestHandle(binding, "nt_" + "a" * 32, "11" * 32, "22" * 32, "33" * 32)
    augmented = deepcopy(original)
    params = augmented[0]["definition"][key]
    params["properties"]["nomos"] = deepcopy(nomos_field(False, require_turn=True))
    params["properties"]["nomos"]["properties"]["turn"]["const"] = handle.turn_token
    params["required"].append("nomos")
    await resolver.resolve(
        scope("request_bound", request=asdict(handle), original_schemas=original, augmented_schemas=augmented)
    )
    assert await resolver.resolve(scope("complete", augmented_schemas=augmented)) == binding


@pytest.mark.parametrize(
    "ack", [None, {}, {"cancelled": False}, {"cancelled": 1}, {"cancelled": True, "extra": 1}]
)
async def test_worker_malformed_cancel_ack_poison_is_sticky(ack):
    resolver, _, broker = setup_resolver()
    handle, _ = await admitted(resolver)

    async def bad_ack(method, payload):
        return ack

    broker.call = bad_ack
    with pytest.raises(NativeError) as error:
        await resolver.close()
    assert error.value.code == "native_binding_uncertain"
    with pytest.raises(NativeError) as error:
        await resolver.resolve({})
    assert error.value.code == "native_binding_uncertain"


async def test_worker_cancelled_rpc_poison_is_sticky():
    resolver, _, broker = setup_resolver()
    handle, _ = await admitted(resolver)

    async def cancelled(method, payload):
        raise asyncio.CancelledError()

    broker.call = cancelled
    with pytest.raises(NativeError) as error:
        await resolver.close()
    assert error.value.execution_status == "unknown"


async def test_worker_unbound_expiry_releases_live_bytes_but_keeps_id_fence():
    resolver, clock, broker = setup_resolver(response_seconds=1)
    for _ in range(64):
        await resolver.resolve(scope("request", original_schemas=original_schemas()))
    clock.now = 1.0
    binding = await resolver.resolve(scope("request", original_schemas=original_schemas()))
    assert binding.request_id == str(UUID(int=129))
    assert broker.calls == []


async def test_worker_token_collision_does_not_replace_first_request():
    resolver, _, broker = setup_resolver()
    first, schemas = await admitted(resolver)
    original = original_schemas()
    binding = await resolver.resolve(scope("request", original_schemas=original))
    collision = RequestHandle(binding, first.turn_token, "11" * 32, "22" * 32, "33" * 32)
    with pytest.raises(NativeError) as error:
        await resolver.resolve(
            scope(
                "request_bound",
                request=asdict(collision),
                original_schemas=original,
                augmented_schemas=augmented_schemas(original, first.turn_token),
            )
        )
    assert error.value.code == "native_binding_replayed"
    assert broker.calls == []
    assert await resolver.resolve(scope("complete", augmented_schemas=schemas)) == first.binding


async def test_worker_entrypoint_always_closes_plugin(monkeypatch):
    calls = []

    class Plugin:
        def __init__(self, **kwargs):
            calls.append("constructed")

        def close(self):
            calls.append("closed")

    async def serve(plugin):
        calls.append("served")

    monkeypatch.setattr(worker, "NomosPlugin", Plugin)
    monkeypatch.setattr(worker, "serve_plugin", serve)
    await worker.main()
    assert calls == ["constructed", "served", "closed"]


async def test_worker_entrypoint_restores_windows_signal_on_failure(monkeypatch):
    calls = []

    class Plugin:
        def __init__(self, **kwargs):
            pass

        def close(self):
            calls.append("closed")

    async def serve(plugin):
        raise RuntimeError("service stopped")

    def signal_handler(kind, handler):
        calls.append(handler)
        return "previous"

    monkeypatch.setattr(worker, "NomosPlugin", Plugin)
    monkeypatch.setattr(worker, "serve_plugin", serve)
    monkeypatch.setattr(worker.sys, "platform", "win32")
    monkeypatch.setattr(worker.signal, "signal", signal_handler)
    with pytest.raises(RuntimeError, match="service stopped"):
        await worker.main()
    assert calls == [worker.signal.SIG_IGN, "closed", "previous"]


async def test_worker_h1_bound_byte_overflow_cancels_known_request():
    resolver, _, broker = setup_resolver(rpc_bytes=600)
    original = original_schemas()
    binding = await resolver.resolve(scope("request", original_schemas=original))
    handle = RequestHandle(binding, "nt_" + "a" * 32, "11" * 32, "22" * 32, "33" * 32)
    with pytest.raises(NativeError) as error:
        await resolver.resolve(
            scope(
                "request_bound",
                request=asdict(handle),
                original_schemas=original,
                augmented_schemas=augmented_schemas(original, handle.turn_token),
            )
        )
    assert error.value.code == "native_binding_capacity"
    assert broker.calls == [
        ("request.cancel", {"request": asdict(handle), "reason": "native_binding_invalid"})
    ]


@pytest.mark.parametrize("change", ["missing", "nonstring", "invalid"])
async def test_worker_h2_requires_real_guarded_schema_const(change):
    resolver, _, broker = setup_resolver()
    _, schemas = await admitted(resolver)
    turn = schemas[0]["definition"]["function"]["parameters"]["properties"]["nomos"]["properties"]["turn"]
    if change == "missing":
        del turn["const"]
    elif change == "nonstring":
        turn["const"] = 1
    else:
        turn["const"] = "invalid"
    with pytest.raises(NativeError):
        await resolver.resolve(scope("complete", augmented_schemas=schemas))
    assert broker.calls == []


@pytest.fixture
def operator_files():
    import json
    import socket

    from native_test_paths import native_test_directory
    from support import base_config

    from nemo_relay_nomos.settings import Settings

    with native_test_directory() as root:

        def write(name, value):
            path = root / name
            path.write_text(value if isinstance(value, str) else json.dumps(value))
            path.chmod(0o600)
            return {"file": str(path)}

        broker = socket.socket(socket.AF_UNIX)
        endpoint = root / "b.sock"
        broker.bind(str(endpoint))
        endpoint.chmod(0o600)
        resolver, _, _ = setup_resolver()
        activation, session = resolver._activation, resolver._session
        credential = write("credential", "test-relay-capability\n")
        client = write(
            "client.json",
            {"schema_version": 1, "socket_path": str(endpoint), "role": "relay", "credential": credential},
        )
        evidence = write(
            "binding.json",
            {
                "schema_version": 1,
                "kind": "native-binding-evidence",
                "mode": "h1-token-v1",
                "sdk_version": "1.0.0",
                **{
                    key: "11" * 32
                    for key in (
                        "sdk_artifact_sha256",
                        "gateway_artifact_sha256",
                        "configuration_sha256",
                        "complete_canary_sha256",
                        "stream_canary_sha256",
                        "adverse_canary_sha256",
                        "security_acceptance_sha256",
                    )
                },
            },
        )
        record = {
            "schema_version": 1,
            "kind": "native-relay-activation",
            "activation": asdict(activation),
            "session": asdict(session),
            "route_id": "route",
            "config_sha256": "22" * 32,
            "tool_bindings": [
                {
                    "provider_name": name,
                    "native_name": name,
                    "schema_sha256": "33" * 32,
                    "argument_projection": "identity",
                    "context": {
                        "cwd": str(root),
                        "shell_argv": [],
                        "environment_policy_sha256": "44" * 32,
                        "pty": False,
                        "stdin_mode": "none",
                        "background": False,
                        "schema_sha256": "33" * 32,
                        "policy_sha256": "55" * 32,
                    },
                }
                for name in ("toy_append", "toy_read")
            ],
            "relay_policy": {
                key: list(value) if isinstance(value, tuple) else value
                for key, value in asdict(resolver._policy).items()
            },
            "broker_client_file": client,
            "registration_file": {"file": str(root / "registration.json")},
            "readiness_file": {"file": str(root / "ready.json")},
            "binding_mode": "h1-token-v1",
            "binding_evidence_file": evidence,
        }
        manifest = write("activation.json", record)
        config = base_config(
            connection={"agent_id": "agent", "council_id": "council"},
            tool_call={"subject": "subject"},
            guard={"include": ["toy_append"]},
            native={
                "enabled": True,
                "profile": activation.profile,
                "acknowledge_cooperative_limits": True,
                "broker_socket": str(endpoint),
                "broker_auth": credential,
                "activation_manifest": manifest,
                "supported_tools": ["toy_append", "toy_read"],
            },
        )
        config.pop("signing_key")

        def settings():
            write("activation.json", record)
            return Settings.from_config(config)

        try:
            yield root, record, config, settings, write
        finally:
            broker.close()


@pytest.mark.parametrize("harness", [None, "codex", "claude"])
def test_worker_composes_actual_rpc_adapter_and_writes_only_registration(operator_files, harness):
    import json

    from nemo_relay_nomos.native_contracts import RegistrationManifest
    from nemo_relay_nomos.native_relay import NativeRelayAdapter
    from nemo_relay_nomos.native_rpc import BrokerClient

    root, record, config, settings, _ = operator_files
    if harness:
        native = config.pop("native")
        config["harnesses"] = {
            "active": harness,
            harness: {
                key: native[key]
                for key in ("broker_socket", "broker_auth", "activation_manifest", "supported_tools")
            }
            | {"mode": "cooperative"},
        }
        if harness == "codex":
            record["activation"]["profile"] = "native-codex-0.166-cooperative-v1"
    factory = worker._NativeWorkerFactory()
    parsed = settings()
    adapter = factory.create(parsed)
    assert isinstance(adapter, NativeRelayAdapter)
    assert isinstance(adapter.broker, worker._NativeCancellationBroker)
    assert adapter.broker is factory._broker is factory._resolver._broker
    assert isinstance(adapter.broker._broker, BrokerClient)
    assert adapter.broker._broker.role == "relay"
    expected = NativeLimits.for_profile(record["activation"]["profile"])
    assert adapter.limits == adapter.bindings._limits == expected
    assert adapter.limits.response_seconds == (30 if harness == "codex" else 120)
    assert adapter.limits.council_seconds == (10 if harness == "codex" else 120)
    assert not (root / "registration.json").exists()
    assert not (root / "ready.json").exists()
    manifest = RegistrationManifest(
        ("native-intent-h1", "native-intent-h2", "native-intent-stream-h2"),
        ("llm.request", "llm.execute", "llm.stream.execute"),
        "1.0.0",
        True,
    )
    factory.registered(parsed, manifest)
    result = json.loads((root / "registration.json").read_text())
    assert result["activation_id"] == record["activation"]["activation_id"]
    assert result["registration"]["capture_registered"] is True
    assert (root / "registration.json").stat().st_mode & 0o777 == 0o600
    assert "test-relay-capability" not in json.dumps(result)
    assert not (root / "ready.json").exists()
    with pytest.raises(NativeError):
        worker._NativeWorkerFactory().create(parsed)


@pytest.mark.parametrize(
    "change",
    [
        "mode",
        "epoch",
        "profile",
        "subject",
        "tools",
        "guard",
        "role",
        "credential",
        "socket",
        "evidence",
        "schema",
        "duplicate",
    ],
)
def test_worker_refuses_mismatched_operator_records_before_registration(operator_files, change):
    import json

    root, record, config, settings, write = operator_files
    if change == "mode":
        record["binding_mode"] = "unavailable"
    elif change == "epoch":
        record["session"]["epoch"] = "foreign"
    elif change == "profile":
        record["activation"]["profile"] = "unknown"
    elif change == "subject":
        record["session"]["subject"] = "foreign"
    elif change == "tools":
        record["tool_bindings"].pop()
    elif change == "guard":
        config["guard"]["include"] = ["toy_read"]
    elif change in ("role", "credential", "socket"):
        path = root / "client.json"
        data = json.loads(path.read_text())
        if change == "role":
            data["role"] = "native"
        elif change == "credential":
            data["credential"] = write("other-credential", (root / "credential").read_text())
        else:
            data["socket_path"] = str(root / "foreign.sock")
        write("client.json", data)
    elif change == "evidence":
        data = json.loads((root / "binding.json").read_text())
        data["security_acceptance_sha256"] = "not-a-digest"
        write("binding.json", data)
    elif change == "schema":
        record["schema_version"] = True
    elif change == "duplicate":
        record["tool_bindings"].append(record["tool_bindings"][0])
    with pytest.raises(NativeError):
        worker._NativeWorkerFactory().create(settings())
    assert not (root / "registration.json").exists()
    assert not (root / "ready.json").exists()


async def test_worker_shutdown_cancels_owned_live_request_and_fences_resolver():
    resolver, _, broker = setup_resolver()
    handle, _ = await admitted(resolver)
    await resolver.close()
    assert broker.calls == [
        ("request.cancel", {"request": asdict(handle), "reason": "native_worker_stopped"})
    ]
    with pytest.raises(NativeError):
        await resolver.resolve(scope("request", original_schemas=original_schemas()))


@pytest.mark.parametrize(
    "bad",
    [
        '{"schema_version":1,"kind":"test","kind":"test"}',
        '{"schema_version":true,"kind":"test"}',
        '{"schema_version":1,"kind":"foreign"}',
        '{"schema_version":1,"kind":"test","secret":"private"}',
        '{"schema_version":1,"kind":"test","x":NaN}',
        "[1]",
        '"text"',
        "not json",
        " " * 65537,
        '{"schema_version":' + "1" * 641 + ',"kind":"test"}',
    ],
)
def test_worker_operator_json_is_strict_bounded_and_safe(bad):
    with pytest.raises(NativeError) as error:
        worker._worker_record(bad, ("schema_version", "kind"), "test")
    assert "private" not in str(error.value)


@pytest.mark.parametrize(
    "case", ["relative", "dot", "missing", "mode", "blank", "symlink", "parent_mode", "socket", "directory"]
)
def test_worker_protected_reference_refuses_unsafe_file_state(operator_files, case):
    root, _, _, _, write = operator_files
    reference = write("input", "test-secret")
    path = root / "input"
    if case == "relative":
        reference = {"file": "relative"}
    elif case == "dot":
        reference = {"file": str(root) + "/../input"}
    elif case == "missing":
        path.unlink()
    elif case == "mode":
        path.chmod(0o644)
    elif case == "blank":
        path.write_text("\n")
    elif case == "symlink":
        path.unlink()
        path.symlink_to(root / "credential")
    elif case == "parent_mode":
        root.chmod(0o755)
    elif case == "socket":
        reference = {"file": str(root / "b.sock")}
    elif case == "directory":
        reference = {"file": str(root)}
    try:
        with pytest.raises(NativeError) as error:
            worker._worker_text(reference)
        assert "test-secret" not in str(error.value)
    finally:
        root.chmod(0o700)


@pytest.mark.parametrize(
    "case",
    [
        "manifest_changed",
        "socket_mode",
        "socket_gone",
        "output_alias",
        "evidence_mode",
        "sdk",
        "sdk_missing",
        "empty_bindings",
        "bad_context",
        "bad_policy",
    ],
)
def test_worker_more_startup_refusals(operator_files, monkeypatch, case):
    import json

    root, record, _, settings, write = operator_files
    parsed = settings()
    if case == "manifest_changed":
        write("activation.json", {"changed": True})
    elif case == "socket_mode":
        (root / "b.sock").chmod(0o666)
    elif case == "socket_gone":
        (root / "b.sock").unlink()
    elif case == "output_alias":
        record["registration_file"] = record["broker_client_file"]
    elif case == "evidence_mode":
        value = json.loads((root / "binding.json").read_text())
        value["mode"] = "unsupported"
        write("binding.json", value)
    elif case == "sdk":
        monkeypatch.setattr(worker.importlib.metadata, "version", lambda _: "0.10.0")
    elif case == "sdk_missing":

        def absent(_):
            raise worker.importlib.metadata.PackageNotFoundError()

        monkeypatch.setattr(worker.importlib.metadata, "version", absent)
    elif case == "empty_bindings":
        record["tool_bindings"] = []
    elif case == "bad_context":
        record["tool_bindings"][0]["context"]["pty"] = True
    elif case == "bad_policy":
        record["relay_policy"]["evidence_enabled"] = 1
    if case not in ("manifest_changed", "socket_mode", "socket_gone", "sdk", "sdk_missing", "evidence_mode"):
        parsed = settings()
    with pytest.raises(NativeError):
        worker._NativeWorkerFactory().create(parsed)
    assert not (root / "registration.json").exists()


@pytest.mark.parametrize("failure", [1, 2, 3, 4, 5, None])
async def test_worker_plugin_callback_follows_all_sdk_registrations(operator_files, failure):
    from nemo_relay_nomos.plugin import NomosPlugin

    root, _, config, _, _ = operator_files
    factory = worker._NativeWorkerFactory()
    calls = []

    class Context:
        def register(self, *args, **kwargs):
            calls.append(args[0])
            if len(calls) == failure:
                raise RuntimeError("registration refused")

        register_llm_request_intercept = register
        register_llm_execution_intercept = register
        register_llm_stream_execution_intercept = register
        register_tool_execution_intercept = register
        register_scope_sanitize_end_guardrail = register

    plugin = NomosPlugin(
        native_adapter_factory=factory.create, native_registration_callback=factory.registered
    )
    try:
        if failure:
            with pytest.raises(RuntimeError, match="registration refused"):
                plugin.register(Context(), config)
            assert not (root / "registration.json").exists()
        else:
            plugin.register(Context(), config)
            assert calls == [
                "native-intent-h1",
                "native-intent-h2",
                "native-intent-stream-h2",
                "authorize-execution",
                "export-annotation",
            ]
            assert (root / "registration.json").exists()
        assert plugin.store is None and plugin.signer is None
        assert not (root / "ready.json").exists()
    finally:
        await factory.close()
        plugin.close()


def test_worker_registration_failure_never_leaves_partial_record(operator_files, monkeypatch):
    from nemo_relay_nomos.native_contracts import RegistrationManifest

    root, _, _, settings, _ = operator_files
    factory = worker._NativeWorkerFactory()
    parsed = settings()
    factory.create(parsed)
    with pytest.raises(NativeError):
        factory.create(parsed)
    good = RegistrationManifest(
        ("native-intent-h1", "native-intent-h2", "native-intent-stream-h2"),
        ("llm.request", "llm.execute", "llm.stream.execute"),
        "1.0.0",
        True,
    )
    with pytest.raises(NativeError):
        factory.registered(parsed, None)

    def fail_replace(*_):
        raise OSError("private filesystem details")

    monkeypatch.setattr(worker.os, "replace", fail_replace)
    with pytest.raises(NativeError) as error:
        factory.registered(parsed, good)
    assert "private" not in str(error.value)
    assert not (root / "registration.json").exists()
    assert not list(root.glob(".native-registration-*"))


async def test_cancelled_phase_retires_after_adapter_ack_without_second_rpc():
    resolver, _, broker = setup_resolver()
    handle, _ = await admitted(resolver)
    await broker.call("request.cancel", {"request": asdict(handle), "reason": "stream_refused"})
    await resolver.resolve(scope("cancelled", request=asdict(handle)))
    assert len(broker.calls) == 1, "adapter ACK followed by registry retirement must not cancel twice"
    with pytest.raises(NativeError, match="refused"):
        await resolver.resolve(
            scope("complete", augmented_schemas=augmented_schemas(original_schemas(), handle.turn_token))
        )


async def test_exact_handle_cancel_coalesces_adapter_expiry_and_stop():
    resolver, clock, upstream = setup_resolver()
    handle, schemas = await admitted(resolver)
    broker = worker._NativeCancellationBroker(upstream)
    resolver._broker = broker
    await resolver.resolve(scope("complete", augmented_schemas=schemas))
    await broker.call("request.cancel", {"request": asdict(handle), "reason": "stream_refused"})
    clock.now = 31
    with pytest.raises(NativeError) as expired:
        await resolver.resolve(scope("complete", augmented_schemas=schemas))
    assert expired.value.code == "native_binding_expired"
    await resolver.close()
    await broker.close()
    assert len(upstream.calls) == 1, "expiry/stop must reuse the exact already-acknowledged cancellation"


@asynccontextmanager
async def worker_race(broker, release):
    """Bound progress and always release the fake transport and drain its callers."""
    tasks = []

    def start(awaitable):
        task = asyncio.create_task(awaitable)
        tasks.append(task)
        return task

    try:
        async with asyncio.timeout(5):
            yield start
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        async with asyncio.timeout(5):
            await asyncio.gather(*tasks, return_exceptions=True)
            await broker.close()


async def test_cancel_coordinator_serializes_same_handle_and_preserves_distinct_handles():
    resolver, _, upstream = setup_resolver()
    first, _ = await admitted(resolver)
    second, _ = await admitted(resolver, 2)
    entered, release = asyncio.Event(), asyncio.Event()
    original = upstream.call

    async def held(method, payload):
        entered.set()
        await release.wait()
        return await original(method, payload)

    upstream.call = held
    broker = worker._NativeCancellationBroker(upstream)
    async with worker_race(broker, release) as start:
        one = start(broker.call("request.cancel", {"request": asdict(first), "reason": "response_refused"}))
        await entered.wait()
        two = start(
            broker.call("request.cancel", {"request": asdict(first), "reason": "native_worker_stopped"})
        )
        three = start(
            broker.call("request.cancel", {"request": asdict(second), "reason": "native_binding_expired"})
        )
        await asyncio.sleep(0)
        release.set()
        replies = await asyncio.gather(one, two, three)
        assert replies == [{"cancelled": True}] * 3
        assert len(upstream.calls) == 2
        assert {call[1]["request"]["binding"]["request_id"] for call in upstream.calls} == {
            first.binding.request_id,
            second.binding.request_id,
        }
        replies[0]["cancelled"] = False
        assert await broker.call(
            "request.cancel", {"request": asdict(first), "reason": "execution_failed"}
        ) == {"cancelled": True}
        assert len(upstream.calls) == 2
        await broker.close()


async def test_cancelled_waiter_cannot_retry_inflight_actual_rpc_and_close_drains():
    resolver, _, upstream = setup_resolver()
    handle, _ = await admitted(resolver)
    entered, release = asyncio.Event(), asyncio.Event()

    async def held(method, payload):
        upstream.calls.append(("entered", deepcopy(payload)))
        entered.set()
        await release.wait()
        return {"cancelled": True}

    upstream.call = held
    broker = worker._NativeCancellationBroker(upstream)
    async with worker_race(broker, release) as start:
        waiting = start(
            broker.call("request.cancel", {"request": asdict(handle), "reason": "response_refused"})
        )
        await entered.wait()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        closing = start(broker.close())
        await asyncio.sleep(0)
        assert not closing.done(), "worker stop must drain the already-started cancellation"
        release.set()
        await closing
        assert len(upstream.calls) == 1
        assert await broker.call(
            "request.cancel", {"request": asdict(handle), "reason": "native_worker_stopped"}
        ) == {"cancelled": True}
        with pytest.raises(NativeError):
            await broker.call("request.open", {})


@pytest.mark.parametrize(
    "reply",
    [
        None,
        {},
        {"cancelled": False},
        {"cancelled": 1},
        {"cancelled": True, "extra": True},
        OSError("private transport"),
    ],
)
async def test_uncertain_cancel_never_retries_and_never_exposes_transport_details(reply):
    resolver, _, upstream = setup_resolver()
    handle, _ = await admitted(resolver)

    async def fail(method, payload):
        upstream.calls.append((method, deepcopy(payload)))
        if isinstance(reply, Exception):
            raise reply
        return reply

    upstream.call = fail
    broker = worker._NativeCancellationBroker(upstream)
    for reason in ("response_refused", "native_worker_stopped"):
        with pytest.raises(NativeError) as error:
            await broker.call("request.cancel", {"request": asdict(handle), "reason": reason})
        assert error.value.execution_status == "unknown"
        assert "private" not in str(error.value)
    await broker.close()
    assert len(upstream.calls) == 1


async def test_cancel_coordinator_bounds_lifetime_handles_and_denies_malformed_input():
    resolver, _, upstream = setup_resolver()
    handle, _ = await admitted(resolver)
    broker = worker._NativeCancellationBroker(upstream)
    bad = asdict(handle)
    bad["turn_token"] = "invalid"
    with pytest.raises(NativeError):
        await broker.call("request.cancel", {"request": bad, "reason": "response_refused"})
    assert upstream.calls == []
    for number in range(1024):
        record = asdict(handle)
        record["binding"]["request_id"] = str(UUID(int=number + 20000))
        await broker.call("request.cancel", {"request": record, "reason": "response_refused"})
    with pytest.raises(NativeError) as capacity:
        await broker.call("request.cancel", {"request": asdict(handle), "reason": "response_refused"})
    assert capacity.value.code == "native_binding_capacity"
    assert len(upstream.calls) == 1024
    await broker.close()


async def test_cancel_coordinator_rejects_changed_handle_for_same_binding():
    resolver, _, upstream = setup_resolver()
    handle, _ = await admitted(resolver)
    broker = worker._NativeCancellationBroker(upstream)
    await broker.call("request.cancel", {"request": asdict(handle), "reason": "response_refused"})
    changed = asdict(handle)
    changed["turn_token"] = "nt_" + "ff" * 16
    with pytest.raises(NativeError):
        await broker.call("request.cancel", {"request": changed, "reason": "native_worker_stopped"})
    assert len(upstream.calls) == 1
    await broker.close()


@pytest.mark.parametrize("cancel_waiter", [False, True])
async def test_late_open_reply_is_cleanup_only_on_stop(cancel_waiter):
    resolver, _, upstream = setup_resolver()
    handle, _ = await admitted(resolver)
    entered, release = asyncio.Event(), asyncio.Event()

    async def held(method, payload):
        upstream.calls.append((method, deepcopy(payload)))
        if method == "request.open":
            entered.set()
            await release.wait()
            return {"request": asdict(handle)}
        return {"cancelled": True}

    upstream.call = held
    broker = worker._NativeCancellationBroker(upstream)
    async with worker_race(broker, release) as start:
        opening = start(broker.call("request.open", {"binding": asdict(handle.binding)}))
        await entered.wait()
        if cancel_waiter:
            opening.cancel()
            with pytest.raises(asyncio.CancelledError):
                await opening
        closing = start(broker.close())
        await asyncio.sleep(0)
        assert not closing.done()
        release.set()
        if not cancel_waiter:
            with pytest.raises(NativeError) as refused:
                await opening
            assert refused.value.code == "native_binding_uncertain"
        await closing
        assert [m for m, _ in upstream.calls] == ["request.open", "request.cancel"]
        assert upstream.calls[1][1]["request"] == asdict(handle)
        with pytest.raises(NativeError):
            await broker.call("intent.capture_batch", {"captures": []})


@pytest.mark.parametrize("terminal", ["expiry", "stop"])
async def test_late_request_bound_after_retirement_cancels_original_handle_without_readmission(terminal):
    resolver, clock, upstream = setup_resolver()
    broker = worker._NativeCancellationBroker(upstream)
    resolver._broker = broker
    original = original_schemas()
    binding = await resolver.resolve(scope("request", original_schemas=original))
    handle = RequestHandle(binding, "nt_" + "aa" * 16, "11" * 32, "22" * 32, "33" * 32)
    if terminal == "stop":
        await resolver.close()
    else:
        clock.now = 31
        await resolver.resolve(scope("request", original_schemas=original))
    for _ in range(2):
        with pytest.raises(NativeError):
            await resolver.resolve(
                scope(
                    "request_bound",
                    request=asdict(handle),
                    original_schemas=original,
                    augmented_schemas=augmented_schemas(original, handle.turn_token),
                )
            )
    assert len(upstream.calls) == 1
    assert upstream.calls[0][1]["request"] == asdict(handle)
    await broker.close()


@pytest.mark.parametrize("expires_during_cancel", [False, True])
async def test_worker_expiry_during_request_bound_retains_handle_for_exact_cleanup(expires_during_cancel):
    resolver, clock, upstream = setup_resolver(response_seconds=5)
    broker = worker._NativeCancellationBroker(upstream)
    resolver._broker = broker
    original = original_schemas()
    older, _ = await admitted(resolver)  # Its cancellation may consume the remaining time.
    clock.now = 1
    binding = await resolver.resolve(scope("request", original_schemas=original))
    handle = RequestHandle(binding, "nt_" + "ab" * 16, "11" * 32, "22" * 32, "33" * 32)
    augmented = augmented_schemas(original, handle.turn_token)
    clock.now = 5.5 if expires_during_cancel else 6

    async def cancel(method, payload):
        upstream.calls.append((method, deepcopy(payload)))
        if expires_during_cancel and payload["request"] == asdict(older):
            await asyncio.sleep(0)
            clock.now = 6
        return {"cancelled": True}

    upstream.call = cancel
    with pytest.raises(NativeError) as expired:
        await resolver.resolve(
            scope(
                "request_bound",
                request=asdict(handle),
                original_schemas=original,
                augmented_schemas=augmented,
            )
        )
    assert expired.value.code == "native_binding_expired"
    # The adapter also requests cancellation and then notifies the resolver.
    await broker.call("request.cancel", {"request": asdict(handle), "reason": "request_binding_failed"})
    assert await resolver.resolve(scope("cancelled", request=asdict(handle))) == binding
    foreign = replace(handle, turn_token="nt_" + "cd" * 16)
    with pytest.raises(NativeError):
        await resolver.resolve(scope("cancelled", request=asdict(foreign)))
    with pytest.raises(NativeError):
        await resolver.resolve(scope("complete", augmented_schemas=augmented))
    assert upstream.calls == [
        ("request.cancel", {"request": asdict(item), "reason": "native_binding_expired"})
        for item in (older, handle)
    ]
    await admitted(resolver, 3)  # Confirmed cleanup leaves unrelated admissions available.
    await resolver.close()
    await broker.close()


async def test_uncertain_cancel_fences_other_request_capture_and_finished_release():
    resolver, _, upstream = setup_resolver()
    first, _ = await admitted(resolver)
    second, schemas = await admitted(resolver, 2)
    broker = worker._NativeCancellationBroker(upstream)
    resolver._broker = broker
    await resolver.resolve(scope("complete", augmented_schemas=schemas))
    upstream.failure = True
    with pytest.raises(NativeError):
        await broker.call("request.cancel", {"request": asdict(first), "reason": "response_refused"})
    with pytest.raises(NativeError):
        await broker.call("intent.capture_batch", {"captures": []})
    with pytest.raises(NativeError):
        await resolver.resolve(scope("finished", request=asdict(second)))
    assert len(upstream.calls) == 1
    await broker.close()


@pytest.mark.parametrize("event", ["expiry", "stop", "duplicate_execution"])
@pytest.mark.parametrize("adapter_first", [False, True])
async def test_adapter_cleanup_races_lifecycle_both_orders_one_actual_cancel(event, adapter_first):
    resolver, clock, upstream = setup_resolver()
    handle, schemas = await admitted(resolver)
    broker = worker._NativeCancellationBroker(upstream)
    resolver._broker = broker
    await resolver.resolve(scope("complete", augmented_schemas=schemas))
    entered, release = asyncio.Event(), asyncio.Event()

    async def held(method, payload):
        upstream.calls.append((method, deepcopy(payload)))
        entered.set()
        await release.wait()
        return {"cancelled": True}

    upstream.call = held

    async def lifecycle():
        if event == "stop":
            return await resolver.close()
        if event == "expiry":
            clock.now = 31
        with pytest.raises(NativeError):
            await resolver.resolve(scope("complete", augmented_schemas=schemas))

    async def adapter():
        return await broker.call("request.cancel", {"request": asdict(handle), "reason": "response_refused"})

    async with worker_race(broker, release) as start:
        first = start(adapter() if adapter_first else lifecycle())
        await entered.wait()
        second = start(lifecycle() if adapter_first else adapter())
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)
        assert len(upstream.calls) == 1
        assert upstream.calls[0][1]["request"] == asdict(handle)
        assert await resolver.resolve(scope("cancelled", request=asdict(handle))) == handle.binding
        with pytest.raises(NativeError):
            await resolver.resolve(scope("finished", request=asdict(handle)))
        if event != "stop":
            await admitted(resolver, 2)  # Confirmed cancellation must not poison unrelated admission.
        await broker.close()


@pytest.mark.parametrize("event", ["finish", "expiry", "stop"])
async def test_capture_ack_is_bound_to_the_request_across_finish_expiry_and_stop(event):
    resolver, clock, upstream = setup_resolver()
    handle, schemas = await admitted(resolver)
    broker = worker._NativeCancellationBroker(upstream)
    resolver._broker = broker
    assert await resolver.resolve(scope("complete", augmented_schemas=schemas)) == handle.binding
    entered, release = asyncio.Event(), asyncio.Event()
    key = CallKey(handle.binding, "response", "call")
    capture = CapturedCall(
        key,
        handle,
        "toy_append",
        {"value": "test"},
        {
            "turn": handle.turn_token,
            "description": "append",
            "justification": "test",
            "target_resource": "fixture",
            "blast_radius": "local",
        },
        "44" * 32,
        "call",
    )
    ack = {"receipts": [{"key": asdict(key), "committed": True, "capture_id": "capture"}]}

    async def held(method, payload):
        upstream.calls.append((method, deepcopy(payload)))
        if method == "intent.capture_batch":
            assert payload == {"captures": [asdict(capture)]}
            entered.set()
            await release.wait()
            return ack
        assert method == "request.cancel"
        return {"cancelled": True}

    upstream.call = held
    async with worker_race(broker, release) as start:
        capturing = start(broker.call("intent.capture_batch", {"captures": [asdict(capture)]}))
        await entered.wait()
        if event == "stop":
            await resolver.close()
            await broker.close()
            release.set()
            with pytest.raises(NativeError):
                await capturing
        else:
            release.set()
            assert await capturing == ack
            if event == "finish":
                assert await resolver.resolve(scope("finished", request=asdict(handle))) == handle.binding
                assert len(upstream.calls) == 1
                return
            clock.now = 31
        with pytest.raises(NativeError):
            await resolver.resolve(scope("finished", request=asdict(handle)))
        assert [p["request"] for m, p in upstream.calls if m == "request.cancel"] == [asdict(handle)]


@pytest.mark.parametrize("outcome", ["valid", "malformed", "foreign_binding", "exception", "cancelled"])
async def test_open_lifecycle_keeps_exact_reply_or_fences_unknown_handle(outcome):
    resolver, _, upstream = setup_resolver()
    handle, _ = await admitted(resolver)

    async def opening(method, payload):
        upstream.calls.append((method, deepcopy(payload)))
        if outcome == "exception":
            raise OSError("private open detail")
        if outcome == "cancelled":
            raise asyncio.CancelledError()
        if outcome == "malformed":
            return {"request": {}}
        record = asdict(handle)
        if outcome == "foreign_binding":
            record["binding"]["route_id"] = "foreign-route"
        return {"request": record}

    upstream.call = opening
    broker = worker._NativeCancellationBroker(upstream)
    if outcome == "valid":
        assert await broker.call("request.open", {"binding": asdict(handle.binding)}) == {
            "request": asdict(handle)
        }
    else:
        with pytest.raises(NativeError) as error:
            await broker.call("request.open", {"binding": asdict(handle.binding)})
        assert error.value.execution_status == "unknown"
        assert "private" not in str(error.value)
        with pytest.raises(NativeError):
            await broker.call(
                "evidence.catalog", {"binding": asdict(handle.binding.session), "visible_ids": []}
            )
    assert len(upstream.calls) == 1
    await broker.close()


async def test_pending_open_budget_is_bounded_before_new_dispatch():
    resolver, _, upstream = setup_resolver()
    handle, _ = await admitted(resolver)
    entered, release = asyncio.Event(), asyncio.Event()

    async def opening(method, payload):
        upstream.calls.append((method, deepcopy(payload)))
        if len(upstream.calls) == 64:
            entered.set()
        await release.wait()
        return {"request": asdict(handle)}

    upstream.call = opening
    broker = worker._NativeCancellationBroker(upstream)
    async with worker_race(broker, release) as start:
        pending = [start(broker.call("request.open", {"binding": asdict(handle.binding)})) for _ in range(64)]
        await entered.wait()
        with pytest.raises(NativeError) as error:
            await broker.call("request.open", {"binding": asdict(handle.binding)})
        assert error.value.code == "native_binding_capacity"
        release.set()
        assert len(await asyncio.gather(*pending)) == 64
        assert len(upstream.calls) == 64
        await broker.close()


async def test_other_cancel_uncertainty_during_expiry_blocks_finished_fence():
    resolver, clock, upstream = setup_resolver()
    expired, _ = await admitted(resolver)
    clock.now = 10
    live, schemas = await admitted(resolver, 2)
    broker = worker._NativeCancellationBroker(upstream)
    resolver._broker = broker
    await resolver.resolve(scope("complete", augmented_schemas=schemas))
    clock.now = 31
    entered, release = asyncio.Event(), asyncio.Event()

    async def held(method, payload):
        upstream.calls.append((method, deepcopy(payload)))
        if payload["request"] == asdict(expired):
            entered.set()
            await release.wait()
            return {"cancelled": True}
        return {"cancelled": False}

    upstream.call = held
    async with worker_race(broker, release) as start:
        finishing = start(resolver.resolve(scope("finished", request=asdict(live))))
        await entered.wait()
        with pytest.raises(NativeError):
            await broker.call("request.cancel", {"request": asdict(live), "reason": "response_refused"})
        release.set()
        with pytest.raises(NativeError) as error:
            await finishing
        assert error.value.execution_status == "unknown"
        assert len(upstream.calls) == 2
        await broker.close()


@pytest.mark.parametrize(
    "mutation",
    [
        None,
        "options",
        "digest",
        "missing",
        "empty_extra",
        "profile",
        "claude_no_exclusions",
        "native_overlap",
    ],
)
def test_worker_exact_exclusion_activation_authority(operator_files, mutation):
    from nemo_relay_nomos.wire import canonical, sha256_hex

    root, record, config, settings, _ = operator_files
    row = {"api": "openai_responses", "name": "apply_patch", "definition_sha256": "ab" * 32}
    record["activation"]["profile"] = "native-codex-0.166-cooperative-v1"
    config["native"]["profile"] = record["activation"]["profile"]
    config["native"]["excluded_offers"] = [dict(row)]
    record["relay_policy"]["excluded_offers"] = [dict(row)]
    record["excluded_offers_sha256"] = sha256_hex(canonical([row]))
    if mutation == "options":
        config["native"]["excluded_offers"] = []
    if mutation == "digest":
        record["excluded_offers_sha256"] = "00" * 32
    if mutation == "missing":
        record.pop("excluded_offers_sha256")
    if mutation == "empty_extra":
        record["relay_policy"]["excluded_offers"] = []
        config["native"]["excluded_offers"] = []
    if mutation in ("profile", "claude_no_exclusions"):
        from nemo_relay_nomos.settings import SettingsError

        profile = "native-claude-2.1.318-cooperative-v1"
        record["activation"]["profile"] = config["native"]["profile"] = profile
        if mutation == "profile":
            with pytest.raises(SettingsError, match="excluded_offers"):
                settings()
            # Exercise the worker's independent check behind settings validation.
            config["native"]["excluded_offers"] = []
            parsed = settings()
            parsed = replace(
                parsed, native=replace(parsed.native, excluded_offers=(ExcludedToolOffer(**row),))
            )
            with pytest.raises(NativeError):
                worker._NativeWorkerFactory().create(parsed)
        else:
            config["native"]["excluded_offers"] = []
            record["relay_policy"]["excluded_offers"] = []
            del record["excluded_offers_sha256"]
            assert worker._NativeWorkerFactory().create(settings()).policy.excluded_offers == ()
        return
    if mutation == "native_overlap":
        record["tool_bindings"][0]["native_name"] = row["name"]
    factory = worker._NativeWorkerFactory()
    if mutation is None:
        assert factory.create(settings()).policy.excluded_offers[0].name == "apply_patch"
    else:
        with pytest.raises(NativeError):
            factory.create(settings())


async def test_worker_shutdown_attempts_every_handle_after_cancel_refusal():
    resolver, _, broker = setup_resolver()
    first, _ = await admitted(resolver)
    second, _ = await admitted(resolver, 2)

    async def cancel(method, payload):
        broker.calls.append((method, deepcopy(payload)))
        return {"cancelled": payload["request"] != asdict(first)}

    broker.call = cancel
    with pytest.raises(NativeError) as refused:
        await resolver.close()
    assert (refused.value.code, refused.value.execution_status) == ("native_binding_uncertain", "unknown")
    assert broker.calls == [
        ("request.cancel", {"request": asdict(handle), "reason": "native_worker_stopped"})
        for handle in (first, second)
    ]


async def test_worker_execution_deadline_is_rechecked_after_other_cancellation():
    resolver, clock, broker = setup_resolver(response_seconds=5)
    older, _ = await admitted(resolver)
    clock.now = 1
    target, schemas = await admitted(resolver, 2)
    clock.now = 5.5

    async def cancel(method, payload):
        broker.calls.append((method, deepcopy(payload)))
        if payload["request"] == asdict(older):
            await asyncio.sleep(0)
            clock.now = 6
        return {"cancelled": True}

    broker.call = cancel
    with pytest.raises(NativeError) as expired:
        await resolver.resolve(scope("complete", augmented_schemas=schemas))
    assert expired.value.code == "native_binding_expired"
    assert [p["request"] for _, p in broker.calls] == [asdict(older), asdict(target)]


async def test_cancelled_waiter_after_open_reply_cancels_exact_handle_and_drains():
    resolver, _, upstream = setup_resolver()
    handle, _ = await admitted(resolver)
    cancelling, release = asyncio.Event(), asyncio.Event()

    async def respond(method, payload):
        upstream.calls.append((method, deepcopy(payload)))
        if method == "request.open":
            # The current open task returns before this callback runs. Its waiter
            # receives cancellation before the shield delivers the completed reply.
            asyncio.get_running_loop().call_soon(waiter.cancel)
            return {"request": asdict(handle)}
        cancelling.set()
        await release.wait()
        return {"cancelled": True}

    upstream.call = respond
    broker = worker._NativeCancellationBroker(upstream)
    async with worker_race(broker, release) as start:
        waiter = start(broker.call("request.open", {"binding": asdict(handle.binding)}))
        with pytest.raises(asyncio.CancelledError):
            await waiter
        closing = start(broker.close())
        await cancelling.wait()
        assert not closing.done()
        release.set()
        await closing
    assert upstream.calls == [
        ("request.open", {"binding": asdict(handle.binding)}),
        ("request.cancel", {"request": asdict(handle), "reason": "native_binding_uncertain"}),
    ]


async def test_tool_free_claude_attempts_require_the_live_turn_and_exact_inventory():
    resolver, _, _ = setup_resolver(observed=True)
    handles = []
    for number in (1, 2):
        binding = await resolver.resolve(scope("request", original_schemas=[]))
        handle = RequestHandle(binding, "nt_" + f"{number:032x}", "11" * 32, "22" * 32, "33" * 32)
        await resolver.resolve(
            scope("request_bound", request=asdict(handle), original_schemas=[], augmented_schemas=[])
        )
        handles.append(handle)
    for invalid in ({}, {"tool_free_turn": "nt_" + "f" * 32}):
        with pytest.raises(NativeError):
            await resolver.resolve(scope("stream", augmented_schemas=[], **invalid))
    for handle in reversed(handles):
        admitted = await resolver.resolve(
            scope("stream", augmented_schemas=[], tool_free_turn=handle.turn_token)
        )
        assert admitted == handle.binding


@pytest.mark.parametrize(
    "change", [None, "old_nested", "conflicting_flag", "wrong_api", "wrong_profile", "controls"]
)
def test_observed_inventory_worker_requires_matching_trusted_claude_policy(operator_files, change):
    _, record, config, settings, _ = operator_files
    record["observed_tool_inventory"] = True
    record["claude_strict_recovery"] = True
    record["claude_strict_recovery_model"] = "test"
    policy = record["relay_policy"]
    policy.update(
        observed_tool_inventory=True,
        allowed_apis=["anthropic_messages"],
        control_tools=[],
        guarded_tools=list(policy["supported_tools"]),
    )
    config["guard"] = {"include": policy["guarded_tools"]}
    if change == "old_nested":
        del policy["observed_tool_inventory"]
    if change == "conflicting_flag":
        policy["observed_tool_inventory"] = False
    if change == "wrong_api":
        policy["allowed_apis"] = ["openai_chat"]
    if change == "wrong_profile":
        record["activation"]["profile"] = "native-codex-0.166-cooperative-v1"
    if change == "controls":
        policy["control_tools"] = [policy["guarded_tools"].pop()]
    if change in (None, "old_nested"):
        adapter = worker._NativeWorkerFactory().create(settings())
        assert (
            adapter.claude_strict_recovery_model == "test"
            and adapter.policy.observed_tool_inventory
            and adapter.policy.control_tools == ()
        )
    else:
        with pytest.raises(NativeError):
            worker._NativeWorkerFactory().create(settings())


@pytest.mark.parametrize("change", [None, "unmarked", "wrong_form"])
async def test_observed_inventory_worker_admits_promoted_local_schema_only(change):
    resolver, _, _ = setup_resolver(observed=True)
    name = "mcp__custom__lookup"
    row = {
        "tool_name": name,
        "guarded": True,
        "definition": {
            "name": name,
            "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}},
        },
    }
    if change == "unmarked":
        row["guarded"] = False
    if change == "wrong_form":
        row["definition"] = {"name": name, "type": "web_search_20250305"}
    if change is None:
        result = await resolver.resolve(scope("request", original_schemas=[row]))
        assert result.session == resolver._session
    else:
        with pytest.raises(NativeError):
            await resolver.resolve(scope("request", original_schemas=[row]))


@pytest.mark.parametrize(
    "harness,response_seconds,council_seconds,valid",
    [
        ("claude", 75, 95, True),
        ("claude", 120, 120, True),
        ("claude", 121, 120, False),
        ("codex", 30, 10, True),
        ("codex", 31, 10, False),
        ("codex", 30, 11, False),
    ],
)
def test_native_harness_explicit_budgets_match_the_profile_cap(
    operator_files, harness, response_seconds, council_seconds, valid
):
    from nemo_relay_nomos.settings import SettingsError

    _, record, config, settings, _ = operator_files
    native = config.pop("native")
    config["harnesses"] = {
        harness: {
            **{
                key: native[key]
                for key in ("broker_socket", "broker_auth", "activation_manifest", "supported_tools")
            },
            "mode": "cooperative",
            "limits": {"response_seconds": response_seconds, "council_seconds": council_seconds},
        }
    }
    if harness == "codex":
        record["activation"]["profile"] = "native-codex-0.166-cooperative-v1"
    if not valid:
        with pytest.raises(SettingsError):
            settings()
        return
    adapter = worker._NativeWorkerFactory().create(settings())
    assert (
        adapter.limits.response_seconds == response_seconds
        and adapter.limits.council_seconds == council_seconds
    )


@pytest.mark.parametrize(
    "change",
    [
        None,
        "none_initial",
        "literal_mismatch",
        "deferred_mismatch",
        "wildcard",
        "nested",
        "bad_selector",
        "wrong_partition",
        "exclude",
    ],
)
def test_scoped_observed_worker_binds_the_complete_exact_guard_selector(operator_files, change):
    _, record, config, settings, _ = operator_files
    policy = record["relay_policy"]
    names = ["deferred_tool"] if change == "none_initial" else ["toy_append", "deferred_tool"]
    record["observed_tool_inventory"] = True
    record["guarded_tool_names"] = list(names)
    policy.update(
        observed_tool_inventory=True,
        guarded_tool_names=list(names),
        allowed_apis=["anthropic_messages"],
        guarded_tools=[n for n in policy["supported_tools"] if n in names],
        control_tools=[n for n in policy["supported_tools"] if n not in names],
    )
    config["guard"] = {"include": list(names)}
    if change == "literal_mismatch":
        config["guard"]["include"] = ["toy_read"]
    elif change == "deferred_mismatch":
        config["guard"]["include"] = ["toy_append"]
    elif change == "wildcard":
        config["guard"]["include"] = ["toy_*", "deferred_tool"]
    elif change == "nested":
        policy["guarded_tool_names"] = list(reversed(names))
    elif change == "bad_selector":
        record["guarded_tool_names"] = ["*"]
    elif change == "wrong_partition":
        policy["guarded_tools"], policy["control_tools"] = policy["control_tools"], policy["guarded_tools"]
    elif change == "exclude":
        config["guard"]["exclude"] = ["another"]
    if change is None or change == "none_initial":
        assert worker._NativeWorkerFactory().create(settings()).policy.guarded_tool_names == tuple(names)
    else:
        with pytest.raises(NativeError):
            worker._NativeWorkerFactory().create(settings())


async def test_scoped_resolver_exactly_pins_all_native_only_schemas_and_the_system_token():
    resolver, _, _ = setup_resolver(observed=True)
    resolver._policy = replace(
        resolver._policy,
        guarded_tools=(),
        control_tools=("initial",),
        guarded_tool_names=("Bash", "Edit", "Write"),
    )
    native = [
        {
            "guarded": False,
            "tool_name": "Future",
            "definition": {"name": "Future", "input_schema": {"type": "object"}, "defer_loading": True},
        }
    ]
    binding = await resolver.resolve(scope("request", original_schemas=native))
    handle = RequestHandle(binding, "nt_" + "1" * 32, "11" * 32, "22" * 32, "33" * 32)
    await resolver.resolve(
        scope("request_bound", request=asdict(handle), original_schemas=native, augmented_schemas=native)
    )
    for wrong in (
        scope("stream", augmented_schemas=native),
        scope("stream", augmented_schemas=native, tool_free_turn="nt_" + "2" * 32),
        scope("stream", augmented_schemas=[{**native[0], "guarded": True}]),
        scope(
            "stream",
            augmented_schemas=[
                {**native[0], "definition": {**native[0]["definition"], "defer_loading": False}}
            ],
            tool_free_turn=handle.turn_token,
        ),
    ):
        with pytest.raises(NativeError):
            await resolver.resolve(wrong)
    assert (
        await resolver.resolve(scope("stream", augmented_schemas=native, tool_free_turn=handle.turn_token))
        == binding
    )


async def test_confirmed_refusals_release_slots_and_bytes_but_keep_ids_spent():
    resolver, _, broker = setup_resolver(observed=True)
    row = {
        "tool_name": "local",
        "guarded": True,
        "definition": {
            "name": "local",
            "input_schema": {"type": "object", "properties": {}},
            "description": "x" * 48000,
        },
    }
    for _ in range(80):
        binding = await resolver.resolve(scope("request", original_schemas=[row]))
        await resolver.abort_unbound(binding)
        await resolver.abort_unbound(binding)
        assert resolver._bytes == 0
    assert resolver._admissions == 80 and len(resolver._ids) == 160
    assert not broker.calls
    assert await resolver.resolve(scope("request", original_schemas=[row])) != binding


@pytest.mark.parametrize("overflow", [400, 0])
async def test_observed_h1_projection_overflow_never_strands_a_provisional_slot(overflow):
    import dataclasses
    import time

    import test_native_relay as relay

    from nemo_relay_nomos.native_codec import json_bytes, prepare_tools

    resolver, _, _ = setup_resolver(observed=True)

    class OpeningBroker(relay.Broker):
        async def call(self, method, payload):
            if method == "request.open":
                self.calls.append((method, {}))
                return {"request": {**dataclasses.asdict(relay.handle()), "binding": payload["binding"]}}
            return await super().call(method, payload)

    broker = OpeningBroker()
    adapter = relay.NativeRelayAdapter(
        broker, resolver, NativeLimits(), resolver._policy, time.monotonic, profile=relay.CLAUDE_PROFILE
    )
    context = relay.RealisticRegistration()
    relay.register_native_relay(context, adapter)
    codec = relay.ExecutionCodec()
    tool = {"name": "Read", "input_schema": {"type": "object", "properties": {}}, "description": "z"}
    _, prepared = prepare_tools(relay.API, {"tools": [tool]}, resolver._policy, NativeLimits())
    tool["description"] = "z" * (NativeLimits().schema_bytes + 1 - len(json_bytes(prepared)) + overflow)
    request = {
        "headers": {"anthropic-version": "2023-06-01"},
        "content": {
            "model": "test",
            "max_tokens": 128,
            "messages": [{"role": "user", "content": "Say hi"}],
            "tools": [tool],
        },
    }
    hook = context.hooks["native-intent-h1"][0]
    for _ in range(5):
        with pytest.raises(NativeError):
            await hook("test", request, await codec.decode(request))
        assert resolver._bytes == 0 and not adapter._closed
    assert [name for name, _ in broker.calls] == ([] if overflow else ["request.open", "request.cancel"] * 5)
    tool["description"] = "ordinary"
    await hook("test", request, await codec.decode(request))


async def test_claude_child_headers_survive_reversed_relay_execution():
    import test_native_relay as relay

    resolver, _, _ = setup_resolver(observed=True)
    resolver._session = replace(resolver._session, native_agent_id="root")

    class OpeningBroker(relay.Broker):
        async def call(self, method, payload):
            if method == "request.open":
                self.calls.append((method, payload))
                return {
                    "request": {
                        **asdict(relay.handle()),
                        "turn_token": "nt_" + f"{len(self.calls):032x}",
                        "binding": payload["binding"],
                    }
                }
            return await super().call(method, payload)

    broker = OpeningBroker()
    adapter = relay.NativeRelayAdapter(
        broker, resolver, NativeLimits(), resolver._policy, lambda: 0.0, profile=relay.CLAUDE_PROFILE
    )
    context = relay.RealisticRegistration()
    relay.register_native_relay(context, adapter)
    codec = relay.ExecutionCodec()
    hook = context.hooks["native-intent-h1"][0]

    async def send(headers):
        request = {
            "headers": headers,
            "content": {
                "model": "test",
                "max_tokens": 128,
                "messages": [{"role": "user", "content": "hello"}],
            },
        }
        await hook("test", request, await codec.decode(request))

    for session, actor in (("wrong", "a1"), ("session", "root"), ("session", ""), (None, "a1")):
        with pytest.raises(NativeError):
            await send({"x-claude-code-session-id": session, "x-claude-code-agent-id": actor})
    assert not broker.calls
    for actor in ("a1", "a2", "root"):
        headers = {"x-claude-code-session-id": "session"}
        if actor != "root":
            headers["x-claude-code-agent-id"] = actor
        await send(headers)
    for handle, actor in zip(reversed(list(adapter._requests.values())), ("root", "a2", "a1"), strict=True):
        binding = await resolver.resolve(
            scope("stream", augmented_schemas=[], tool_free_turn=handle.turn_token)
        )
        assert binding.session.native_agent_id == actor
        assert await resolver.resolve(scope("finished", request=asdict(handle))) == binding
