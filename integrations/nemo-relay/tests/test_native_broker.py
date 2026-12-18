# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Own real Unix broker, short-lived process, and protected startup tests."""

import asyncio
import dataclasses
import json
import os
import struct
import sys
from pathlib import Path

import pytest
from support import SIGNING_KEY
from test_native_core import TOOL_SCHEMA
from test_native_core import fixture as fixture

from nemo_relay_nomos import native_contracts as c
from nemo_relay_nomos.native_broker import main, serve_broker
from nemo_relay_nomos.native_rpc import BrokerClient, _decode, _encode, _marshal
from nemo_relay_nomos.signing import PluginSigner


@pytest.fixture
async def broker(fixture, native_test_dir, linux_native_host):
    runtime = native_test_dir / "r"
    runtime.mkdir(mode=0o700, exist_ok=True)
    runtime.chmod(0o700)
    socket = runtime / "b.sock"
    config = c.BrokerConfig(
        str(socket),
        os.getuid(),
        {"supervisor": b"supervisor-test-key", "relay": b"relay-test-key", "native": b"native-test-key"},
        c.NativeLimits(),
    )
    stop = asyncio.Event()
    task = asyncio.create_task(serve_broker(fixture["core"], config, stop))
    for _ in range(100):
        if socket.exists():
            break
        if task.done():
            await task
        await asyncio.sleep(0.01)
    assert socket.exists()
    yield fixture, config
    stop.set()
    await task
    assert not socket.exists()


async def test_real_socket_scope_and_role_capabilities(broker):
    f, cfg = broker
    f["core"].capture(f["capture"])
    assert Path(cfg.socket_path).stat().st_mode & 0o777 == 0o600
    native = BrokerClient(
        cfg.socket_path, "native", cfg.role_credentials["native"], f["activation"], cfg.limits
    )
    binding = await native.call(
        "native.resolve", {"binding": _marshal(f["session"]), "native_call_id": "call-test-1"}
    )
    assert binding["binding"]["call"] == _marshal(f["capture"].key)
    wrong = BrokerClient(
        cfg.socket_path, "native", cfg.role_credentials["relay"], f["activation"], cfg.limits
    )
    with pytest.raises(c.NativeError):
        await wrong.call(
            "native.resolve", {"binding": _marshal(f["session"]), "native_call_id": "call-test-1"}
        )
    stale = BrokerClient(
        cfg.socket_path,
        "native",
        cfg.role_credentials["native"],
        dataclasses.replace(f["activation"], epoch="old"),
        cfg.limits,
    )
    with pytest.raises(c.NativeError) as error:
        await stale.call(
            "native.resolve", {"binding": _marshal(f["session"]), "native_call_id": "call-test-1"}
        )
    assert error.value.code == "rpc_activation_mismatch" and error.value.execution_status == "unknown"


async def test_replay_and_expired_native_lookups_report_prior_outcome_unknown(broker):
    f, cfg = broker
    core = f["core"]
    core.capture(f["capture"])
    native = BrokerClient(
        cfg.socket_path, "native", cfg.role_credentials["native"], f["activation"], cfg.limits
    )
    payload = {"invocation": _marshal(f["invocation"])}
    approved = (await native.call("call.authorize", payload))["decision"]
    await native.call("call.claim", {**payload, "permit_id": approved["permit_id"]})
    replay = (await native.call("call.authorize", payload))["decision"]
    assert replay["status"] == "denied" and replay["permit_id"] is None
    assert (
        replay["feedback"]["code"] == "already_claimed"
        and replay["feedback"]["execution_status"] == "unknown"
    )
    f["now"][0] += cfg.limits.retention_seconds
    with pytest.raises(c.NativeError) as error:
        await native.call(
            "native.resolve", {"binding": _marshal(f["session"]), "native_call_id": "call-test-1"}
        )
    assert error.value.code == "native_state_expired" and error.value.execution_status == "unknown"
    assert len(f["council"].calls) == 1


async def test_two_short_lived_hooks_share_single_claim_and_epoch(broker):
    f, cfg = broker
    f["core"].capture(f["capture"])
    script = """
import asyncio,json,sys
from nemo_relay_nomos.native_contracts import Activation,NativeLimits
from nemo_relay_nomos.native_rpc import BrokerClient
async def run():
    config=json.loads(sys.stdin.read())
    client=BrokerClient(config['socket'],'native',config['credential'].encode(),Activation(**config['activation']),NativeLimits())
    if config['method']=='claim':
        decision=await client.call('call.authorize',{'invocation':config['invocation']})
        result=await client.call('call.claim',{'permit_id':decision['decision']['permit_id'],'invocation':config['invocation']})
    else:
        result=await client.call('native.resolve',{'binding':config['session'],'native_call_id':'call-test-1'})
    print(json.dumps(result))
asyncio.run(run())
"""

    async def hook(method):
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            script,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await child.communicate(
            json.dumps(
                {
                    "socket": cfg.socket_path,
                    "credential": "native-test-key",
                    "activation": _marshal(f["activation"]),
                    "session": _marshal(f["session"]),
                    "method": method,
                    "invocation": _marshal(f["invocation"]),
                }
            ).encode()
        )
        assert child.returncode == 0, stderr.decode()
        return json.loads(stdout)

    first = await hook("resolve")
    assert first["binding"]["claim_id"] is None
    claim = await hook("claim")
    second = await hook("resolve")
    assert second["binding"]["claim_id"] == claim["claim"]["claim_id"]
    assert second["binding"]["native"]["session"]["epoch"] == f["activation"].epoch


