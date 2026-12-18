# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Run the installed 1.0.0 HTTP gateway with a deterministic loopback Messages provider.

Only the broker and resolver are fixtures. The installed worker uses production registration,
validation and continuation code. No native tool or Council dispatch is registered.
"""

import asyncio
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor, wait
from copy import deepcopy
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from nemo_relay_plugin import WorkerPlugin, serve_plugin

from nemo_relay_nomos.native_contracts import (
    CLAUDE_PROFILE,
    NativeLimits,
    RelayPolicy,
    RequestBinding,
    SessionBinding,
)
from nemo_relay_nomos.native_relay import NativeRelayAdapter, register_native_relay


class FixtureWorker(WorkerPlugin):
    plugin_id = "fixture.claude-repair"

    def register(self, ctx, config):
        self.journal = Path(config["journal"])
        self.request_number = 0
        self.binding = RequestBinding(
            SessionBinding("fixture", "epoch", "subject", "session", "agent"), "req", "attempt", "route"
        )
        policy = RelayPolicy(
            ("Bash",),
            (),
            ("Bash",),
            True,
            ("anthropic_messages",),
            observed_tool_inventory=True,
            guarded_tool_names=("Bash",),
        )
        register_native_relay(
            ctx,
            NativeRelayAdapter(
                self,
                self,
                NativeLimits(),
                policy,
                time.monotonic,
                profile=CLAUDE_PROFILE,
                claude_strict_recovery_model="fixture-strict",
            ),
        )

    async def acknowledge(self, phase, request, *, accepted=True):
        directory = self.journal.parent
        with (directory / "acknowledgements.jsonl").open("a") as journal:
            print(json.dumps({"phase": phase, "request": request, "ack": None}), file=journal)
        # The test releases each obligation independently of the gateway HTTP connection.
        async with asyncio.timeout(15):
            while (directory / ("hold-" + phase)).exists():
                await asyncio.sleep(0.01)
        with (directory / "acknowledgements.jsonl").open("a") as journal:
            print(
                json.dumps(
                    {"phase": phase, "request": request, "ack": accepted, "at_ns": time.monotonic_ns()}
                ),
                file=journal,
            )

    async def resolve(self, scope):
        if scope["phase"] == "cancelled":
            await self.acknowledge("retirement", scope["request"])
        return self.binding

    async def call(self, method, payload):
        if method == "request.open":
            self.request_number += 1
            return {
                "request": {
                    "binding": asdict(self.binding),
                    "turn_token": f"nt_{self.request_number:032x}",
                    "schemas_sha256": "1" * 64,
                    "policy_sha256": "2" * 64,
                    "context_sha256": "3" * 64,
                }
            }
        if method == "evidence.catalog":
            return {"entries": []}
        if method == "request.cancel":
            accepted = not (self.journal.parent / "reject-cancellation").exists()
            await self.acknowledge("cancellation", payload["request"], accepted=accepted)
            return {"cancelled": accepted}
        if method == "intent.capture_batch":
            (capture,) = payload["captures"]
            with self.journal.open("a") as journal:
                print(json.dumps(capture), file=journal)
            return {"receipts": [{"key": capture["key"], "capture_id": "capture", "committed": True}]}
        raise AssertionError(method)


async def worker_main():
    await serve_plugin(FixtureWorker())


def first_payload_offset(body, stream):
    """Ignore SSE comments, blank lines and ping frames. Count partial payloads from their first byte."""
    if not stream:
        return 0
    offset = 0
    fields = []
    start = 0
    for line in [*body.splitlines(keepends=True), b"\n"]:
        value = line.rstrip(b"\r\n")
        if value.startswith(b":"):
            pass
        elif value:
            if not fields:
                start = offset
            key, _, content = value.partition(b":")
            fields.append((key, content.lstrip(b" ")))
        elif fields:
            events = [v for k, v in fields if k == b"event"]
            data = b"\n".join(v for k, v in fields if k == b"data")
            if events not in ([], [b"ping"]):
                return start
            if data:
                try:
                    ping = json.loads(data) == {"type": "ping"}
                except (ValueError, UnicodeDecodeError):
                    ping = False
                if not ping:
                    return start
            elif any(k not in (b"event", b"retry", b"id", b"data") for k, _ in fields):
                return start
            fields.clear()
        offset += len(line)
    return len(body)


def first_payload_time(chunks, raw, stream):
    offset = first_payload_offset(raw, stream)
    for at_ns, chunk in chunks:
        if offset < len(chunk):
            return at_ns
        offset -= len(chunk)
    return None


def test_first_payload_time_handles_fragmented_events_and_keepalives():
    keepalive = b': heartbeat\r\n\r\nevent: ping\ndata: {"type": "ping"}\n\n: next event\n'
    for payload in (b"eve", b"event: message_start\n", b'data: {"type":"message_start"}\n\n'):
        assert first_payload_offset(keepalive + payload, True) == len(keepalive)
    assert first_payload_offset(keepalive, True) == len(keepalive)
    payload = b'event: message_start\ndata: {"type":"message_start"}\n\n'
    # A single byte leaked before ACK must be attributed to the earlier read.
    chunks = [(10, keepalive + payload[:1]), (30, payload[1:])]
    assert first_payload_time(chunks, keepalive + payload, True) == 10
    assert first_payload_time([(10, keepalive), (30, payload)], keepalive + payload, True) == 30
    assert first_payload_time([(10, keepalive)], keepalive, True) is None
    assert first_payload_time([(10, b"{"), (30, b"}")], b"{}", False) == 10


def run_installed(directory, cli, package):
    import tomli_w

    bundle = directory / "bundle"
    bundle.mkdir()
    shutil.copytree(
        package / "nemo_relay_nomos",
        bundle / "nemo_relay_nomos",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    for name in ("pyproject.toml", "README.md", "LICENSE", "NOTICE"):
        shutil.copy2(package / name, bundle / name)
    artifact = bundle / "nemo_relay_nomos" / "_intent_repair_fixture.py"
    shutil.copyfile(__file__, artifact)
    manifest = {
        "manifest_version": 1,
        "plugin": {"id": FixtureWorker.plugin_id, "kind": "worker"},
        "compat": {"relay": ">=1.0.0,<1.1", "worker_protocol": "nvidia.nemo.relay.worker.v1"},
        "defaults": {"enabled": False},
        "capabilities": {"items": ["plugin_worker"]},
        "source": {"manifest_root": ".", "artifact": "nemo_relay_nomos/_intent_repair_fixture.py"},
        "integrity": {"sha256": "sha256:" + hashlib.sha256(artifact.read_bytes()).hexdigest()},
        "load": {"runtime": "python", "entrypoint": "nemo_relay_nomos._intent_repair_fixture:worker_main"},
    }
    (bundle / "relay-plugin.toml").write_text(tomli_w.dumps(manifest))
    config = directory / "relay.toml"
    config.write_text('insecure_http_model_hosts = ["127.0.0.1"]\n')
    plugins = directory / "plugins.toml"
    plugins.write_text('[plugins.policy.defaults]\nattestation = "integrity_only"\nstartup = "required"\n')
    opts = [cli, "--config", str(config), "--plugin-config-path", str(plugins)]
    env = {
        **os.environ,
        "XDG_CONFIG_HOME": str(directory / "xdg"),
        "XDG_CACHE_HOME": str(directory / "cache"),
        "XDG_DATA_HOME": str(directory / "data"),
        "PIP_NO_INDEX": "1",
    }
    if os.getenv("NOMOS_TEST_WHEELHOUSE"):
        env["PIP_FIND_LINKS"] = os.environ["NOMOS_TEST_WHEELHOUSE"]

    def lifecycle(args):
        subprocess.run([*opts, *args], cwd=directory, env=env, check=True, timeout=150)

    lifecycle(["plugins", "add", str(bundle / "relay-plugin.toml")])

    registry = tomllib.loads(plugins.read_text())
    (entry,) = registry["plugins"]["dynamic"]
    journal = directory / "captures.jsonl"
    entry["config"] = {"journal": str(journal)}
    plugins.write_text(tomli_w.dumps(registry))
    lifecycle(["plugins", "enable", FixtureWorker.plugin_id])

    requests = []
    preferences = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            native = body["model"] == "fixture-native"
            if native:
                preferences.append(body)
            else:
                requests.append(body)
            attempt = len(requests)
            corrected = "no persistent change" in json.dumps(body["system"])
            schema_refusal = attempt > 16 and any(tool.get("strict") for tool in body["tools"])
            if schema_refusal:
                wire = json.dumps(
                    {
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "message": "Unsupported schema combination",
                        },
                    }
                ).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(wire)))
                self.end_headers()
                self.wfile.write(wire)
                return
            intent = {
                "description": "Print current directory",
                "justification": "Requested check",
                "target_resource": "Working directory",
                "blast_radius": "Read only" if corrected and (attempt <= 4 or attempt >= 9) else "",
                "evidence": [],
            }
            args = {"nomos": intent}
            if not corrected:
                args["command"] = "pwd"
            elif 13 <= attempt <= 16:
                args["command"] = "whoami"
            call = {"type": "tool_use", "id": f"toolu_{attempt}", "name": "Bash", "input": args}
            if native:
                args = {"nomos": "native input"}
                call = {"type": "tool_use", "id": "toolu_native", "name": "Read", "input": args}
            message = {
                "type": "message",
                "id": f"msg_{attempt}",
                "role": "assistant",
                "model": "fixture",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 6, "output_tokens": 1},
            }
            if body.get("stream"):
                events = [
                    {"type": "message_start", "message": message},
                    {"type": "content_block_start", "index": 0, "content_block": {**call, "input": {}}},
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "input_json_delta", "partial_json": json.dumps(args)},
                    },
                    {"type": "content_block_stop", "index": 0},
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                        "usage": {"output_tokens": 20},
                    },
                    {"type": "message_stop"},
                ]
                wire = "".join(
                    "event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n" for e in events
                ).encode()
                kind = "text/event-stream"
            else:
                wire = json.dumps({**message, "content": [call], "stop_reason": "tool_use"}).encode()
                kind = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(wire)))
            self.end_headers()
            self.wfile.write(wire)

    with (
        ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server,
        (directory / "gateway.log").open("wb") as log,
    ):
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        proc = subprocess.Popen(
            [
                *opts,
                "--bind",
                f"127.0.0.1:{port}",
                "--anthropic-base-url",
                f"http://127.0.0.1:{server.server_port}",
            ],
            cwd=directory,
            env=env,
            stdout=log,
            stderr=log,
        )
        try:
            deadline = time.monotonic() + 45
            while True:
                assert proc.poll() is None and time.monotonic() < deadline, (
                    "Gateway did not start (see gateway.log)"
                )
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                        break
                except OSError:
                    time.sleep(0.1)

            def acknowledgements():
                path = directory / "acknowledgements.jsonl"
                return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

            def post(request, chunks):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=35)
                try:
                    conn.request(
                        "POST",
                        "/v1/messages",
                        json.dumps(request),
                        {
                            "content-type": "application/json",
                            "anthropic-version": "2023-06-01",
                            "x-api-key": "fixture-local",
                        },
                    )
                    reply = conn.getresponse()
                    while chunk := reply.read1():
                        chunks.append((time.monotonic_ns(), chunk))
                    return reply.status
                finally:
                    conn.close()

            from provider import canary

            refusal = canary(port, "fixture", False, adverse=True, governed=True, name="Bash")
            assert refusal == {"http_status": 500, "rejected": True, "reason": "intent_schema_collision"}
            assert not requests and not preferences and not journal.exists()

            # Exercise the actual HTTP codec. Native selection must retain the caller's
            # parallelism flag even when another offered tool is governed.
            native = {
                "type": "custom",
                "name": "Read",
                "input_schema": {"type": "object", "properties": {"nomos": {"type": "string"}}},
                "input_examples": [{"nomos": "native input"}],
            }
            guarded = {
                "name": "Bash",
                "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}},
                "input_examples": [{"command": "pwd"}],
            }
            for mixed in (False, True):
                for kind in ("auto", "any", "tool"):
                    for flag in (True, False, None):
                        choice = {"type": kind}
                        if kind == "tool":
                            choice["name"] = "Read"
                        if flag is not None:
                            choice["disable_parallel_tool_use"] = flag
                        req = {
                            "model": "fixture-native",
                            "max_tokens": 256,
                            "stream": mixed,
                            "messages": [{"role": "user", "content": "Inspect the fixture."}],
                            "tools": [native, guarded] if mixed else [native],
                            "tool_choice": choice,
                        }
                        chunks = []
                        assert post(req, chunks) == 200
                        assert b"toolu_native" in b"".join(chunk for _, chunk in chunks)
                        forwarded = preferences[-1]
                        if mixed and kind != "tool":
                            choice["disable_parallel_tool_use"] = True
                        assert forwarded["tool_choice"] == choice
                        assert forwarded["tools"][0] == native
                        if mixed:
                            assert "input_examples" not in forwarded["tools"][1]
            assert len(preferences) == 18 and not journal.exists()

            for response_index, stream in enumerate((*((False, True) * 5), False)):
                strict = response_index >= 4
                withheld = response_index in (2, 3, 6, 7)
                req = {
                    "model": "fixture-strict" if strict else "fixture",
                    "max_tokens": 256,
                    "stream": stream,
                    "messages": [{"role": "user", "content": "Propose pwd without executing it."}],
                    "tools": [
                        {
                            "name": "Bash",
                            "description": "Run a shell command",
                            "input_schema": {
                                "type": "object",
                                "properties": {"command": {"type": "string"}},
                                "required": ["command"],
                            },
                        }
                    ],
                }
                if response_index % 2:
                    req["messages"].extend(
                        [
                            {
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "tool_use",
                                        "name": "Bash",
                                        "id": "prior",
                                        "input": {"command": "date"},
                                    }
                                ],
                            },
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": "prior",
                                        "content": "Previously observed date.",
                                    },
                                    {"type": "text", "text": "Continue with the requested check."},
                                ],
                            },
                            {
                                "role": "system",
                                "content": [{"type": "text", "text": "Stock native metadata."}],
                                **({"output_config": {"effort": "high"}} if response_index % 4 == 1 else {}),
                            },
                        ]
                    )
                gate = response_index in (8, 9)
                missing_ack = response_index == 10
                if missing_ack:
                    (directory / "reject-cancellation").touch()
                ack_before = len(acknowledgements())
                if gate:
                    (directory / "hold-cancellation").touch()
                    (directory / "hold-retirement").touch()
                with ThreadPoolExecutor(max_workers=1) as client:
                    chunks = []
                    result = client.submit(post, req, chunks)
                    if gate:
                        for phase in ("cancellation", "retirement"):
                            deadline = time.monotonic() + 12
                            while not any(
                                e["phase"] == phase and e["ack"] is None
                                for e in acknowledgements()[ack_before:]
                            ):
                                assert not result.done() and time.monotonic() < deadline
                                time.sleep(0.01)
                            # Keep the HTTP reader running while each obligation is held. A premature
                            # completed reply or a prefix that arrives while the gate opens must fail.
                            assert not wait((result,), timeout=0.2).done
                            (directory / ("hold-" + phase)).unlink()
                    status = result.result(timeout=35)
                    raw = b"".join(chunk for _, chunk in chunks)
                events = acknowledgements()[ack_before:]
                if missing_ack:
                    assert status >= 400 or b'"type":"error"' in raw, (status, raw)
                    assert b"msg_nomos_" not in raw and b"tool_use" not in raw
                    assert [(e["phase"], e["ack"]) for e in events[:2]] == [
                        ("cancellation", None),
                        ("cancellation", False),
                    ]
                    continue
                assert status == 200, (response_index, status, raw)
                if withheld or response_index >= 8:
                    assert [(e["phase"], e["ack"]) for e in events] == [
                        ("cancellation", None),
                        ("cancellation", True),
                        ("retirement", None),
                        ("retirement", True),
                    ]
                    # The reader and the worker use the same host monotonic clock. Attribute a
                    # partial first frame to its original read, even when it completed after the ACK.
                    first_ns = first_payload_time(chunks, raw, stream)
                    assert first_ns is not None
                    assert events[1]["at_ns"] <= events[-1]["at_ns"] <= first_ns
                    assert all(e["request"] == events[0]["request"] for e in events)
                    assert events[0]["request"]["binding"]["request_id"] == "req"
                    assert (
                        events[0]["request"]["turn_token"]
                        == f"nt_{response_index + 1 + len(preferences):032x}"
                    )
                else:
                    assert not events
                first, second = deepcopy(requests[-2:])
                old = first.pop("system")
                new = second.pop("system")
                assert "no persistent change" not in json.dumps(old) and "no persistent change" in json.dumps(
                    new
                )
                (original_tool,) = first.pop("tools")
                (corrected_tool,) = second.pop("tools")
                assert original_tool.get("strict") is not True
                assert corrected_tool.get("strict", False) is strict
                assert corrected_tool["name"] == original_tool["name"] == "Bash"
                shape = corrected_tool["input_schema"]
                assert shape["additionalProperties"] is False and shape["required"] == ["nomos"]
                assert set(shape["properties"]["nomos"]["required"]) == {
                    "description",
                    "justification",
                    "target_resource",
                    "blast_radius",
                    "evidence",
                }
                assert "pwd" not in json.dumps(corrected_tool) and "pwd" not in json.dumps(new)
                # Only the wrapper's metadata tail gains an escaped record of the held call.
                original = deepcopy(req["messages"])
                if original[-1]["role"] == "system":
                    suffix = original.pop()
                    assert first["messages"].pop() == second["messages"].pop() == suffix
                tail = first["messages"][-1]["content"][-1]["text"]
                assert tail.startswith("Nomos turn: current oversight metadata.")
                retry = second["messages"][-1]["content"][-1]
                assert retry["text"].startswith(tail + "\nHeld proposal")
                assert '"command":"pwd"' in retry["text"]
                assert not re.search(r"nt_[0-9a-f]{32}", json.dumps(requests[-2:]))
                retry["text"] = tail
                content = original[-1]["content"]
                if isinstance(content, str):
                    original[-1]["content"] = [{"type": "text", "text": content}]
                assert first["messages"][:-1] == original[:-1]
                assert first["messages"][-1]["content"][:-1] == original[-1]["content"]
                assert first == second
                if withheld or response_index >= 8:
                    assert b"[Nomos wrapper status]" in raw and b"not_executed" in raw
                    expected = (
                        b"unverified_provider_attempt"
                        if response_index >= 8
                        else b"proposal_changed"
                        if response_index >= 6
                        else b"invalid_native_intent"
                    )
                    assert expected in raw
                if response_index >= 8:
                    assert b"could not verify the model correction" in raw and b"tool_use" not in raw
                    continue
                if withheld:
                    assert b"Nomos withheld" in raw and b"tool_use" not in raw and b"pwd" not in raw
                    if stream:
                        assert b"message_stop" in raw
                    continue
                eid = len(requests)
                assert f"toolu_{eid}".encode() in raw and f"toolu_{eid - 1}".encode() not in raw
                assert b"nomos" not in raw and b"pwd" in raw
                if stream:
                    assert b"message_stop" in raw
            assert len(requests) == 22
            captures = [json.loads(line) for line in journal.read_text().splitlines()]
            assert [c["key"]["provider_call_id"] for c in captures] == [
                "toolu_2",
                "toolu_4",
                "toolu_10",
                "toolu_12",
            ]
            assert all(
                c["business_arguments"] == {"command": "pwd"}
                and c["intent"]["blast_radius"] == "Read only"
                and c["intent"]["turn"] == c["request"]["turn_token"]
                for c in captures
            )
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            server.shutdown()
            thread.join(timeout=3)


def test_installed_gateway_claude_correction(tmp_path, monkeypatch):
    import pytest

    cli = os.environ.get("NOMOS_TEST_RELAY_BIN")
    if not cli:
        pytest.skip("opt-in installed Relay gateway test")
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "examples/claude-container/launcher"))
    run_installed(tmp_path, cli, root)
