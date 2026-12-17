# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Owned Codex adapter checks; independent QA suites are deliberately separate."""

from __future__ import annotations

import base64
import hashlib
import io
import json
from dataclasses import asdict, replace

import pytest
from test_native_core import native_case

from nemo_relay_nomos.native_codex import codex_post, codex_pre
from nemo_relay_nomos.native_contracts import (
    CallKey,
    ExecutionContext,
    HookBinding,
    NativeLimits,
    NativeToolBinding,
    RequestBinding,
    RuntimeManifest,
    SessionBinding,
)

ROOT = "/fixture/work dir"
PROFILE = "native-codex-0.166-cooperative-v1"


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


@pytest.fixture
def binding():
    session = SessionBinding("activation", "epoch", "subject", "session", "root")
    context = ExecutionContext(ROOT, (), "a" * 64, False, "none", False, "b" * 64, "c" * 64)
    tool = NativeToolBinding(
        "mcp__nomos_toy__append", "mcp__nomos_toy__append", "b" * 64, "identity", context
    )
    return HookBinding(
        (tool,),
        session,
        RuntimeManifest("/fixture/codex", "0.166.0", "d" * 64, "linux"),
        PROFILE,
        "e" * 64,
        (tool.provider_name,),
        NativeLimits(),
    )


def event(post=False):
    result = dict(
        hook_event_name="PostToolUse" if post else "PreToolUse",
        session_id="session",
        cwd=ROOT,
        tool_name="mcp__nomos_toy__append",
        tool_input={"value": "marker"},
        tool_use_id="call-1",
        turn_id="turn",
    )
    if post:
        result["tool_response"] = {"ok": True, "written": 1}
    return result


class Broker:
    def __init__(self, binding):
        self.binding = binding
        self.calls = []
        self.native = None
        self.claim_id = None
        self.fail = None
        self.lose_claim_reply = False
        self.denied = False
        self.call_key = asdict(
            CallKey(RequestBinding(binding.session, "request", "attempt", "route"), "response", "call-1")
        )

    def remaining_request_bytes(self, method, payload):
        return self.binding.limits.rpc_bytes - len(canonical(payload).encode())

    async def call(self, method, payload):
        self.calls.append((method, payload))
        if self.fail == method:
            raise RuntimeError("credential must not escape")
        if method == "native.resolve":
            return {"binding": {"call": self.call_key, "native": self.native, "claim_id": self.claim_id}}
        if method == "call.authorize":
            return {
                "decision": {
                    "status": "denied" if self.denied else "authorized",
                    "feedback": {"reason": "Council refuses toy marker"},
                    "permit_id": None if self.denied else "permit",
                    "writ_sha256": None if self.denied else "f" * 64,
                    "guarantee_level": "cooperative",
                }
            }
        if method == "call.claim":
            self.native = payload["invocation"]["native"]
            self.claim_id = "claim"
            if self.lose_claim_reply:
                raise RuntimeError("claim reply lost")
            return {
                "claim": {
                    "claim_id": "claim",
                    "call": self.call_key,
                    "native": self.native,
                    "writ_sha256": "f" * 64,
                    "boundary": "prehook_claimed",
                }
            }
        if method == "result.observe":
            return {
                "receipt": {
                    "observation_id": "observation",
                    "evidence_id": None,
                    "evidence_status": "signed_unaccepted",
                    "captured_sha256": hashlib.sha256(
                        base64.b64decode(payload["observation"]["captured_base64"])
                    ).hexdigest(),
                    "citable": False,
                }
            }
        raise AssertionError(method)


@pytest.mark.parametrize("budget", [1, 24576])
async def test_pre_claim_before_allow(binding, budget):
    binding = replace(binding, limits=replace(binding.limits, feedback_bytes=budget))
    broker = Broker(binding)
    reply = await codex_pre(event(), binding, broker)
    assert reply.decision == "allow"
    assert [m for m, _ in broker.calls] == ["native.resolve", "call.authorize", "call.claim"]
    assert (reply.exit_code, reply.stdout, reply.stderr) == (0, "", "")
    invocation = broker.calls[1][1]["invocation"]
    assert invocation["arguments"] == {"value": "marker"}
    assert invocation["context"] == json.loads(canonical(asdict(binding.tool_bindings[0].context)))


async def test_council_denial_is_feedback_without_claim(binding):
    broker = Broker(binding)
    broker.denied = True
    reply = await codex_pre(event(), binding, broker)
    assert reply.decision == "deny"
    assert "Council refuses toy marker" in reply.stdout
    assert [m for m, _ in broker.calls] == ["native.resolve", "call.authorize"]


@pytest.mark.parametrize("method", ["native.resolve", "call.authorize", "call.claim"])
async def test_fault_never_emits_allow(binding, method):
    broker = Broker(binding)
    broker.fail = method
    reply = await codex_pre(event(), binding, broker)
    assert reply.decision == "deny"
    assert "credential must not escape" not in reply.stdout + reply.stderr


@pytest.mark.parametrize(
    "change",
    [
        {"session_id": "other"},
        {"agent_id": "child"},
        {"tool_name": "Bash"},
        {"tool_input": {"value": "marker", "nomos": {}}},
        {"activation_id": "override"},
        {"cwd": "/elsewhere"},
        {"turn_id": ""},
        {"tool_use_id": ""},
    ],
)
async def test_bad_native_input_rejected_before_broker(binding, change):
    broker = Broker(binding)
    reply = await codex_pre(event() | change, binding, broker)
    assert reply.decision == "deny"
    assert not broker.calls


async def test_post_uses_claimed_attempt_and_honest_preview(binding):
    broker = Broker(binding)
    assert (await codex_pre(event(), binding, broker)).decision == "allow"
    reply = await codex_post(event(True), binding, broker)
    assert reply.decision == "observed"
    observation = broker.calls[-1][1]["observation"]
    assert observation["native"] == broker.native
    assert observation["claim_id"] == "claim"
    assert observation["complete"] is False
    assert observation["original_bytes"] is None
    assert observation["source"] == "codex.PostToolUse"


async def test_unclaimed_post_refuses(binding):
    broker = Broker(binding)
    assert (await codex_post(event(True), binding, broker)).decision == "deny"
    assert [m for m, _ in broker.calls] == ["native.resolve"]


async def test_enforced_refusal_precedes_activity(binding):
    broker = Broker(binding)
    assert (
        await codex_pre(event(), replace(binding, profile="native-codex-enforced-v1"), broker)
    ).decision == "deny"
    assert not broker.calls


@pytest.fixture
def launch(binding):
    from nemo_relay_nomos.native_contracts import Activation, EffectiveConfig, IsolationEvidence, LaunchSpec

    settings = {
        "profile": PROFILE,
        "acknowledge_cooperative_limits": True,
        "runtime_sha256": binding.runtime.executable_sha256,
        "hook_timeout_seconds": 30,
        "synchronous": True,
        "on_failure": "runtime_cooperative",
        "tool_bindings": json.loads(canonical([asdict(t) for t in binding.tool_bindings])),
        "unsupported_reachable": ["hosted", "grammar"],
        "relay_gateway_url": "http://127.0.0.1:8123/v1",
        "relay_registration_digest": "f" * 64,
        "native_settings": {
            "model": "toy",
            "model_provider": "nomos_relay",
            "web_search": "disabled",
            "features": {"hooks": True, "multi_agent": False, "shell_tool": False, "shell_snapshot": False},
            "model_providers": {
                "nomos_relay": {
                    "name": "Nomos Relay",
                    "base_url": "http://127.0.0.1:8123/v1",
                    "wire_api": "responses",
                    "requires_openai_auth": False,
                    "supports_websockets": False,
                    "request_max_retries": 0,
                    "stream_max_retries": 0,
                }
            },
        },
    }
    digest = hashlib.sha256(canonical(settings).encode()).hexdigest()
    config = EffectiveConfig(settings, digest, binding.supported_tools, ("hosted", "grammar"))
    isolation = IsolationEvidence(
        binding.runtime.executable_sha256, digest, ROOT, ROOT + "/r", "a" * 64, True
    )
    return LaunchSpec(
        binding.runtime,
        config,
        isolation,
        Activation("activation", "epoch", PROFILE, "cooperative"),
        replace(binding, effective_config_sha256=digest),
        ROOT,
        ROOT + "/r",
        settings["relay_gateway_url"],
        (
            "/fixture/install dir/python",
            "-m",
            "nemo_relay_nomos.native_codex",
            "--manifest",
            ROOT + "/native-manifest.json",
        ),
        ("exec", "--skip-git-repo-check", "toy prompt"),
    )


def test_capabilities_cooperative_and_exact_mismatch(launch):
    from nemo_relay_nomos.native_codex import codex_capabilities

    report = codex_capabilities(launch.runtime, launch.config, launch.isolation)
    assert report.supports_enforced is False
    assert report.predicates["failure_is_denial"] == "unsupported"
    assert report.predicates["native_id_mapping"] == "verified"
    other_platform = codex_capabilities(
        replace(launch.runtime, platform="darwin"), launch.config, launch.isolation
    )
    assert other_platform.predicates["native_id_mapping"] != "verified"
    mismatch = codex_capabilities(replace(launch.runtime, version="0.167.0"), launch.config, launch.isolation)
    assert mismatch.predicates["native_id_mapping"] != "verified"