async def raw_call(cfg, request):
    reader, writer = await asyncio.open_unix_connection(cfg.socket_path)
    writer.write(_encode(request, cfg.limits))
    await writer.drain()
    writer.write_eof()
    size = struct.unpack("!I", await reader.readexactly(4))[0]
    result = _decode(await reader.readexactly(size), cfg.limits)
    assert await reader.read() == b""
    writer.close()
    await writer.wait_closed()
    return result


async def test_duplicate_rpc_id_and_unknown_envelope_never_reissue_allow(broker):
    import base64

    f, cfg = broker
    f["core"].capture(f["capture"])
    request = {
        "v": "nomos-native-rpc/v1",
        "id": "01" * 16,
        "role": "native",
        "method": "call.authorize",
        "activation": f["activation"].activation_id,
        "epoch": f["activation"].epoch,
        "payload": {"invocation": _marshal(f["invocation"])},
        "auth": base64.b64encode(cfg.role_credentials["native"]).decode(),
    }
    first = await raw_call(cfg, request)
    assert first["ok"] and first["result"]["decision"]["status"] == "authorized"
    second = await raw_call(cfg, request)
    assert second["ok"] is False
    assert len(f["council"].calls) == 1
    bad = await raw_call(cfg, {**request, "id": "02" * 16, "extra": True})
    assert bad["ok"] is False


@pytest.mark.parametrize("change", ["uid", "parent", "duplicate", "symlink", "long"])
async def test_untrusted_or_conflicting_socket_configuration_refuses_before_bind(
    fixture, change, native_test_dir
):
    runtime = native_test_dir / "bad-r"
    runtime.mkdir(mode=0o700, exist_ok=True)
    runtime.chmod(0o700)
    path = runtime / "b.sock"
    credentials = {"supervisor": b"s", "relay": b"r", "native": b"n"}
    uid = os.getuid()
    if change == "uid":
        uid += 1
    if change == "parent":
        runtime.chmod(0o755)
    if change == "duplicate":
        credentials["native"] = credentials["relay"]
    if change == "symlink":
        path.symlink_to(runtime / "absent")
    if change == "long":
        path = runtime / ("x" * 101)
    try:
        with pytest.raises(c.NativeError):
            await serve_broker(
                fixture["core"],
                c.BrokerConfig(str(path), uid, credentials, c.NativeLimits()),
                asyncio.Event(),
            )
    finally:
        if path.is_symlink():
            path.unlink()
        runtime.chmod(0o700)


def test_main_missing_config_refuses_without_secret_echo(monkeypatch, capsys):
    monkeypatch.delenv("NOMOS_NATIVE_BROKER_CONFIG", raising=False)
    assert main([]) != 0
    assert "native" in capsys.readouterr().err.lower()


@pytest.mark.parametrize("advertise", [None, False, True], ids=["legacy", "disabled", "enabled"])
async def test_all_rpc_methods_keep_one_authority_and_return_exact_wrappers(broker, advertise):
    from nemo_relay_nomos.native_rpc import _record

    f, cfg = broker

    def client(role, activation):
        return BrokerClient(cfg.socket_path, role, cfg.role_credentials[role], activation, cfg.limits)

    opened = await client("supervisor", None).call(
        "activation.open", {"spec": _marshal(f["spec"]), "capabilities": _marshal(f["report"])}
    )
    activation = _record(c.Activation, opened["activation"])
    supervisor = client("supervisor", activation)
    relay = client("relay", activation)
    native = client("native", activation)
    bound = await supervisor.call(
        "session.bind",
        {
            "activation_id": activation.activation_id,
            "native_session_id": "second-session",
            "native_agent_id": "root",
            "route_id": "route-test",
        },
    )
    session = _record(c.SessionBinding, bound["binding"])
    rb = c.RequestBinding(session, "request-rpc", "attempt-rpc", "route-test")
    offered = [c.ToolSchema(f["capture"].tool_name, TOOL_SCHEMA, True)]
    handle = _record(
        c.RequestHandle,
        (
            await relay.call(
                "request.open",
                {
                    "binding": _marshal(rb),
                    "schemas": _marshal(offered),
                    "user_context": "append marker",
                    **({} if advertise is None else {"evidence_enabled": advertise}),
                },
            )
        )["request"],
    )
    capture = dataclasses.replace(
        f["capture"],
        request=handle,
        key=dataclasses.replace(f["capture"].key, request=rb),
        intent={**f["capture"].intent, "turn": handle.turn_token},
    )
    receipts = await relay.call("intent.capture_batch", {"captures": _marshal((capture,))})
    assert receipts["receipts"][0]["committed"] is True
    invocation = dataclasses.replace(
        f["invocation"], call=capture.key, native=dataclasses.replace(f["invocation"].native, session=session)
    )
    decision = (await native.call("call.authorize", {"invocation": _marshal(invocation)}))["decision"]
    claim = (
        await native.call(
            "call.claim", {"permit_id": decision["permit_id"], "invocation": _marshal(invocation)}
        )
    )["claim"]
    observation = c.NativeObservation(
        capture.key,
        invocation.native,
        claim["claim_id"],
        "event-rpc",
        "claude.PostToolUse",
        "failure",
        "hook_text",
        b"toy failure",
        True,
        False,
        11,
        "terminal",
        None,
    )
    payload = {"observation": _marshal(observation)}
    for deadline, code in (
        (None, "invalid_observation_deadline"),
        (f["now"][0], "observation_deadline_expired"),
    ):
        with pytest.raises(c.NativeError) as error:
            await native.call("result.observe", {**payload, "deadline": deadline})
        assert error.value.code == code and error.value.execution_status == "unknown"
    receipt = (await native.call("result.observe", {**payload, "deadline": f["now"][0] + 1}))["receipt"]
    stored = f["core"].observe(observation)
    assert stored.citable and stored.evidence_id
    assert receipt["evidence_status"] == "plugin_certified"
    assert receipt["citable"] is (advertise is True)
    assert receipt["evidence_id"] == (stored.evidence_id if advertise else None)
    assert (await native.call("result.observe", payload))["receipt"] == receipt
    catalog = await relay.call(
        "evidence.catalog", {"binding": _marshal(session), "visible_ids": [stored.evidence_id]}
    )
    assert catalog["entries"][0]["outcome"] == "failure"
    assert await relay.call("request.cancel", {"request": _marshal(handle), "reason": "test complete"}) == {
        "cancelled": True
    }
    assert await supervisor.call(
        "activation.close", {"activation_id": activation.activation_id, "reason": "test complete"}
    ) == {"closed": True}


@pytest.mark.parametrize(
    "change",
    ["version", "id", "method", "role", "auth-type", "auth-base64", "payload", "activation", "epoch"],
)
async def test_raw_protocol_confusion_is_denied(broker, change):
    import base64

    f, cfg = broker
    f["core"].capture(f["capture"])
    request = {
        "v": "nomos-native-rpc/v1",
        "id": "10" * 16,
        "role": "native",
        "method": "native.resolve",
        "activation": f["activation"].activation_id,
        "epoch": f["activation"].epoch,
        "payload": {"binding": _marshal(f["session"]), "native_call_id": "call-test-1"},
        "auth": base64.b64encode(cfg.role_credentials["native"]).decode(),
    }
    control = await raw_call(cfg, {**request, "id": "11" * 16})
    assert control["ok"] and control["result"]["binding"]["call"] == _marshal(f["capture"].key)
    if change == "version":
        request["v"] = "future"
    if change == "id":
        request["id"] = False
    if change == "method":
        request["method"] = {}
    if change == "role":
        request["role"] = "supervisor"
        request["auth"] = base64.b64encode(cfg.role_credentials["supervisor"]).decode()
    if change == "auth-type":
        request["auth"] = False
    if change == "auth-base64":
        request["auth"] = "***"
    if change == "payload":
        request["payload"] = []
    if change == "activation":
        request["activation"] = False
    if change == "epoch":
        request["epoch"] = False
    result = await raw_call(cfg, request)
    assert result["ok"] is False and result["result"] is None
    if change == "role":
        assert result["error"]["code"] == "rpc_role_denied"


@pytest.fixture
def startup_files(fixture, native_test_dir):
    import time

    root = native_test_dir / "operator"
    root.mkdir(mode=0o700, exist_ok=True)
    root.chmod(0o700)

    def write(name, value, json_value=True):
        path = root / name
        path.write_text(json.dumps(value) if json_value else value)
        path.chmod(0o600)
        return {"file": str(path)}

    trust = {**fixture["settings"].trust, "valid_until": time.time() + 3600}
    settings = dataclasses.replace(
        fixture["settings"],
        trust=trust,
        observer_trust=dataclasses.replace(
            fixture["settings"].observer_trust, valid_until=trust["valid_until"]
        ),
    )
    seed = write("seed", SIGNING_KEY, False)
    auth = write("auth", "dummy-council-secret", False)
    council = {
        "connection": {
            "agent_id": settings.agent_id,
            "council_id": settings.council_id,
            "auth_token": auth,
        },
        "trust": trust,
        "tool_call": {"subject": settings.subject},
        "signing_key": seed,
    }
    config = {
        "schema_version": 1,
        "kind": "native-broker",
        "native_settings": _marshal(settings),
        "council_settings_file": write("council.json", council),
        "socket_path": str(root / "b.sock"),
        "expected_uid": os.getuid(),
        "role_credentials": {
            role: write(role + ".credential", role + "-dummy-key", False)
            for role in ("supervisor", "relay", "native")
        },
        "listening_file": {"file": str(root / "listening.json")},
    }
    return Path(write("broker.json", config)["file"]), config, root


def test_main_protected_composition_publishes_only_after_listen_and_cleans(
    startup_files, monkeypatch, capsys
):
    import nemo_relay_nomos.native_broker as module

    path, config, root = startup_files
    seen = []

    async def listening(core, cfg, stop, notify):
        assert cfg.role_credentials["native"] == b"native-dummy-key"
        assert not (root / "listening.json").exists()
        assert core.store.db.execute("PRAGMA database_list").fetchone()[2] == ""
        notify()
        record = json.loads((root / "listening.json").read_text())
        assert record["pid"] == os.getpid() and record["kind"] == "native-broker-listening"
        assert (root / "listening.json").stat().st_mode & 0o777 == 0o600
        seen.append(core.store)

    monkeypatch.delenv("NOMOS_NATIVE_BROKER_CONFIG", raising=False)
    monkeypatch.setattr(module, "_serve", listening)
    assert main(["--config", str(path)]) == 0
    assert seen[0].db is None and not (root / "listening.json").exists()
    output = capsys.readouterr()
    assert not output.out and not output.err