def test_configuration_is_native_and_isolated(launch):
    import tomllib

    from nemo_relay_nomos.native_codex import codex_configuration

    config = codex_configuration(launch)
    assert config.argv[0] == launch.runtime.executable
    assert tuple(config.argv[1:]) == launch.cli_args
    content = tomllib.loads(config.files[ROOT + "/codex-home/config.toml"])
    assert content["features"]["hooks"] is True
    assert content["features"]["shell_tool"] is False
    assert content["model_providers"]["nomos_relay"]["base_url"] == launch.gateway_url
    hooks = json.loads(config.files[ROOT + "/codex-home/hooks.json"])
    assert set(hooks["hooks"]) == {"PreToolUse", "PostToolUse"}
    import shlex

    for name, verb in (("PreToolUse", "pre"), ("PostToolUse", "post")):
        entry = hooks["hooks"][name][0]["hooks"][0]
        assert type(entry["timeout"]) is int and entry["timeout"] == 30
        command = entry["command"]
        assert shlex.split(command) == [*launch.hook_command, verb]

    assert config.child_environ["XDG_RUNTIME_DIR"] == launch.runtime_dir
    assert config.child_environ["CODEX_HOME"] == ROOT + "/codex-home"
    assert config.config_sha256 == launch.config.sha256
    assert "hosted" in " ".join(config.limitations)


@pytest.mark.parametrize(
    "change",
    [
        {"activation": None},
        {"runtime_dir": "/tmp/r"},
        {"gateway_url": "http://evil.invalid"},
    ],
)
def test_invalid_launch_rejected(launch, change):
    from nemo_relay_nomos.native_codex import codex_configuration
    from nemo_relay_nomos.native_contracts import NativeError

    with pytest.raises(NativeError):
        codex_configuration(replace(launch, **change))


@pytest.mark.parametrize(
    "change",
    [
        {"cwd": ROOT + "/."},
        {"tool_input": []},
        {"duration_ms": True},
        {"duration_ms": -1},
        {"turn_id": None},
        {"tool_response": "unexpected"},
        {"hook_event_name": "PostToolUse"},
        {"model": False},
        {"tool_use_id": " "},
        {"cwd": "/tmp/unconfined"},
    ],
)
async def test_strict_event_edges_precede_rpc(binding, change):
    broker = Broker(binding)
    assert (await codex_pre(event() | change, binding, broker)).decision == "deny"
    assert not broker.calls


@pytest.mark.parametrize(
    "mutation",
    [
        lambda b: replace(b, supported_tools=()),
        lambda b: replace(b, supported_tools=b.supported_tools * 2),
        lambda b: replace(b, supported_tools=("mcp__other__tool",)),
        lambda b: replace(b, tool_bindings=b.tool_bindings * 2),
        lambda b: replace(b, runtime=replace(b.runtime, executable_sha256="BAD")),
        lambda b: replace(b, runtime=replace(b.runtime, version="0.159.2")),
        lambda b: replace(b, effective_config_sha256="BAD"),
        lambda b: replace(b, tool_bindings=(replace(b.tool_bindings[0], schema_sha256="BAD"),)),
        lambda b: replace(b, tool_bindings=(replace(b.tool_bindings[0], native_name="Bash"),)),
        lambda b: replace(
            b,
            tool_bindings=(
                replace(b.tool_bindings[0], context=replace(b.tool_bindings[0].context, pty=True)),
            ),
        ),
    ],
)
async def test_invalid_frozen_binding_never_contacts_broker(binding, mutation):
    broker = Broker(binding)
    assert (await codex_pre(event(), mutation(binding), broker)).decision == "deny"
    assert not broker.calls


class MutatingBroker(Broker):
    def __init__(self, binding, target, mutate):
        super().__init__(binding)
        self.target, self.mutate = target, mutate

    async def call(self, method, payload):
        result = await super().call(method, payload)
        return self.mutate(result) if method == self.target else result


@pytest.mark.parametrize(
    "method,mutate",
    [
        ("native.resolve", lambda r: {"binding": {}}),
        ("native.resolve", lambda r: r | {"unexpected": True}),
        ("native.resolve", lambda r: {"binding": r["binding"] | {"native": False}}),
        (
            "native.resolve",
            lambda r: {
                "binding": r["binding"]
                | {
                    "call": r["binding"]["call"]
                    | {
                        "request": r["binding"]["call"]["request"]
                        | {
                            "session": {
                                "activation_id": "forged",
                                "epoch": "epoch",
                                "subject": "subject",
                                "native_session_id": "session",
                                "native_agent_id": "root",
                            }
                        }
                    }
                }
            },
        ),
        ("call.authorize", lambda r: {"decision": r["decision"] | {"status": "allow"}}),
        ("call.authorize", lambda r: {"decision": r["decision"] | {"permit_id": None}}),
        ("call.authorize", lambda r: {"decision": r["decision"] | {"writ_sha256": "BAD"}}),
        ("call.authorize", lambda r: {"decision": r["decision"] | {"guarantee_level": "enforced"}}),
        ("call.authorize", lambda r: {"decision": r["decision"] | {"status": "denied"}}),
        ("call.claim", lambda r: {"claim": r["claim"] | {"boundary": "dispatched"}}),
        ("call.claim", lambda r: {"claim": r["claim"] | {"writ_sha256": "a" * 64}}),
        (
            "call.claim",
            lambda r: {
                "claim": r["claim"] | {"native": r["claim"]["native"] | {"invocation_attempt_id": "other"}}
            },
        ),
    ],
)
async def test_malformed_or_cross_scope_reply_never_allows(binding, method, mutate):
    broker = MutatingBroker(binding, method, mutate)
    assert (await codex_pre(event(), binding, broker)).decision == "deny"


async def test_replay_pre_and_cross_native_post_refused(binding):
    broker = Broker(binding)
    assert (await codex_pre(event(), binding, broker)).decision == "allow"
    before = len(broker.calls)
    replay = await codex_pre(event(), binding, broker)
    reason = json.loads(json.loads(replay.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    assert replay.decision == "deny" and reason["execution_status"] == "unknown"
    assert [method for method, _ in broker.calls[before:]] == ["native.resolve"]
    broker.native = broker.native | {"native_call_id": "other"}
    assert (await codex_post(event(True), binding, broker)).decision == "deny"


@pytest.mark.parametrize("budget", [24, 300])
async def test_bounded_deny_handles_large_unicode(binding, budget):
    binding = replace(binding, limits=replace(binding.limits, feedback_bytes=budget))
    broker = MutatingBroker(
        binding,
        "call.authorize",
        lambda r: {
            "decision": {
                "status": "denied",
                "permit_id": None,
                "writ_sha256": None,
                "guarantee_level": "cooperative",
                "feedback": {"reason": "拒否" * 1000, "authorization": "secret"},
            }
        },
    )
    reply = await codex_pre(event(), binding, broker)
    assert reply.decision == "deny"
    assert len((reply.stdout + reply.stderr).encode()) <= budget
    assert "secret" not in reply.stdout + reply.stderr


async def test_denial_redacts_nested_secret_fields(binding):
    broker = MutatingBroker(
        binding,
        "call.authorize",
        lambda r: {
            "decision": {
                "status": "denied",
                "permit_id": None,
                "writ_sha256": None,
                "guarantee_level": "cooperative",
                "feedback": {
                    "reason": "full guidance",
                    "array": [{"access-token": "secret"}],
                    "permissions": ["read"],
                },
            }
        },
    )
    reply = await codex_pre(event(), binding, broker)
    assert "full guidance" in reply.stdout and "permissions" in reply.stdout
    assert "secret" not in reply.stdout and "REDACTED" in reply.stdout


async def test_post_digest_mismatch_and_bad_post_event(binding):
    broker = MutatingBroker(
        binding, "result.observe", lambda r: {"receipt": r["receipt"] | {"captured_sha256": "0" * 64}}
    )
    assert (await codex_pre(event(), binding, broker)).decision == "allow"
    assert (await codex_post(event(True), binding, broker)).decision == "deny"
    assert (await codex_post(event(False), binding, broker)).decision == "deny"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), [0] * 1025, {str(k): 0 for k in range(1025)}])
async def test_json_resource_limits(binding, value):
    broker = Broker(binding)
    assert (await codex_pre(event() | {"tool_input": {"value": value}}, binding, broker)).decision == "deny"
    assert not broker.calls


def test_invalid_capability_shapes(launch):
    from nemo_relay_nomos.native_codex import codex_capabilities
    from nemo_relay_nomos.native_contracts import NativeError

    changes = [
        (replace(launch.runtime, executable="relative"), launch.config, launch.isolation),
        (replace(launch.runtime, executable_sha256="bad"), launch.config, launch.isolation),
        (launch.runtime, replace(launch.config, content={}), launch.isolation),
        (launch.runtime, launch.config, replace(launch.isolation, runtime_dir="relative/runtime")),
        (launch.runtime, launch.config, replace(launch.isolation, runtime_dir=ROOT + "/" + "x" * 100)),
        (
            launch.runtime,
            replace(launch.config, content=launch.config.content | {"hook_timeout_seconds": True}),
            launch.isolation,
        ),
    ]
    for runtime, config, isolation in changes:
        with pytest.raises(NativeError):
            codex_capabilities(runtime, config, isolation)