@pytest.mark.parametrize(
    "change",
    ["version", "unknown", "inline-secret", "settings", "environment", "credential-mode", "native", "stale"],
)
def test_main_invalid_protected_records_refuse_safely(startup_files, monkeypatch, capsys, change):
    monkeypatch.delenv("NOMOS_NATIVE_BROKER_CONFIG", raising=False)
    path, config, root = startup_files
    if change == "version":
        config["schema_version"] = True
    if change == "unknown":
        config["unknown"] = "dummy-private-data"
    if change == "inline-secret":
        config["role_credentials"]["native"] = {"value": "dummy-private-data"}
    if change == "settings":
        config["native_settings"]["subject"] = "other-subject"
    if change == "environment":
        monkeypatch.setenv("NOMOS_NATIVE_BROKER_CONFIG", str(path))
    if change == "credential-mode":
        (root / "native.credential").chmod(0o644)
    if change == "native":
        raw = json.loads((root / "council.json").read_text())
        raw["native"] = {"enabled": True}
        (root / "council.json").write_text(json.dumps(raw))
    if change == "stale":
        (root / "listening.json").write_text("stale")
        (root / "listening.json").chmod(0o600)
    path.write_text(json.dumps(config))
    try:
        assert main(["--config", str(path)]) != 0
        output = capsys.readouterr()
        assert "startup_refused" in output.err and "dummy-private-data" not in output.err and not output.out
    finally:
        (root / "listening.json").unlink(missing_ok=True)
        (root / "native.credential").chmod(0o600)


async def test_composition_credential_wrapper_uses_existing_transport():
    from nemo_relay_nomos.native_broker import _CredentialCouncil

    class Transport:
        async def authorize(self, **fields):
            return fields

        async def public_key(self, council_id):
            return {"council_id": council_id}

    wrapped = _CredentialCouncil(Transport(), "dummy-protected-auth")
    result = await wrapped.authorize(auth_token="caller-value", agent_id="agent")
    assert result["auth_token"] == "dummy-protected-auth"
    assert await wrapped.public_key("council") == {"council_id": "council"}


@pytest.mark.parametrize(
    "method,payload",
    [
        ("request.open", {"binding": None, "schemas": [], "user_context": "x"}),
        ("request.cancel", {"request": None, "reason": "x"}),
        ("intent.capture_batch", {"captures": {}}),
        ("native.resolve", {"binding": {}, "native_call_id": "x", "unknown": True}),
        ("call.claim", {"invocation": None, "permit_id": "unknown"}),
        ("result.observe", {"observation": None}),
        ("evidence.catalog", {"binding": {}, "visible_ids": []}),
        ("unknown.method", {}),
    ],
)
async def test_malformed_inner_payloads_fail_before_authority_activity(fixture, method, payload):
    from nemo_relay_nomos.native_broker import _dispatch

    with pytest.raises(c.NativeError):
        await _dispatch(
            fixture["core"], method, payload, fixture["activation"].activation_id, fixture["activation"].epoch
        )
    assert not fixture["council"].calls


async def test_incomplete_transport_request_gets_fixed_error_not_original_data(broker):
    f, cfg = broker
    reader, writer = await asyncio.open_unix_connection(cfg.socket_path)
    writer.write(b"\x00\x00")
    await writer.drain()
    writer.write_eof()
    size = struct.unpack("!I", await reader.readexactly(4))[0]
    response = _decode(await reader.readexactly(size), cfg.limits)
    assert response["ok"] is False and response["error"]["code"] == "internal_error"
    writer.close()
    await writer.wait_closed()