@pytest.mark.parametrize(
    "change,predicate",
    [
        ({"native_settings": {}}, "managed_relay_capture"),
        ({"native_settings": {"model": "toy", "features": []}}, "managed_relay_capture"),
        ({"acknowledge_cooperative_limits": False}, "scratch_path_conformance"),
        ({"runtime_sha256": "0" * 64}, "scratch_path_conformance"),
        ({"tool_bindings": []}, "native_id_mapping"),
        ({"synchronous": False}, "synchronous_hook"),
        ({"hook_timeout_seconds": 1}, "synchronous_hook"),
    ],
)
def test_capability_nonverified_config_mismatch(launch, change, predicate):
    from nemo_relay_nomos.native_codex import codex_capabilities, codex_configuration
    from nemo_relay_nomos.native_contracts import NativeError

    content = launch.config.content | change
    digest = hashlib.sha256(canonical(content).encode()).hexdigest()
    spec = replace(
        launch,
        config=replace(launch.config, content=content, sha256=digest),
        binding=replace(launch.binding, effective_config_sha256=digest),
        isolation=replace(launch.isolation, config_sha256=digest),
    )
    report = codex_capabilities(spec.runtime, spec.config, spec.isolation)
    assert report.predicates[predicate] != "verified"
    with pytest.raises(NativeError):
        codex_configuration(spec)


def test_stale_config_digest_is_refused(launch):
    from nemo_relay_nomos.native_codex import codex_configuration
    from nemo_relay_nomos.native_contracts import NativeError

    changed = launch.config.content | {"hook_timeout_seconds": 31}
    with pytest.raises(NativeError):
        codex_configuration(replace(launch, config=replace(launch.config, content=changed)))


@pytest.mark.parametrize("timeout", [True, 30.0, 30.5, -1, 2**64])
def test_hooks_require_unsigned_integer_timeout(launch, timeout):
    from nemo_relay_nomos.native_codex import codex_capabilities
    from nemo_relay_nomos.native_contracts import NativeError

    content = launch.config.content | {"hook_timeout_seconds": timeout}
    digest = hashlib.sha256(canonical(content).encode()).hexdigest()
    with pytest.raises(NativeError):
        codex_capabilities(
            launch.runtime,
            replace(launch.config, content=content, sha256=digest),
            replace(launch.isolation, config_sha256=digest),
        )


@pytest.mark.parametrize(
    "change",
    [
        {"hook_command": ()},
        {"hook_command": ("relative",)},
        {"cli_args": ("--config=evil",)},
        {"cli_args": ("-c", "x=2")},
        {"scratch_root": ROOT + "/other"},
        {"binding": None},
    ],
)
def test_configuration_refuses_override_and_mismatched_binding(launch, change):
    from nemo_relay_nomos.native_codex import codex_configuration
    from nemo_relay_nomos.native_contracts import NativeError

    with pytest.raises(NativeError):
        codex_configuration(replace(launch, **change))


async def test_exact_provider_native_alias(binding):
    tool = replace(binding.tool_bindings[0], provider_name="mcp__provider__append")
    binding = replace(binding, tool_bindings=(tool,), supported_tools=(tool.provider_name,))
    broker = Broker(binding)
    assert (await codex_pre(event(), binding, broker)).decision == "allow"
    assert broker.calls[1][1]["invocation"]["tool_name"] == tool.native_name


async def test_invalid_limits_refuse_before_rpc(binding):
    broker = Broker(binding)
    for field, value in [
        ("rpc_bytes", 2097152),
        ("rpc_bytes", 64),
        ("observation_bytes", -1),
        ("rpc_seconds", 0.0),
    ]:
        altered = replace(binding, limits=replace(binding.limits, **{field: value}))
        assert (await codex_pre(event(), altered, broker)).decision == "deny"
    assert not broker.calls


@pytest.mark.parametrize(
    "is_error,outcome", [(True, "failure"), (False, "success"), (None, "success"), ("false", "unknown")]
)
async def test_native_mcp_status_observation(binding, is_error, outcome):
    from base64 import b64decode

    response = {"content": [{"type": "text", "text": "toy"}]}
    if is_error is not None:
        response["isError"] = is_error
    digest = hashlib.sha256(canonical(response).encode()).hexdigest()
    broker = MutatingBroker(
        binding, "result.observe", lambda r: {"receipt": r["receipt"] | {"captured_sha256": digest}}
    )
    assert (await codex_pre(event(), binding, broker)).decision == "allow"
    assert (
        await codex_post(event(True) | {"tool_response": response}, binding, broker)
    ).decision == "observed"
    observation = broker.calls[-1][1]["observation"]
    assert observation["outcome"] == outcome
    assert b64decode(observation["captured_base64"]) == canonical(response).encode()
    assert observation["complete"] is False


@pytest.mark.parametrize("failed", [False, True])
async def test_citable_mcp_receipt_becomes_codex_context(binding, failed):
    evidence_id = "ev_" + "8" * 32
    receipt = {"evidence_id": evidence_id, "evidence_status": "plugin_certified", "citable": True}
    broker = MutatingBroker(binding, "result.observe", lambda r: {"receipt": r["receipt"] | receipt})
    await codex_pre(event(), binding, broker)
    response = {"content": [{"type": "text", "text": "private tool content"}], "isError": failed}
    result = await codex_post(event(True) | {"tool_response": response}, binding, broker)
    assert (result.exit_code, result.stderr, result.decision) == (0, "", "observed")
    assert json.loads(result.stdout) == {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": "Nomos tool observation receipt: " + evidence_id,
        }
    }