def test_actual_broker_main_process_listens_and_stops_without_secrets(
    startup_files, linux_native_host, monkeypatch
):
    import subprocess
    import time

    path, config, root = startup_files
    monkeypatch.delenv("NOMOS_NATIVE_BROKER_CONFIG", raising=False)
    child = subprocess.Popen(
        [sys.executable, "-m", "nemo_relay_nomos.native_broker", "--config", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(200):
            if (root / "listening.json").exists():
                break
            if child.poll() is not None:
                break
            time.sleep(0.01)
        assert child.poll() is None
        record = json.loads((root / "listening.json").read_text())
        assert record["pid"] == child.pid
        assert record["socket_path"] == config["socket_path"]
        assert Path(config["socket_path"]).is_socket()
        child.terminate()
        stdout, stderr = child.communicate(timeout=5)
        assert child.returncode == 0 and not stdout and not stderr
        assert not (root / "listening.json").exists() and not Path(config["socket_path"]).exists()
    finally:
        if child.poll() is None:
            child.terminate()
            child.communicate(timeout=5)


@pytest.mark.parametrize("claimed", [True, False])
async def test_supervisor_can_retire_a_quarantined_activation(broker, claimed):
    f, cfg = broker
    core, activation = f["core"], f["activation"]
    core.capture(f["capture"])
    if claimed:
        decision = await core.authorize(f["invocation"])
        core.claim(decision.permit_id, f["invocation"])
    with pytest.raises(c.NativeError):
        core.capture(dataclasses.replace(f["capture"], source_response_sha256="12" * 32))
    supervisor = BrokerClient(
        cfg.socket_path, "supervisor", cfg.role_credentials["supervisor"], activation, cfg.limits
    )
    await supervisor.call(
        "activation.close", {"activation_id": activation.activation_id, "reason": "test cleanup"}
    )
    assert core._get("activation", activation.activation_id)["state"] == "CLOSED"
    state = core._get("call", core._key(f["capture"].key))["state"]
    assert state == ("OUTCOME_UNKNOWN" if claimed else "CANCELLED_BEFORE_CLAIM")
    native = BrokerClient(cfg.socket_path, "native", cfg.role_credentials["native"], activation, cfg.limits)
    with pytest.raises(c.NativeError) as error:
        await native.call("result.observe", {})
    assert error.value.code == "activation_unavailable" and error.value.execution_status == "unknown"


async def test_broker_shutdown_joins_client_stuck_in_reply_drain(
    fixture, native_test_dir, linux_native_host, monkeypatch
):
    socket = native_test_dir / "shutdown.sock"
    cfg = c.BrokerConfig(
        str(socket), os.getuid(), {"supervisor": b"s", "relay": b"r", "native": b"n"}, c.NativeLimits()
    )
    stop, writing = asyncio.Event(), asyncio.Event()
    from nemo_relay_nomos.native_broker import _serve

    ready = asyncio.Event()
    task = asyncio.create_task(_serve(fixture["core"], cfg, stop, ready.set))
    await asyncio.wait_for(ready.wait(), 1)
    reader, writer = await asyncio.open_unix_connection(str(socket))

    async def pause_reply(self):
        writing.set()
        await asyncio.Event().wait()

    try:
        monkeypatch.setattr(asyncio.StreamWriter, "drain", pause_reply)
        writer.write_eof()
        await asyncio.wait_for(writing.wait(), 1)
        stop.set()
        await asyncio.wait_for(task, 1)
        await asyncio.wait_for(reader.read(), 1)
        assert not socket.exists()
    finally:
        stop.set()
        writer.close()
        await writer.wait_closed()
        await task


@pytest.mark.parametrize("end", ["stop", "cancel"])
async def test_shutdown_refuses_an_already_scheduled_connection(fixture, native_test_dir, monkeypatch, end):
    from unittest.mock import Mock

    from nemo_relay_nomos.native_broker import _serve

    socket = native_test_dir / "shutdown.sock"
    cfg = c.BrokerConfig(
        str(socket), os.getuid(), {"supervisor": b"s", "relay": b"r", "native": b"n"}, c.NativeLimits()
    )
    stop, ready = asyncio.Event(), asyncio.Event()
    queued_writer = Mock()
    start_unix_server = asyncio.start_unix_server

    async def start(callback, *args, **kwargs):
        server = await start_unix_server(callback, *args, **kwargs)
        close = server.close

        def close_with_queued_accept():
            close()
            asyncio.get_running_loop().call_soon(callback, asyncio.StreamReader(), queued_writer)

        monkeypatch.setattr(server, "close", close_with_queued_accept)
        return server

    monkeypatch.setattr(asyncio, "start_unix_server", start)
    task = asyncio.create_task(_serve(fixture["core"], cfg, stop, ready.set))
    await asyncio.wait_for(ready.wait(), 1)
    if end == "stop":
        stop.set()
        await asyncio.wait_for(task, 1)
    else:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
    await asyncio.sleep(0)
    queued_writer.transport.abort.assert_called_once_with()
    queued_writer.get_extra_info.assert_not_called()


def test_protected_files_refuse_empty_wrong_keys_and_symlink(startup_files):
    from nemo_relay_nomos.native_broker import _file_reference, _json_file, _text_file

    path, _, root = startup_files
    with pytest.raises(c.NativeError):
        _file_reference({"env": "NOT_ALLOWED"})
    empty = root / "empty"
    empty.write_text("")
    empty.chmod(0o600)
    with pytest.raises(c.NativeError):
        _text_file(str(empty))
    bad = root / "bad-json"
    bad.write_text('{"key":1,"key":2}')
    bad.chmod(0o600)
    with pytest.raises(c.NativeError):
        _json_file(str(bad))
    link = root / "file-link"
    link.symlink_to(path)
    try:
        with pytest.raises(ValueError):
            _text_file(str(link))
    finally:
        link.unlink()


async def test_connection_budget_refuses_excess_instead_of_unbounded_buffering(broker):
    _, cfg = broker
    connections = []
    try:
        for _ in range(8):
            connections.append(await asyncio.open_unix_connection(cfg.socket_path))
            await asyncio.sleep(0)
        reader, writer = await asyncio.open_unix_connection(cfg.socket_path)
        assert await asyncio.wait_for(reader.read(), 1) == b""
        writer.close()
        await writer.wait_closed()
    finally:
        for _, writer in connections:
            writer.close()
            await writer.wait_closed()


async def test_real_broker_process_restart_has_fresh_epoch_and_refuses_old_binding(
    startup_files, fixture, linux_native_host, monkeypatch
):
    from nemo_relay_nomos.native_rpc import _record

    path, config, root = startup_files
    monkeypatch.delenv("NOMOS_NATIVE_BROKER_CONFIG", raising=False)
    activations = []
    for _ in range(2):
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "nemo_relay_nomos.native_broker",
            "--config",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            for _ in range(200):
                if (root / "listening.json").exists():
                    break
                if child.returncode is not None:
                    break
                await asyncio.sleep(0.01)
            assert (root / "listening.json").exists()
            supervisor = BrokerClient(
                config["socket_path"], "supervisor", b"supervisor-dummy-key", None, c.NativeLimits()
            )
            opened = await supervisor.call(
                "activation.open",
                {"spec": _marshal(fixture["spec"]), "capabilities": _marshal(fixture["report"])},
            )
            activation = _record(c.Activation, opened["activation"])
            if activations:
                session_payload = {
                    "activation_id": activation.activation_id,
                    "route_id": fixture["spec"].route_id,
                    "native_session_id": "second-session",
                    "native_agent_id": "root",
                }

                def scoped(scope):
                    return BrokerClient(
                        config["socket_path"], "supervisor", b"supervisor-dummy-key", scope, c.NativeLimits()
                    )

                assert (await scoped(activation).call("session.bind", session_payload))["binding"][
                    "epoch"
                ] == activation.epoch
                stale = dataclasses.replace(activation, epoch=activations[0].epoch)
                with pytest.raises(c.NativeError) as error:
                    await scoped(stale).call("session.bind", session_payload)
                assert error.value.code == "rpc_activation_mismatch"
            activations.append(activation)
        finally:
            child.terminate()
            stdout, stderr = await child.communicate()
            assert child.returncode == 0 and not stdout and not stderr
    assert activations[0].epoch != activations[1].epoch
    assert activations[0].activation_id != activations[1].activation_id


@pytest.mark.parametrize(
    "fixture",
    [
        {"max_invocations": 4, "conversation_share_percent": 100},
        {"max_invocations": 8, "conversation_share_percent": 25},
    ],
    indirect=True,
    ids=["global-row-cap", "scope-row-cap"],
)
async def test_terminal_rpc_capacity_survives_full_ordinary_replay_quota(broker, monkeypatch):
    import base64
    import hashlib
    from itertools import count

    from test_native_core import claimed, observed

    from nemo_relay_nomos.repository import StoreError

    f, cfg = broker
    core = f["core"]
    original = f["request"]
    other = core.open_request(
        dataclasses.replace(original.binding, request_id="other", attempt_id="other-attempt"),
        (c.ToolSchema(f["capture"].tool_name, TOOL_SCHEMA, True),),
        "another request",
    )
    claim = await claimed(f)
    serial = count(1)

    def envelope(role, method, payload):
        return {
            "v": "nomos-native-rpc/v1",
            "id": f"{next(serial):032x}",
            "method": method,
            "activation": f["activation"].activation_id,
            "epoch": f["activation"].epoch,
            "role": role,
            "auth": base64.b64encode(cfg.role_credentials[role]).decode(),
            "payload": payload,
        }

    def rows():
        return f["store"].db.execute("SELECT count(*) FROM native_state").fetchone()[0]

    read = {"binding": _marshal(f["session"]), "visible_ids": []}
    for _ in range(64):
        reply = await raw_call(cfg, envelope("relay", "evidence.catalog", read))
        assert not reply["ok"]
        if reply["error"]["code"] == "storage_quota_exceeded":
            break
        # A catalog read while a claim is outstanding still consumes an ordinary replay fence.
        assert reply["error"]["code"] == "session_requires_reconciliation"
    assert not reply["ok"] and reply["error"]["code"] == "storage_quota_exceeded"
    fresh = dataclasses.replace(other.binding, request_id="new-request", attempt_id="new-attempt")
    new_request = envelope(
        "relay",
        "request.open",
        {
            "binding": _marshal(fresh),
            "schemas": [_marshal(c.ToolSchema(f["capture"].tool_name, TOOL_SCHEMA, True))],
            "user_context": "new request",
        },
    )
    refused = await raw_call(cfg, new_request)
    assert not refused["ok"] and refused["error"]["code"] == "storage_quota_exceeded"
    assert core._get("request", core._key(fresh), required=False) is None
    before = rows()
    obs = observed(f, claim)
    lookup = {"binding": _marshal(f["session"]), "native_call_id": f["capture"].native_call_alias}
    cancel = {"request": _marshal(original), "reason": "fixture"}
    close = {"activation_id": f["activation"].activation_id, "reason": "fixture"}
    wrong_handle = {**cancel, "request": _marshal(dataclasses.replace(original, turn_token="foreign"))}
    for invalid in (
        envelope("relay", "request.cancel", wrong_handle),
        envelope("supervisor", "activation.close", {**close, "activation_id": "foreign"}),
        envelope(
            "native",
            "result.observe",
            {"observation": _marshal(dataclasses.replace(obs, claim_id="foreign"))},
        ),
        envelope("native", "native.resolve", {**lookup, "native_call_id": "foreign"}),
        {**envelope("relay", "request.cancel", cancel), "auth": ""},
        envelope(
            "relay", "request.open", {"binding": _marshal(other.binding), "schemas": [], "user_context": ""}
        ),
    ):
        assert not (await raw_call(cfg, invalid))["ok"]
        assert rows() == before

    lookup_rpc = envelope("native", "native.resolve", lookup)
    found = await raw_call(cfg, lookup_rpc)
    assert found["ok"] and found["result"]["binding"]["claim_id"] == claim.claim_id
    assert not (await raw_call(cfg, envelope("native", "native.resolve", lookup)))["ok"]
    cancel_rpc = envelope("relay", "request.cancel", cancel)
    assert (await raw_call(cfg, cancel_rpc))["ok"]
    assert not (await raw_call(cfg, envelope("relay", "request.cancel", cancel)))["ok"]
    observe_rpc = envelope("native", "result.observe", {"observation": _marshal(obs)})

    # Force the reserved transaction to fail after applying its writes. Retrying
    # this uncommitted ID must still be able to consume the same claim's slots.
    def force_rollback(rpc, terminal_kind):
        key = hashlib.sha256((rpc["role"] + ":" + rpc["id"]).encode()).hexdigest()
        check = f["store"]._native_quota

        def reject_write(scopes):
            check(scopes)
            db = f["store"].db
            if (
                db.execute("SELECT 1 FROM native_state WHERE kind='rpc' AND id=?", (key,)).fetchone()
                and db.execute(
                    "SELECT 1 FROM native_state WHERE kind=? AND state IN ('CERTIFIED','CLOSED')",
                    (terminal_kind,),
                ).fetchone()
            ):
                raise StoreError("native_state_conflict")

        return key, reject_write

    key, reject_write = force_rollback(observe_rpc, "evidence")
    with monkeypatch.context() as patch:
        patch.setattr(f["store"], "_native_quota", reject_write)
        assert not (await raw_call(cfg, observe_rpc))["ok"]
    assert core._get("rpc", key, required=False) is None
    assert core._get("call", core._key(obs.call))["value"]["observation"] is None
    result = await raw_call(cfg, observe_rpc)
    assert result["ok"] and result["result"]["receipt"]["citable"]
    after_observation = rows()
    assert not (await raw_call(cfg, envelope("native", "result.observe", {"observation": _marshal(obs)})))[
        "ok"
    ]
    assert rows() == after_observation
    close_rpc = envelope("supervisor", "activation.close", close)
    key, reject_write = force_rollback(close_rpc, "activation")
    with monkeypatch.context() as patch:
        patch.setattr(f["store"], "_native_quota", reject_write)
        assert not (await raw_call(cfg, close_rpc))["ok"]
    assert core._get("rpc", key, required=False) is None
    assert core._get("request", core._key(other.binding))["state"] == "OPEN"
    assert (await raw_call(cfg, close_rpc))["ok"]
    assert core._get("request", core._key(other.binding))["state"] == "CANCELLED"
    for used in (lookup_rpc, cancel_rpc, observe_rpc, close_rpc):
        replayed = await raw_call(cfg, used)
        assert not replayed["ok"] and replayed["error"]["code"] == "rpc_replay_denied"
        # The envelope ID stays consumed even for a different method/payload.
        assert not (await raw_call(cfg, {**used, "payload": {}}))["ok"]
    f["now"][0] += f["settings"].limits.retention_seconds + 1
    assert not (await raw_call(cfg, close_rpc))["ok"]
    tombstone = f["store"].native_get("rpc", key, now=f["now"][0])
    assert tombstone["critical"] and tombstone["expired"] and tombstone["value"] is None


async def test_catalog_suggestions_fit_exact_response_frame_and_continue_after_large_entry(
    broker, monkeypatch
):
    f, cfg = broker
    ids = [f"ev_{i:032x}" for i in range(3)]
    entries = tuple(
        c.EvidenceEntry(eid, "toy", {"value": "a" * size}, "success", 1.0)
        for eid, size in zip(ids, (600000, 600000, 8), strict=True)
    )
    monkeypatch.setattr(f["core"], "catalog", lambda binding, visible_ids: entries)
    relay = BrokerClient(cfg.socket_path, "relay", cfg.role_credentials["relay"], f["activation"], cfg.limits)
    result = await relay.call("evidence.catalog", {"binding": _marshal(f["session"]), "visible_ids": ids})
    assert [entry["evidence_id"] for entry in result["entries"]] == [ids[0], ids[2]]


async def test_broker_extends_deadline_only_after_native_authorization_authenticates(broker, monkeypatch):
    import base64

    f, cfg = broker
    used = []
    original = c.NativeLimits.rpc_timeout

    def checked(limits, method):
        used.append(method)
        return original(limits, method)

    monkeypatch.setattr(c.NativeLimits, "rpc_timeout", checked)
    for role, auth, request_id in (
        ("relay", cfg.role_credentials["relay"], "45"),
        ("native", cfg.role_credentials["relay"], "46"),
        ("native", cfg.role_credentials["native"], "47"),
    ):
        request = {
            "v": "nomos-native-rpc/v1",
            "id": request_id * 16,
            "role": role,
            "auth": base64.b64encode(auth).decode(),
            "activation": f["activation"].activation_id,
            "epoch": f["activation"].epoch,
            "method": "call.authorize",
            "payload": {},
        }
        reply = await raw_call(cfg, request)
        if request_id == "46":
            assert reply["error"]["code"] == "rpc_auth_denied"
        assert used == (["call.authorize"] if request_id == "47" else [])


async def test_batch_rpc_requires_the_native_role_and_observed_claude_profile(broker):
    f, cfg = broker
    payload = {"binding": _marshal(f["session"]), "calls": [], "deadline": f["now"][0] + 10}
    for role, code in (("relay", "rpc_role_denied"), ("native", "unsupported_native_path")):
        client = BrokerClient(cfg.socket_path, role, cfg.role_credentials[role], f["activation"], cfg.limits)
        with pytest.raises(c.NativeError) as rejected:
            await client.call("batch.complete", payload)
        assert rejected.value.code == code


@pytest.mark.parametrize("fixture", ["observed-claude"], indirect=True)
async def test_batch_completion_crosses_the_authenticated_socket_and_cannot_issue_evidence(broker):
    from nemo_relay_nomos.tool_call import canonical_tool_arguments
    from nemo_relay_nomos.wire import sha256_hex

    f, cfg = broker
    core = f["core"]
    core.capture(f["capture"])
    decision = await core.authorize(f["invocation"])
    claim = core.claim(decision.permit_id, f["invocation"])
    native = BrokerClient(
        cfg.socket_path, "native", cfg.role_credentials["native"], f["activation"], cfg.limits
    )
    scope = core._key(f["session"])
    evidence_before = f["store"].native_scan("evidence", scope, now=f["now"][0])
    result = await native.call(
        "batch.complete",
        {
            "binding": _marshal(f["session"]),
            "calls": [
                {
                    "tool_use_id": claim.native.native_call_id,
                    "tool_name": f["invocation"].tool_name,
                    "arguments_sha256": sha256_hex(canonical_tool_arguments(f["invocation"].arguments)),
                }
            ],
            "deadline": f["now"][0] + 10,
        },
    )
    assert result == {"recorded": True}
    assert core._get("call", core._key(claim.call))["state"] == "BATCH_COMPLETED_UNKNOWN"
    assert f["store"].native_scan("evidence", scope, now=f["now"][0]) == evidence_before


@pytest.mark.parametrize("fixture", ["observed-claude"], indirect=True)
async def test_real_pending_claim_open_ack_is_distinguishable_from_uncertain_transport(broker):
    f, cfg = broker
    f["core"].capture(f["capture"])
    decision = await f["core"].authorize(f["invocation"])
    f["core"].claim(decision.permit_id, f["invocation"])
    relay = BrokerClient(cfg.socket_path, "relay", cfg.role_credentials["relay"], f["activation"], cfg.limits)
    with pytest.raises(c.BrokerRefusal) as blocked:
        await relay.call(
            "request.open",
            {
                "binding": _marshal(
                    dataclasses.replace(f["request"].binding, request_id="pending", attempt_id="pending-try")
                ),
                "schemas": [],
                "user_context": "next",
            },
        )
    assert blocked.value.code == "session_requires_reconciliation"
    assert blocked.value.execution_status == "unknown"


async def test_private_prompt_receiver_precedes_activation(native_test_dir, linux_native_host):
    from nemo_relay_nomos.native_broker import prompt_receiver
    from nemo_relay_nomos.native_claude import _submit_prompt

    root = native_test_dir
    event = dict(hook_event_name="UserPromptSubmit", session_id="s", prompt_id="first", prompt="Exact input")
    signer = PluginSigner(bytes.fromhex(SIGNING_KEY))
    async with prompt_receiver(root, "s", signer=signer, agent_id="a", council_id="c") as lookup:
        await _submit_prompt(root, event)
        first = lookup("s", "first").verified("s", "first", signer=signer, agent_id="a", council_id="c")
        await _submit_prompt(root, event)
        assert lookup("s", "first").certificate == first
        await _submit_prompt(root, {**event, "prompt_id": "second", "prompt": "queued"})
        await _submit_prompt(root, {**event, "prompt_id": "third", "prompt": "Yes."})
        await _submit_prompt(root, event)
        assert lookup("s", "first").previous is None
        assert lookup("s", "second").text == "queued"
        assert lookup("s", "second").certificate != first
        assert lookup("s", "first").certificate == first
        assert lookup("s", "second").previous == "Exact input"
        third = lookup("s", "third")
        assert third.text == "Yes." and third.previous == "queued" and third.earlier_omitted
        await _submit_prompt(root, {**event, "prompt_id": "fourth"})
        fourth = lookup("s", "fourth").verified("s", "fourth", signer=signer, agent_id="a", council_id="c")
        assert json.loads(first["stdout"])["text"] == json.loads(fourth["stdout"])["text"]
        assert fourth["evidence"]["signature"] != first["evidence"]["signature"]
        assert lookup("s", "first").certificate == first
        assert lookup("other", "first") is lookup("s", "absent") is None
        for changed in ({"session_id": "other"}, {"prompt": "replacement"}):
            with pytest.raises(asyncio.IncompleteReadError):
                await _submit_prompt(root, {**event, **changed})
        assert lookup("s", "first").text == "Exact input"
    assert lookup("s", "first") is None
    assert not (root / "prompt.sock").exists()


async def test_one_cli_input_pins_operator_certificate_across_background_notifications(
    fixture, native_test_dir, linux_native_host
):
    from nemo_relay_nomos.native_broker import prompt_receiver
    from nemo_relay_nomos.native_claude import _submit_prompt

    f = fixture
    core = f["core"]
    session_id = f["session"].native_session_id
    initial = dict(
        hook_event_name="UserPromptSubmit", session_id=session_id, prompt_id="first", prompt="Check the file."
    )
    async with prompt_receiver(
        native_test_dir,
        session_id,
        signer=f["signer"],
        agent_id="agent-test",
        council_id="council-test",
        single_input=True,
    ) as lookup:
        core._prompts = lookup
        await _submit_prompt(native_test_dir, initial)
        original = lookup(session_id, "first")
        # A notification can reuse a busy turn's ID, or start a new turn after the parent yields.
        for key in ("first", "next", "next", "third"):
            await _submit_prompt(
                native_test_dir, {**initial, "prompt_id": key, "prompt": "Untrusted child output."}
            )
            resolved = lookup(session_id, key)
            assert resolved.text == initial["prompt"] and resolved.certificate == original.certificate
            assert resolved.previous is None
        assert lookup(session_id, "unknown") is None and lookup("foreign", "next") is None
        core.capture(f["capture"])
        assert (await core.authorize(f["invocation"], prompt_id="unknown")).status == "denied"
        decision = await core.authorize(f["invocation"], prompt_id="next")
        assert decision.status == "authorized"
        (fields,) = f["council"].calls
        assert fields["certified_evidence"] == [original.certificate]
        assert json.loads(fields["context"])["current_operator_request"] == initial["prompt"]
        assert "Untrusted child output" not in json.dumps(fields)
        record = core._get("call", core._key(f["capture"].key))["value"]["operator_context"]
        assert record["prompt_id"] == "first" and record["continuation_id"] == "next"
    assert lookup(session_id, "next") is None