@pytest.mark.parametrize("status", ["not_executed", "unknown"])
async def test_broker_correlation_refusal_keeps_execution_status(binding, status):
    from nemo_relay_nomos.native_contracts import NativeError

    class Refusal:
        calls = []

        async def call(self, method, payload):
            self.calls.append(method)
            raise NativeError("native_correlation_unavailable", status, "private diagnostic")

    broker = Refusal()
    reply = await codex_pre(event(), binding, broker)
    reason = json.loads(json.loads(reply.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    assert reply.decision == "deny" and reason["execution_status"] == status
    assert broker.calls == ["native.resolve"] and "private diagnostic" not in reply.stdout


async def test_lost_claim_reply_reports_unknown_without_retry(binding):
    broker = Broker(binding)
    broker.lose_claim_reply = True
    reply = await codex_pre(event(), binding, broker)
    details = json.loads(json.loads(reply.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    assert details["execution_status"] == "unknown"
    assert reply.decision == "deny" and broker.claim_id == "claim"
    assert broker.native is not None
    assert [m for m, _ in broker.calls].count("call.claim") == 1


@pytest.mark.parametrize("value", ["\ud800", {"\ud800": 1}, 10**640])
async def test_utf8_and_integer_protocol_bounds(binding, value):
    broker = Broker(binding)
    assert (await codex_pre(event() | {"tool_input": {"value": value}}, binding, broker)).decision == "deny"
    assert not broker.calls


@pytest.mark.parametrize("bounded", [False, True])
async def test_actual_broker_client_socket_seam(binding, native_test_dir, bounded):
    import asyncio
    import base64
    import os
    import struct
    import time
    from uuid import uuid4

    from nemo_relay_nomos.native_contracts import Activation
    from nemo_relay_nomos.native_rpc import BrokerClient

    parent = native_test_dir / "r"
    parent.mkdir(mode=0o700, exist_ok=True)
    parent.chmod(0o700)
    socket = parent / (uuid4().hex[:8] + ".sock")
    binding = replace(binding, limits=replace(binding.limits, rpc_bytes=2048)) if bounded else binding
    fake = Broker(binding)
    envelopes = []

    async def respond(reader, writer):
        length = struct.unpack("!I", await reader.readexactly(4))[0]
        request = json.loads(await reader.readexactly(length))
        assert await reader.read() == b""
        envelopes.append(request)
        result = await fake.call(request["method"], request["payload"])
        response = canonical(
            {"v": request["v"], "id": request["id"], "ok": True, "result": result, "error": None}
        ).encode()
        writer.write(struct.pack("!I", len(response)) + response)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(respond, path=socket)
    os.chmod(socket, 0o600)
    try:
        client = BrokerClient(
            str(socket),
            "native",
            b"generated-test-native-role",
            Activation("activation", "epoch", PROFILE, "cooperative"),
            binding.limits,
        )
        assert (await codex_pre(event(), binding, client)).decision == "allow"
        post_event = event(True)
        if bounded:
            post_event["tool_response"] = {"content": [{"type": "text", "text": "x" * 6144}]}
        deadline = time.time() + 30
        assert (await codex_post(post_event, binding, client, deadline=deadline)).decision == "observed"
        assert envelopes[-1]["payload"]["deadline"] == deadline
        record = envelopes[-1]["payload"]["observation"]
        assert record["truncated"] is bounded
        assert len(canonical(envelopes[-1]).encode()) <= binding.limits.rpc_bytes
        full = canonical(post_event["tool_response"]).encode()
        preview = base64.b64decode(record["captured_base64"])
        assert preview and full.startswith(preview)
        if bounded:
            assert len(preview) < binding.limits.rpc_bytes < len(full) <= binding.limits.observation_bytes
        assert [item["method"] for item in envelopes] == [
            "native.resolve",
            "call.authorize",
            "call.claim",
            "native.resolve",
            "result.observe",
        ]
        assert all(
            item["role"] == "native"
            and item["activation"] == "activation"
            and item["epoch"] == "epoch"
            and item["auth"] == base64.b64encode(b"generated-test-native-role").decode()
            for item in envelopes
        )
        assert len({item["id"] for item in envelopes}) == len(envelopes)
    finally:
        server.close()
        await server.wait_closed()
        socket.unlink(missing_ok=True)


def test_configuration_manifest_uses_frozen_operator_shape(launch):
    from nemo_relay_nomos.native_codex import codex_configuration

    config = codex_configuration(launch)
    manifest = json.loads(config.files[ROOT + "/native-manifest.json"])
    assert set(manifest) == {"schema_version", "kind", "launch_spec", "broker_client_file", "readiness_file"}
    assert manifest["schema_version"] == 1 and manifest["kind"] == "native-launch"
    assert manifest["launch_spec"] == json.loads(canonical(asdict(launch)))
    assert manifest["broker_client_file"] == {"file": ROOT + "/broker-native-client.json"}


def test_main_missing_manifest_is_native_deny(capsys):
    from nemo_relay_nomos.native_codex import codex_main

    assert codex_main(["pre", "--manifest", ROOT + "/absent.json"]) == 0
    captured = capsys.readouterr()
    assert_pre_denial(captured)


@pytest.fixture
def operator(launch, native_test_dir, linux_native_host):
    import socket
    import time
    from pathlib import Path

    from nemo_relay_nomos.native_codex import codex_configuration

    root = native_test_dir / "work"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    actual_root = str(root)
    tool = replace(
        launch.binding.tool_bindings[0],
        context=replace(launch.binding.tool_bindings[0].context, cwd=actual_root),
    )
    binding = replace(launch.binding, tool_bindings=(tool,))
    content = launch.config.content | {"tool_bindings": json.loads(canonical([asdict(tool)]))}
    digest = hashlib.sha256(canonical(content).encode()).hexdigest()
    config = replace(launch.config, content=content, sha256=digest)
    runtime_dir = native_test_dir / "r"
    runtime_dir.mkdir(mode=0o700, exist_ok=True)
    runtime_dir.chmod(0o700)
    runtime_path = str(runtime_dir / "native.sock")
    sock = socket.socket(socket.AF_UNIX)
    Path(runtime_path).unlink(missing_ok=True)
    sock.bind(runtime_path)
    Path(runtime_path).chmod(0o600)
    spec = replace(
        launch,
        scratch_root=actual_root,
        runtime_dir=str(runtime_dir),
        config=config,
        binding=replace(binding, effective_config_sha256=digest),
        isolation=replace(
            launch.isolation, scratch_root=actual_root, runtime_dir=str(runtime_dir), config_sha256=digest
        ),
        hook_command=(
            "/fixture/install dir/python",
            "-m",
            "nemo_relay_nomos.native_codex",
            "--manifest",
            actual_root + "/native-manifest.json",
        ),
    )
    generated = codex_configuration(spec)

    def write(path, value):
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else canonical(value))
        path.chmod(0o600)
        return path

    for path, value in generated.files.items():
        write(path, value)
    credential = write(root / "native.credential", "generated-native-role\n")
    client = {
        "schema_version": 1,
        "socket_path": runtime_path,
        "role": "native",
        "credential": {"file": str(credential)},
    }
    write(root / "broker-native-client.json", client)
    now = time.time()
    ready = {
        "schema_version": 1,
        "kind": "native-readiness",
        "activation_id": "activation",
        "epoch": "epoch",
        "route_id": "route",
        "config_sha256": digest,
        "registration_sha256": "f" * 64,
        "binding_evidence_sha256": "b" * 64,
        "gateway_canary_sha256": "c" * 64,
        "isolation_trace_sha256": "a" * 64,
        "checked_at": now - 1,
        "expires_at": now + 30,
        "ready": True,
    }
    write(root / "native-readiness.json", ready)
    try:
        yield spec, root, write, ready, client
    finally:
        sock.close()
        Path(runtime_path).unlink(missing_ok=True)


def test_main_configuration_preparation_without_sidecars(operator, capsys):
    from nemo_relay_nomos.native_codex import codex_main

    spec, root, _, _, _ = operator
    (root / "native-readiness.json").unlink()
    (root / "broker-native-client.json").unlink()
    assert codex_main(["--manifest", str(root / "native-manifest.json"), "configuration"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["config_sha256"] == spec.config.sha256
    assert (root / "codex-home/config.toml").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("command", ["pre", "post"])
def test_main_protected_hook_composition(operator, monkeypatch, capsys, command):
    import io
    import sys

    from nemo_relay_nomos import native_codex as module

    spec, root, _, _, _ = operator
    fake = Broker(spec.binding)
    if command == "post":
        import asyncio

        assert asyncio.run(codex_pre(event() | {"cwd": str(root)}, spec.binding, fake)).decision == "allow"
    seen = []

    def client(socket, role, credential, activation, limits):
        seen.append((socket, role, credential, activation))
        return fake

    monkeypatch.setattr(module, "BrokerClient", client)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.TextIOWrapper(io.BytesIO(canonical(event(command == "post") | {"cwd": str(root)}).encode())),
    )
    assert module.codex_main([command, "--manifest", str(root / "native-manifest.json")]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out == ("" if command == "pre" else "{}")
    assert seen[0][1:3] == ("native", b"generated-native-role")


@pytest.mark.parametrize(
    "change",
    [
        {"ready": False},
        {"epoch": "other"},
        {"config_sha256": "d" * 64},
        {"registration_sha256": "d" * 64},
        {"isolation_trace_sha256": "d" * 64},
        {"checked_at": 1.0, "expires_at": 2.0},
        {"expires_at": 10**20},
        {"checked_at": True},
        {"schema_version": True},
        {"unknown": 1},
    ],
)
def test_main_readiness_refusal_before_hook(operator, monkeypatch, capsys, change):
    from nemo_relay_nomos import native_codex

    _, root, write, ready, _ = operator
    monkeypatch.setattr(
        native_codex.sys,
        "stdin",
        io.TextIOWrapper(io.BytesIO(canonical(event() | {"cwd": str(root)}).encode())),
    )
    monkeypatch.setattr(
        native_codex,
        "_client",
        lambda *args: pytest.fail("readiness must be checked before reading the broker client"),
    )
    write(root / "native-readiness.json", ready | change)
    assert native_codex.codex_main(["pre", "--manifest", str(root / "native-manifest.json")]) == 0
    assert_pre_denial(capsys.readouterr())


@pytest.mark.parametrize(
    "change",
    [
        {"role": "supervisor"},
        {"schema_version": True},
        {"credential": {"value": "secret"}},
        {"socket_path": "/tmp/wrong.sock"},
        {"credential": {"file": "/tmp/secret"}},
        {"unknown": True},
    ],
)
def test_main_client_scope_refusal(operator, monkeypatch, capsys, change):
    from nemo_relay_nomos import native_codex

    _, root, write, _, client = operator
    monkeypatch.setattr(
        native_codex.sys,
        "stdin",
        io.TextIOWrapper(io.BytesIO(canonical(event() | {"cwd": str(root)}).encode())),
    )
    monkeypatch.setattr(
        native_codex,
        "BrokerClient",
        lambda *args: pytest.fail("client scope must be checked before constructing the broker client"),
    )
    write(root / "broker-native-client.json", client | change)
    assert native_codex.codex_main(["pre", "--manifest", str(root / "native-manifest.json")]) == 0
    output = capsys.readouterr()
    assert_pre_denial(output)
    assert "secret" not in output.out + output.err


@pytest.mark.parametrize(
    "arguments",
    [[], ["bogus", "--manifest", ROOT]],
)
def test_main_bad_argv_denies(arguments, capsys):
    from nemo_relay_nomos.native_codex import codex_main

    assert codex_main(arguments) == 2
    assert "allow" not in capsys.readouterr().out


def _operator_binary(operator):
    from nemo_relay_nomos.native_codex import codex_configuration

    spec, root, write, ready, client = operator
    binary = write(root / "toy-executable", "unit-only standin; never executed")
    binary.chmod(0o700)
    binary_hash = hashlib.sha256(binary.read_bytes()).hexdigest()
    runtime = replace(spec.runtime, executable=str(binary), executable_sha256=binary_hash)
    content = spec.config.content | {"runtime_sha256": binary_hash}
    digest = hashlib.sha256(canonical(content).encode()).hexdigest()
    known_session = "12345678-1234-4234-8234-123456789abc"
    spec = replace(
        spec,
        runtime=runtime,
        config=replace(spec.config, content=content, sha256=digest),
        cli_args=("exec", "--json", "--strict-config", "resume", known_session, "toy prompt"),
        isolation=replace(spec.isolation, binary_sha256=binary_hash, config_sha256=digest),
        binding=replace(
            spec.binding,
            runtime=runtime,
            effective_config_sha256=digest,
            session=replace(spec.binding.session, native_session_id=known_session),
        ),
    )
    for path, value in codex_configuration(spec).files.items():
        write(path, value)
    write(root / "native-readiness.json", ready | {"config_sha256": digest})
    return spec


def test_actual_launch_composition_uses_only_native_argv_and_explicit_env(operator, monkeypatch, capsys):
    from types import SimpleNamespace

    from nemo_relay_nomos import native_codex as module

    spec = _operator_binary(operator)
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(stdout=b"codex-cli 0.166.0\n", returncode=0)

    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setenv("NOMOS_SIGNING_KEY", "must-not-be-inherited")
    monkeypatch.setenv("NOMOS_COUNCIL_TOKEN", "must-not-be-inherited")
    assert module.codex_main(["launch", "--manifest", spec.scratch_root + "/native-manifest.json"]) == 0
    assert calls[0][0] == (spec.runtime.executable, "--version")
    assert calls[1][0] == (spec.runtime.executable, *spec.cli_args)
    assert "shell" not in calls[1][1]
    env = calls[1][1]["env"]
    assert not {"NOMOS_SIGNING_KEY", "NOMOS_COUNCIL_TOKEN"} & env.keys()
    assert env["CODEX_HOME"] == spec.scratch_root + "/codex-home"
    assert "Cooperative only" in capsys.readouterr().err


@pytest.mark.parametrize("fault", ["binary", "config", "version"])
def test_launch_refuses_changed_evidence_before_native_session(operator, monkeypatch, capsys, fault):
    from types import SimpleNamespace

    from nemo_relay_nomos import native_codex as module

    spec = _operator_binary(operator)
    _, root, write, _, _ = operator
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(stdout=b"codex-cli 0.167.0\n", returncode=0)

    monkeypatch.setattr(module.subprocess, "run", run)
    if fault == "binary":
        write(spec.runtime.executable, "changed")
    if fault == "config":
        write(root / "codex-home/config.toml", "changed = true")
    assert module.codex_main(["launch", "--manifest", str(root / "native-manifest.json")]) == 2
    assert len(calls) == (1 if fault == "version" else 0)
    assert "denied" in capsys.readouterr().err


@pytest.mark.parametrize(
    "fault",
    [
        "mode",
        "symlink",
        "parent",
        "blank-credential",
        "socket-mode",
        "bad-manifest",
        "duplicate-json",
        "nonfinite-json",
        "wrong-reference",
    ],
)
def test_protected_operator_file_rejections(operator, capsys, fault):
    from nemo_relay_nomos.native_codex import codex_main

    _, root, write, _, client = operator
    manifest = root / "native-manifest.json"
    if fault == "mode":
        manifest.chmod(0o644)
    elif fault == "symlink":
        target = root / "link.json"
        target.symlink_to(manifest)
        manifest = target
    elif fault == "parent":
        root.chmod(0o755)
    elif fault == "blank-credential":
        write(root / "native.credential", " ")
    elif fault == "socket-mode":
        from pathlib import Path

        Path(client["socket_path"]).chmod(0o666)
    elif fault == "bad-manifest":
        write(manifest, json.loads(manifest.read_text()) | {"kind": "other"})
    elif fault == "duplicate-json":
        write(manifest, '{"schema_version":1,"schema_version":1}')
    elif fault == "nonfinite-json":
        write(manifest, '{"schema_version":NaN}')
    else:
        record = json.loads(manifest.read_text())
        record["readiness_file"] = {"file": str(root / "other.json")}
        write(manifest, record)
    assert codex_main(["pre", "--manifest", str(manifest)]) == 0
    assert_pre_denial(capsys.readouterr())
    root.chmod(0o700)


@pytest.mark.parametrize(
    "args",
    [
        ("exec", "--ignore-user-config", "prompt"),
        ("exec", "--oss", "prompt"),
        ("exec", "--worktree", "prompt"),
        ("exec", "-m", "different", "prompt"),
        ("exec", "fork", "uuid", "prompt"),
        ("exec", "resume", "--last", "prompt"),
        ("exec", "resume", "12345678-1234-4234-8234-123456789abc", "prompt"),
        ("exec", "-"),
        ("review", "prompt"),
        (),
    ],
)
def test_native_argv_unknowns_and_wrong_session_refuse(launch, args):
    from nemo_relay_nomos.native_codex import codex_configuration
    from nemo_relay_nomos.native_contracts import NativeError

    with pytest.raises(NativeError):
        codex_configuration(replace(launch, cli_args=args))


def test_new_session_launch_refuses_before_activity(operator, monkeypatch, capsys):
    from nemo_relay_nomos import native_codex as module

    _, root, _, _, _ = operator
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: pytest.fail("new-session activity"))
    assert module.codex_main(["launch", "--manifest", str(root / "native-manifest.json")]) == 2
    assert "denied" in capsys.readouterr().err


def test_capability_limits_include_stable_machine_names(launch):
    from nemo_relay_nomos.native_codex import codex_capabilities

    report = codex_capabilities(launch.runtime, launch.config, launch.isolation)
    assert {"failure_is_denial", "final_input_binding", "protected_origin", "protected_signer"} <= set(
        report.limits
    )


async def test_unicode_literal_arguments_and_changed_trusted_template_preserved(binding):
    actual_cwd = ROOT + "/different-toy"
    tool = replace(
        binding.tool_bindings[0], context=replace(binding.tool_bindings[0].context, cwd=actual_cwd)
    )
    binding = replace(binding, tool_bindings=(tool,))
    broker = Broker(binding)
    arguments = {"value": 'marker 同じ\\n"; literal $(not-a-command)'}
    reply = await codex_pre(event() | {"cwd": actual_cwd, "tool_input": arguments}, binding, broker)
    assert reply.decision == "allow"
    invocation = broker.calls[1][1]["invocation"]
    assert invocation["arguments"] == arguments
    assert invocation["context"]["cwd"] == actual_cwd
    assert invocation["context"]["shell_argv"] == []


@pytest.mark.parametrize("reason", ["拒否" * 2000, '"\\\n🙂' * 600])
async def test_utf8_feedback_preserves_fitting_full_council_answer(binding, reason):
    feedback = {"status": "denied", "council": {"reasoning": reason, "guidance": ["request permission"]}}
    broker = MutatingBroker(
        binding,
        "call.authorize",
        lambda r: {
            "decision": r["decision"]
            | {"status": "denied", "permit_id": None, "writ_sha256": None, "feedback": feedback}
        },
    )
    reply = await codex_pre(event(), binding, broker)
    assert reply.exit_code == 0 and reply.decision == "deny", (
        "fitting Unicode feedback must use explicit denial"
    )
    assert len(reply.stdout.encode()) <= binding.limits.feedback_bytes
    assert json.loads(json.loads(reply.stdout)["hookSpecificOutput"]["permissionDecisionReason"]) == feedback
    assert [m for m, _ in broker.calls] == ["native.resolve", "call.authorize"]


async def test_oversize_feedback_prunes_deterministically_preserving_guidance(binding):
    binding = replace(binding, limits=replace(binding.limits, feedback_bytes=1100))
    feedback = {
        "status": "denied",
        "decision_id": "decision-1",
        "execution_status": "not_executed",
        "council": {
            "guidance": ["Ask for marker permission"],
            "missing_permissions": ["marker:write"],
            "reasoning": "引用🙂" * 900,
        },
    }
    broker = MutatingBroker(
        binding,
        "call.authorize",
        lambda r: {
            "decision": r["decision"]
            | {"status": "denied", "permit_id": None, "writ_sha256": None, "feedback": feedback}
        },
    )
    first = await codex_pre(event(), binding, broker)
    second = await codex_pre(event(), binding, broker)
    assert first.exit_code == 0 and first.decision == "deny", (
        "oversized reply must render bounded denial JSON"
    )
    assert first.stdout == second.stdout and first.stderr == ""
    assert len(first.stdout.encode()) <= 1100
    value = json.loads(json.loads(first.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    assert value["status"] == "denied" and value["decision_id"] == "decision-1"
    assert value["council"]["guidance"] == ["Ask for marker permission"]
    assert value["council"]["missing_permissions"] == ["marker:write"]
    assert value["feedback_truncated"] is True and value["omitted_paths"] == ["$/council/reasoning"]
    assert all(m != "call.claim" for m, _ in broker.calls)


async def test_c1_mismatching_scratch_cwd_refuses_without_broker(binding):
    broker = Broker(binding)
    reply = await codex_pre(
        event() | {"cwd": ROOT + "/different-toy", "tool_input": {"value": "同じ"}}, binding, broker
    )
    assert reply.decision == "deny" and broker.calls == []


@pytest.mark.parametrize("budget", [260, 500, 1024])
async def test_feedback_nested_arrays_prune_without_mutating_council(binding, budget):
    binding = replace(binding, limits=replace(binding.limits, feedback_bytes=budget))
    feedback = {"status": "denied", "council": {"reasoning": [{"x": "漢🙂" * 100}, "long" * 90, []] * 3}}
    before = canonical(feedback)
    broker = MutatingBroker(
        binding,
        "call.authorize",
        lambda r: {
            "decision": r["decision"]
            | {"status": "denied", "permit_id": None, "writ_sha256": None, "feedback": feedback}
        },
    )
    reply = await codex_pre(event(), binding, broker)
    assert reply.exit_code == 0 and reply.decision == "deny"
    assert len(reply.stdout.encode()) <= budget
    reason = json.loads(json.loads(reply.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    assert reason["feedback_truncated"] is True and reason["omitted_paths"]
    assert canonical(feedback) == before


async def test_canonical_observation_hash_stays_ascii_escaped(binding):
    import base64

    result = {"isError": False, "text": "漢🙂"}
    expected = canonical(result).encode()
    broker = MutatingBroker(
        binding,
        "result.observe",
        lambda r: {"receipt": r["receipt"] | {"captured_sha256": hashlib.sha256(expected).hexdigest()}},
    )
    assert (await codex_pre(event(), binding, broker)).decision == "allow"
    assert (await codex_post(event(True) | {"tool_response": result}, binding, broker)).decision == "observed"
    assert base64.b64decode(broker.calls[-1][1]["observation"]["captured_base64"]) == expected


async def test_feedback_wrapper_exact_utf8_boundary(binding):
    feedback = {"status": "denied", "council": {"guidance": ["引用🙂"]}}
    broker = MutatingBroker(
        binding,
        "call.authorize",
        lambda r: {
            "decision": r["decision"]
            | {"status": "denied", "permit_id": None, "writ_sha256": None, "feedback": feedback}
        },
    )
    first = await codex_pre(event(), binding, broker)
    exact = len(first.stdout.encode())
    binding = replace(binding, limits=replace(binding.limits, feedback_bytes=exact))
    assert await codex_pre(event(), binding, broker) == first
    smaller = replace(binding, limits=replace(binding.limits, feedback_bytes=exact - 1))
    reply = await codex_pre(event(), smaller, broker)
    assert reply.decision == "deny" and len((reply.stdout + reply.stderr).encode()) < exact


def registration_manifest():
    return {
        "names": ["native-intent-h1", "native-intent-h2", "native-intent-stream-h2"],
        "surfaces": ["llm.request", "llm.execute", "llm.stream.execute"],
        "sdk_version": "1.0.0",
        "capture_registered": True,
    }


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"activation_id": "other"},
        {"epoch": "other"},
        {"config_sha256": "d" * 64},
        {"registration_sha256": "wrapper-hash"},
        {"route_id": ""},
    ],
)
def test_c6_readiness_compares_value_digest_and_held_identity(operator, change):
    import time

    from nemo_relay_nomos import native_codex as module
    from nemo_relay_nomos.native_contracts import NativeError

    spec, _, _, ready, _ = operator
    manifest = registration_manifest()
    digest = hashlib.sha256(canonical(manifest).encode()).hexdigest()
    # SHA-256 of the synthetic registration manifest above.
    expected = "beb33fc27522fd8da4dfc7cb1ff2e361c7632e0b4a16c3b9c4f9a040d4157fd2"  # pragma: allowlist secret
    assert digest == expected
    content = spec.config.content | {"relay_registration_digest": digest}
    config_digest = hashlib.sha256(canonical(content).encode()).hexdigest()
    spec = replace(
        spec,
        config=replace(spec.config, content=content, sha256=config_digest),
        binding=replace(spec.binding, effective_config_sha256=config_digest),
        isolation=replace(spec.isolation, config_sha256=config_digest),
    )
    ready = ready | {"config_sha256": config_digest, "registration_sha256": digest}
    wrapper = {
        "schema_version": 1,
        "kind": "native-relay-registration",
        "activation_id": "activation",
        "epoch": "epoch",
        "route_id": "route",
        "registration": manifest,
    }
    if change.get("registration_sha256") == "wrapper-hash":
        change = {"registration_sha256": hashlib.sha256(canonical(wrapper).encode()).hexdigest()}
    if change:
        with pytest.raises(NativeError):
            module._readiness(ready | change, spec, time.time())
    else:
        module._readiness(ready, spec, time.time())
        # Digest excludes wrapper identity; operator must separately reject replayed wrappers.
        assert hashlib.sha256(canonical(wrapper | {"epoch": "other"}).encode()).hexdigest() != digest


async def test_feedback_many_omissions_keep_bounded_root_marker(binding):
    binding = replace(binding, limits=replace(binding.limits, feedback_bytes=300))
    feedback = {"status": "denied", **{f"extra-{i}": [False, 99, None] for i in range(30)}}
    broker = MutatingBroker(
        binding,
        "call.authorize",
        lambda r: {
            "decision": r["decision"]
            | {"status": "denied", "permit_id": None, "writ_sha256": None, "feedback": feedback}
        },
    )
    reply = await codex_pre(event(), binding, broker)
    assert reply.exit_code == 0 and reply.decision == "deny" and len(reply.stdout.encode()) <= 300
    reason = json.loads(json.loads(reply.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    assert reason["omitted_paths"] == ["$"] and reason["status"] == "denied"


async def test_feedback_escapes_omitted_key_paths(binding):
    binding = replace(binding, limits=replace(binding.limits, feedback_bytes=500))
    feedback = {"status": "denied", "council": {"extra/~": "漢🙂" * 500}}
    broker = MutatingBroker(
        binding,
        "call.authorize",
        lambda r: {
            "decision": r["decision"]
            | {"status": "denied", "permit_id": None, "writ_sha256": None, "feedback": feedback}
        },
    )
    reply = await codex_pre(event(), binding, broker)
    reason = json.loads(json.loads(reply.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    assert reason["omitted_paths"] == ["$/council/extra~1~0"]
    assert len(reply.stdout.encode()) <= 500


async def test_large_feedback_collections_render_within_hook_deadline(binding):
    import time

    feedback = {
        "status": "denied",
        "council": {
            **{f"field-{i}": ["value" + str(j) * 5 for j in range(200)] for i in range(40)},
            "guidance": ["Request permission before the marker write"],
        },
    }
    broker = MutatingBroker(
        binding,
        "call.authorize",
        lambda r: {
            "decision": r["decision"]
            | {"status": "denied", "permit_id": None, "writ_sha256": None, "feedback": feedback}
        },
    )
    started = time.monotonic()
    reply = await codex_pre(event(), binding, broker)
    assert time.monotonic() - started < 5, (
        "bounded collection feedback must leave time for the native hook reply"
    )
    assert reply.exit_code == 0 and reply.decision == "deny"
    assert len(reply.stdout.encode()) <= binding.limits.feedback_bytes
    reason = json.loads(json.loads(reply.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    assert reason["council"]["guidance"] == feedback["council"]["guidance"]
    assert reason["feedback_truncated"] is True and reason["omitted_paths"]


def assert_pre_denial(output):
    """Only successful hook transport makes the structured refusal consumable."""
    specific = json.loads(output.out)["hookSpecificOutput"]
    assert specific["hookEventName"] == "PreToolUse"
    assert specific["permissionDecision"] == "deny"
    reason = json.loads(specific["permissionDecisionReason"])
    assert reason["execution_status"] == "not_executed"
    assert len(output.out.encode()) <= 24576
    assert "Traceback" not in output.out + output.err
    assert output.err == "", "serialized pre-denial must preserve HookReply empty stderr"


@pytest.mark.parametrize("arguments", [["pre"], ["pre", "--manifest"], ["pre", "post", "--manifest", ROOT]])
def test_main_pre_parse_failure_returns_consumable_deny(arguments, capsys):
    from nemo_relay_nomos.native_codex import codex_main

    assert codex_main(arguments) == 0
    assert_pre_denial(capsys.readouterr())


@pytest.mark.parametrize("command", ["configuration", "launch", "post"])
@pytest.mark.parametrize("with_manifest", [False, True])
def test_main_nonpre_errors_remain_nonzero(command, with_manifest, capsys):
    from nemo_relay_nomos.native_codex import codex_main

    arguments = [command] + (["--manifest", ROOT + "/absent.json"] if with_manifest else [])
    assert codex_main(arguments) == 2
    output = capsys.readouterr()
    assert not output.out
    if command == "post":
        assert output.err == "Nomos could not confirm the tool outcome."
    else:
        assert "denied" in output.err


@pytest.mark.parametrize("raw", [b"{", b"\xff", b"{}", b"x" * (1048576 + 1)])
def test_main_invalid_pre_stdin_returns_consumable_deny(operator, monkeypatch, capsys, raw):
    import io
    import sys

    from nemo_relay_nomos import native_codex as module

    spec, root, _, _, _ = operator
    broker = Broker(spec.binding)
    monkeypatch.setattr(module, "BrokerClient", lambda *args: broker)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    assert module.codex_main(["pre", "--manifest", str(root / "native-manifest.json")]) == 0
    assert_pre_denial(capsys.readouterr())
    assert broker.calls == []


def test_main_unrenderable_pre_denial_keeps_nonzero_fallback(monkeypatch, capsys):
    from nemo_relay_nomos import native_codex as module

    def broken_feedback(*args):
        raise ValueError("internal diagnostic must not escape")

    monkeypatch.setattr(module, "_feedback_output", broken_feedback)
    assert module.codex_main(["pre"]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "Nomos governance unavailable; action denied."


def test_main_pre_entrypoint_process_returns_consumable_deny():
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "nemo_relay_nomos.native_codex", "pre"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0
    from types import SimpleNamespace

    assert_pre_denial(SimpleNamespace(out=result.stdout, err=result.stderr))


@pytest.mark.parametrize(
    "value", ["/srv/acme/work/run", "/opt/projects/local/session", "/Users/operator/tasks/governed"]
)
def test_portable_scratch_syntax_has_no_fleet_allowlist(value):
    from pathlib import Path

    from nemo_relay_nomos.native_codex import _scratch

    assert _scratch(value) == Path(value)


@pytest.mark.parametrize(
    "value",
    [
        "relative",
        "/",
        "//srv/acme/run",
        "/srv/acme/../escape",
        "/srv//acme/run",
        "/srv/acme/./run",
        "/srv/acme/run/",
        "/srv/acme/\x00run",
    ],
)
def test_portable_scratch_rejects_noncanonical_syntax(value):
    from nemo_relay_nomos.native_codex import _scratch
    from nemo_relay_nomos.native_contracts import NativeError

    with pytest.raises(NativeError):
        _scratch(value)


def test_portable_capability_uses_explicit_isolation_root(launch):
    from nemo_relay_nomos.native_codex import codex_capabilities, codex_configuration

    root = "/srv/acme/work/run"
    tool = replace(
        launch.binding.tool_bindings[0], context=replace(launch.binding.tool_bindings[0].context, cwd=root)
    )
    content = launch.config.content | {"tool_bindings": json.loads(canonical([asdict(tool)]))}
    digest = hashlib.sha256(canonical(content).encode()).hexdigest()
    config = replace(launch.config, content=content, sha256=digest)
    spec = replace(
        launch,
        scratch_root=root,
        runtime_dir=root + "/r",
        config=config,
        binding=replace(launch.binding, tool_bindings=(tool,), effective_config_sha256=digest),
        isolation=replace(launch.isolation, scratch_root=root, runtime_dir=root + "/r", config_sha256=digest),
        hook_command=(
            "/fixture/install dir/python",
            "-m",
            "nemo_relay_nomos.native_codex",
            "--manifest",
            root + "/native-manifest.json",
        ),
    )
    assert (
        codex_capabilities(spec.runtime, config, spec.isolation).predicates["scratch_path_conformance"]
        == "verified"
    )
    generated = codex_configuration(spec)
    assert generated.child_environ["CODEX_HOME"] == root + "/codex-home"
    assert all(name.startswith(root + "/") for name in generated.files)


@pytest.mark.parametrize(
    "fault", ["renamed-manifest", "substituted-root", "credential-escape", "socket-escape", "sidecar-escape"]
)
def test_portable_main_root_authority_refuses_before_rpc(operator, monkeypatch, capsys, fault):
    from nemo_relay_nomos import native_codex as module

    spec, root, write, _, client = operator
    manifest = root / "native-manifest.json"
    record = json.loads(manifest.read_text())
    if fault == "renamed-manifest":
        manifest = write(root / "copied-manifest.json", record)
    elif fault == "substituted-root":
        record["launch_spec"]["scratch_root"] = str(root / "other")
        write(manifest, record)
    elif fault == "sidecar-escape":
        record["readiness_file"] = {"file": str(root.parent / "outside-ready.json")}
        write(manifest, record)
    else:
        altered = dict(client)
        altered["credential" if fault == "credential-escape" else "socket_path"] = (
            {"file": str(root.parent / "outside-credential")}
            if fault == "credential-escape"
            else str(root / "misplaced-native.sock")
        )
        write(root / "broker-native-client.json", altered)
    calls = []
    monkeypatch.setattr(module, "BrokerClient", lambda *args: calls.append(args))
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: calls.append(args))
    assert module.codex_main(["pre", "--manifest", str(manifest)]) == 0
    assert_pre_denial(capsys.readouterr())
    assert calls == []


@pytest.mark.parametrize("fault", ["foreign-parent", "foreign-root", "writable-parent", "symlink-parent"])
def test_portable_protected_ancestry_refuses(operator, monkeypatch, fault):
    import os
    from pathlib import Path

    from nemo_relay_nomos import native_codex as module
    from nemo_relay_nomos.native_contracts import NativeError

    _, root, _, _, _ = operator
    path = root / "native-manifest.json"
    if fault == "writable-parent":
        root.chmod(0o770)
    elif fault == "symlink-parent":
        link = root / "linked"
        link.symlink_to(root, target_is_directory=True)
        path = link / "native-manifest.json"
    else:
        original = Path.lstat
        target = root if fault == "foreign-root" else root.parent

        def foreign(self):
            info = original(self)
            if self == target:
                values = list(info)
                values[4] = os.getuid() + 10000
                return os.stat_result(values)
            return info

        monkeypatch.setattr(Path, "lstat", foreign)
    try:
        with pytest.raises(NativeError):
            module._file_text({"file": str(path)}, root)
    finally:
        if fault == "writable-parent":
            root.chmod(0o700)


def test_portable_directory_symlink_never_creates_outside_root(operator):
    from nemo_relay_nomos import native_codex as module
    from nemo_relay_nomos.native_contracts import NativeError

    _, root, _, _, _ = operator
    outside = root.parent / (root.name + "-outside")
    outside.mkdir(mode=0o700)
    link = root / "cache-link"
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(NativeError):
        module._directories(link / "must-not-create", root)
    assert not (outside / "must-not-create").exists()


def test_portable_runtime_socket_requires_held_runtime_root(operator):
    from nemo_relay_nomos import native_codex as module
    from nemo_relay_nomos.native_contracts import NativeError

    spec, root, _, _, client = operator
    accepted = module._client(client, spec)
    assert accepted is not None
    escaped = client | {"socket_path": str(root / "socket")}
    with pytest.raises(NativeError):
        module._client(escaped, spec)


def test_portable_root_context_mismatch_stays_refused(launch):
    from nemo_relay_nomos import native_codex as module
    from nemo_relay_nomos.native_contracts import NativeError

    root = "/srv/acme/run"
    mismatch = replace(launch.isolation, scratch_root=root)
    with pytest.raises(NativeError):
        module.codex_capabilities(launch.runtime, launch.config, mismatch)


def test_portable_nested_file_cannot_launder_nonprivate_root(operator):
    from nemo_relay_nomos import native_codex as module
    from nemo_relay_nomos.native_contracts import NativeError

    _, root, _, _, _ = operator
    root.chmod(0o755)
    try:
        with pytest.raises(NativeError):
            module._file_text({"file": str(root / "codex-home/config.toml")}, root)
    finally:
        root.chmod(0o700)


def test_portable_protected_file_foreign_uid_refused(operator, monkeypatch):
    import os

    from nemo_relay_nomos import native_codex as module

    _, root, _, _, _ = operator
    original = os.fstat

    def foreign(fd):
        values = list(original(fd))
        values[4] = os.getuid() + 10000
        return os.stat_result(values)

    monkeypatch.setattr(os, "fstat", foreign)
    with pytest.raises(ValueError, match="owned"):
        module._file_text({"file": str(root / "native-manifest.json")}, root)


def test_portable_runtime_root_refused_before_sidecar_read(operator, monkeypatch, capsys):
    from pathlib import Path

    from nemo_relay_nomos import native_codex as module

    spec, root, _, _, _ = operator
    runtime_root = Path(spec.runtime_dir)
    original = module._file_text
    reads = []

    def recorded(reference, authority=None):
        reads.append(reference["file"])
        return original(reference, authority)

    monkeypatch.setattr(module, "_file_text", recorded)
    runtime_root.chmod(0o755)
    try:
        assert module.codex_main(["pre", "--manifest", str(root / "native-manifest.json")]) == 0
        assert_pre_denial(capsys.readouterr())
        assert reads == [str(root / "native-manifest.json")]
    finally:
        runtime_root.chmod(0o700)


async def test_nullable_codex_transcript_path(binding):
    broker = Broker(binding)
    assert (await codex_pre(event() | {"transcript_path": None}, binding, broker)).decision == "allow"
    assert (await codex_post(event(True) | {"transcript_path": None}, binding, broker)).decision == "observed"
    assert (await codex_pre(event() | {"model": None}, binding, Broker(binding))).decision == "deny"


@pytest.mark.parametrize(
    "response", [{"ok": True}, {"content": [{}]}, {"content": "text"}, {"isError": False}]
)
async def test_unrecognized_mcp_result_stays_unknown(binding, response):
    broker = Broker(binding)
    assert (await codex_pre(event(), binding, broker)).decision == "allow"
    assert (
        await codex_post(event(True) | {"tool_response": response}, binding, broker)
    ).decision == "observed"
    assert broker.calls[-1][1]["observation"]["outcome"] == "unknown"


@pytest.fixture
def codex_service():
    yield from native_case(harness="codex")


@pytest.mark.parametrize("representable", [True, False])
async def test_next_governed_call_requires_representable_mcp_outcome(binding, codex_service, representable):
    from nemo_relay_nomos.native_broker import _dispatch

    service = codex_service
    core, activation = service["core"], service["activation"]
    (tool,) = service["settings"].tool_bindings
    binding = replace(
        binding, session=service["session"], supported_tools=(tool.provider_name,), tool_bindings=(tool,)
    )
    first = service["capture"]
    second = replace(
        first, key=replace(first.key, provider_call_id="call-test-2"), native_call_alias="call-test-2"
    )
    core.capture_batch((first, second))

    class Port:
        async def call(self, method, payload):
            return await _dispatch(core, method, payload, activation.activation_id, activation.epoch)

    broker = Port()
    pre = event() | {
        "session_id": binding.session.native_session_id,
        "cwd": tool.context.cwd,
        "tool_use_id": first.native_call_alias,
    }
    assert (await codex_pre(pre, binding, broker)).decision == "allow"
    post = pre | {
        "hook_event_name": "PostToolUse",
        "tool_response": {"content": [{"type": "text", "text": "done"}] * (1 if representable else 1025)},
    }
    assert (await codex_post(post, binding, broker)).decision == "observed"
    # Each fresh approval gets a distinct signed writ/nonce from the fixture Council.
    service["council"].reply = type(service["council"])("codex").reply
    following = await codex_pre(pre | {"tool_use_id": second.native_call_alias}, binding, broker)
    assert following.decision == ("allow" if representable else "deny")
    assert len(service["council"].calls) == (2 if representable else 1)


def test_client_rejects_budget_too_small_for_authenticated_report(operator):
    from nemo_relay_nomos import native_codex as module
    from nemo_relay_nomos.native_contracts import NativeError

    spec, _, _, _, record = operator
    size = len(canonical(module._minimum_report(spec.binding)).encode())
    binding = replace(spec.binding, limits=replace(spec.binding.limits, rpc_bytes=size))
    with pytest.raises(NativeError):
        module._client(record, replace(spec, binding=binding))


@pytest.mark.parametrize("oversized", [False, True])
def test_main_post_bounds_cli_input_separately_from_rpc(operator, monkeypatch, capsys, oversized):
    import asyncio

    from nemo_relay_nomos import native_codex as module

    spec, root, _, _, _ = operator
    binding = spec.binding
    broker = Broker(binding)
    pre = event() | {"cwd": str(root)}
    assert asyncio.run(codex_pre(pre, binding, broker)).decision == "allow"
    calls_before_post = len(broker.calls)
    size = module._MAX_POST_HOOK_INPUT_BYTES if oversized else binding.limits.rpc_bytes + 1
    response = {"content": [{"type": "text", "text": "x" * size}]}
    post = pre | {"hook_event_name": "PostToolUse", "tool_response": response}
    raw = canonical(post).encode()
    assert len(raw) > binding.limits.rpc_bytes
    monkeypatch.setattr(module, "BrokerClient", lambda *args: broker)
    monkeypatch.setattr(module.sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    code = module.codex_main(["post", "--manifest", str(root / "native-manifest.json")])
    if oversized:
        assert code == 2
        assert asyncio.run(codex_post(post, binding, broker)).decision == "deny"
        assert len(broker.calls) == calls_before_post
    else:
        assert code == 0 and capsys.readouterr().out == "{}"
        record = broker.calls[-1][1]["observation"]
        preview = base64.b64decode(record["captured_base64"])
        assert record["truncated"] and record["outcome"] == "success"
        assert len(preview) == binding.limits.observation_bytes
        assert canonical(response).encode().startswith(preview)


@pytest.mark.parametrize("limit", ["array", "object", "depth", "nodes", "deep"])
def test_main_records_only_empty_unknown_for_unrepresentable_response(operator, monkeypatch, capsys, limit):
    import asyncio

    from nemo_relay_nomos import native_codex as module

    spec, root, _, ready, _ = operator
    broker = Broker(spec.binding)
    pre = event() | {"cwd": str(root)}
    assert asyncio.run(codex_pre(pre, spec.binding, broker)).decision == "allow"
    if limit == "array":
        value = [None] * 1025
    elif limit == "object":
        value = {str(i): None for i in range(1025)}
    elif limit in {"depth", "deep"}:
        value = None
        for _ in range(900 if limit == "deep" else 32):
            value = [value]
    else:
        value = [[None] * 1000 for _ in range(10)]
    response = {"content": [], "isError": False, "_meta": {"value": value}}
    post = pre | {"hook_event_name": "PostToolUse", "tool_response": response}
    raw = canonical(post).encode()
    assert len(raw) < module._MAX_POST_HOOK_INPUT_BYTES
    broker.calls.clear()
    monkeypatch.setattr(module, "BrokerClient", lambda *args: broker)
    monkeypatch.setattr(module.sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    assert module.codex_main(["post", "--manifest", str(root / "native-manifest.json")]) == 0
    assert capsys.readouterr().out == "{}"
    assert [method for method, _ in broker.calls] == ["native.resolve", "result.observe"]
    report = broker.calls[-1][1]
    assert report["deadline"] == ready["expires_at"]
    observation = report["observation"]
    assert observation["claim_id"] == broker.claim_id
    assert observation["outcome"] == observation["finality"] == "unknown"
    assert observation["representation"] == "unrepresentable"
    assert observation["captured_base64"] == ""
    assert observation["complete"] is observation["truncated"] is False
    assert observation["original_bytes"] is None


@pytest.mark.parametrize("value", [None, False, True, -25, 1e-8, "🌍", [], {}, {"名": ["a\nb", None, 12]}])
def test_hook_compact_utf8_budget_matches_wire_size(value):
    from nemo_relay_nomos import native_codex as module
    from nemo_relay_nomos.native_contracts import NativeError

    size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())
    assert module._check_json(value, size, allow_unrepresentable=True)
    with pytest.raises(NativeError) as exc:
        module._check_json(value, size - 1, allow_unrepresentable=True)
    assert exc.value.code == "native_payload_too_large"


async def test_deep_in_process_result_records_unknown_without_recursive_encoding(binding):
    response = None
    for _ in range(1500):
        response = [response]
    broker = Broker(binding)
    assert (await codex_pre(event(), binding, broker)).decision == "allow"
    broker.calls.clear()
    assert (
        await codex_post(event(True) | {"tool_response": response}, binding, broker)
    ).decision == "observed"
    assert [method for method, _ in broker.calls] == ["native.resolve", "result.observe"]
    report = broker.calls[-1][1]["observation"]
    assert report["outcome"] == report["finality"] == "unknown"
    assert report["representation"] == "unrepresentable" and report["captured_base64"] == ""


@pytest.mark.parametrize("invalid", ["session", "arguments", "bytes", "value"])
def test_unrepresentable_response_keeps_other_validation_strict(operator, monkeypatch, invalid):
    import asyncio

    from nemo_relay_nomos import native_codex as module

    spec, root, _, _, _ = operator
    broker = Broker(spec.binding)
    pre = event() | {"cwd": str(root)}
    assert asyncio.run(codex_pre(pre, spec.binding, broker)).decision == "allow"
    post = pre | {"hook_event_name": "PostToolUse", "tool_response": [None] * 1025}
    if invalid == "session":
        post["session_id"] = "different"
    elif invalid == "arguments":
        post["tool_input"] = {"value": [None] * 1025}
    elif invalid == "bytes":
        post["tool_response"].append("x" * module._MAX_POST_HOOK_INPUT_BYTES)
    else:
        post["tool_response"].append(10**640)
    broker.calls.clear()
    assert asyncio.run(codex_post(post, spec.binding, broker)).decision == "deny"
    monkeypatch.setattr(module, "BrokerClient", lambda *args: broker)
    raw = canonical(post).encode()
    monkeypatch.setattr(module.sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    assert module.codex_main(["post", "--manifest", str(root / "native-manifest.json")]) == 2
    assert broker.calls == []


async def test_valid_mcp_resource_link_uses_default_success(binding):
    broker = Broker(binding)
    assert (await codex_pre(event(), binding, broker)).decision == "allow"
    response = {"content": [{"type": "resource_link", "name": "result", "uri": "file:///result.txt"}]}
    assert (
        await codex_post(event(True) | {"tool_response": response}, binding, broker)
    ).decision == "observed"
    assert broker.calls[-1][1]["observation"]["outcome"] == "success"


@pytest.mark.parametrize("delay_stage", ["resolve", "receipt"])
def test_main_codex_post_enforces_protected_expiry(operator, monkeypatch, capsys, delay_stage):
    import asyncio
    from types import SimpleNamespace

    from nemo_relay_nomos import native_codex as module

    spec, root, write, ready, _ = operator
    now = [1000.0]
    waiting = []
    cancelled = []

    class DelayedBroker(Broker):
        async def call(self, method, payload):
            if method == "native.resolve" and delay_stage == "resolve" and self.claim_id:
                now[0] = 1000.10
            if method == "result.observe":
                waiting.append(payload["deadline"])
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.append(True)
            return await super().call(method, payload)

    broker = DelayedBroker(spec.binding)
    assert asyncio.run(codex_pre(event() | {"cwd": str(root)}, spec.binding, broker)).decision == "allow"
    write(root / "native-readiness.json", ready | {"checked_at": 999.0, "expires_at": 1000.05})
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(module, "BrokerClient", lambda *args: broker)
    raw = canonical(event(True) | {"cwd": str(root)}).encode()
    monkeypatch.setattr(module.sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    assert module.codex_main(["post", "--manifest", str(root / "native-manifest.json")]) == 2
    assert capsys.readouterr().err == "Nomos could not confirm the tool outcome."
    assert waiting == ([1000.05] if delay_stage == "receipt" else [])
    assert cancelled == ([True] if delay_stage == "receipt" else [])


def test_persisted_codex_launch_accepts_older_hook_binding_and_refuses_claude_observed_mode(binding):
    from nemo_relay_nomos import native_codex
    from nemo_relay_nomos.native_contracts import HookBinding, NativeError

    legacy = json.loads(canonical(asdict(binding)))
    del legacy["guarded_tool_names"]
    del legacy["observed_tool_inventory"]
    assert native_codex._decode(HookBinding, legacy) == binding
    with pytest.raises(NativeError):
        native_codex._decode(HookBinding, {**legacy, "observed_tool_inventory": True})
    with pytest.raises(NativeError):
        native_codex._decode(HookBinding, {**legacy, "guarded_tool_names": ["Bash"]})
