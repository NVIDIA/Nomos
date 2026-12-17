# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Claude adapter and hook configuration tests."""

import base64
import hashlib
import json
from dataclasses import asdict, replace

import pytest

from nemo_relay_nomos.native_claude import (
    claude_capabilities,
    claude_configuration,
    claude_failure,
    claude_main,
    claude_post,
    claude_pre,
)
from nemo_relay_nomos.native_contracts import (
    Activation,
    BrokerRefusal,
    CallKey,
    EffectiveConfig,
    ExecutionContext,
    HookBinding,
    IsolationEvidence,
    LaunchSpec,
    NativeLimits,
    NativeToolBinding,
    RequestBinding,
    RuntimeManifest,
    SessionBinding,
)

PROFILE = "native-claude-2.1.318-cooperative-v1"
ROOT = "/fixture/work"
TOOL = "mcp__nomos_toy__append"


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def wire(value):
    return json.loads(json.dumps(asdict(value)))


@pytest.fixture
def binding():
    context = ExecutionContext(ROOT, (), "a" * 64, False, "none", False, "b" * 64, "c" * 64)
    tool = NativeToolBinding(TOOL, TOOL, "b" * 64, "identity", context)
    return HookBinding(
        (tool,),
        SessionBinding("act", "epoch", "subject", "session", "agent"),
        RuntimeManifest("/fixture/claude", "2.1.318", "d" * 64, "linux"),
        PROFILE,
        "e" * 64,
        (TOOL,),
        NativeLimits(),
    )


@pytest.fixture
def event():
    return {
        "hook_event_name": "PreToolUse",
        "session_id": "session",
        "cwd": ROOT,
        "tool_name": TOOL,
        "tool_input": {"value": "marker"},
        "tool_use_id": "call-1",
    }


class Broker:
    def __init__(self, binding):
        self.calls = []
        self.binding = binding
        self.callkey = CallKey(
            RequestBinding(binding.session, "request", "attempt", "route"), "response", "call-1"
        )
        self.native = None
        self.claimed = False
        self.deny = False
        self.fail = None
        self.change_claim = False

    async def call(self, method, payload):
        self.calls.append((method, payload))
        if method == self.fail:
            raise ValueError("secret broker detail")
        if method == "native.resolve":
            return {
                "binding": {
                    "call": wire(self.callkey),
                    "native": self.native,
                    "claim_id": "claim-1" if self.claimed else None,
                }
            }
        if method == "call.authorize":
            return {
                "decision": {
                    "status": "denied" if self.deny else "authorized",
                    "feedback": {"status": "denied", "guidance": ["Use a read-only check"]},
                    "permit_id": None if self.deny else "permit-1",
                    "writ_sha256": None if self.deny else "f" * 64,
                    "guarantee_level": "cooperative",
                }
            }
        if method == "call.claim":
            self.native = payload["invocation"]["native"]
            self.claimed = True
            return {
                "claim": {
                    "claim_id": "claim-1",
                    "call": wire(self.callkey),
                    "native": {**self.native, "native_call_id": "other"}
                    if self.change_claim
                    else self.native,
                    "writ_sha256": "f" * 64,
                    "boundary": "prehook_claimed",
                }
            }
        if method == "result.observe":
            captured = base64.b64decode(payload["observation"]["captured_base64"])
            return {
                "receipt": {
                    "observation_id": "obs-1",
                    "evidence_id": None,
                    "evidence_status": "unavailable",
                    "captured_sha256": hashlib.sha256(captured).hexdigest(),
                    "citable": False,
                }
            }
        raise AssertionError(method)


async def test_exact_claim_required_before_allow(binding, event):
    broker = Broker(binding)
    reply = await claude_pre(event, binding, broker)
    assert reply.decision == "allow" and reply.exit_code == 0
    assert [m for m, _ in broker.calls] == ["native.resolve", "call.authorize", "call.claim"]
    invocation = broker.calls[1][1]["invocation"]
    assert invocation["arguments"] == event["tool_input"]
    assert invocation["context"] == wire(binding.tool_bindings[0].context)
    assert invocation["native"]["native_call_id"] == event["tool_use_id"]
    assert json.loads(reply.stdout) == {
        "hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}
    }


async def test_denial_preserves_council_feedback(binding, event):
    broker = Broker(binding)
    broker.deny = True
    reply = await claude_pre(event, binding, broker)
    output = json.loads(reply.stdout)["hookSpecificOutput"]
    assert reply.decision == "deny" and output["permissionDecision"] == "deny"
    assert "read-only check" in output["permissionDecisionReason"]
    assert [m for m, _ in broker.calls] == ["native.resolve", "call.authorize"]


@pytest.mark.parametrize("method", ["native.resolve", "call.authorize", "call.claim"])
async def test_broker_errors_deny_without_leaking(binding, event, method):
    broker = Broker(binding)
    broker.fail = method
    reply = await claude_pre(event, binding, broker)
    assert reply.decision == "deny" and "secret" not in reply.stdout + reply.stderr


@pytest.mark.parametrize(
    "change",
    [
        {"session_id": "other"},
        {"agent_id": "child"},
        {"tool_use_id": ""},
        {"cwd": "/work/../outside"},
        {"hook_event_name": "PostToolUse"},
        {"tool_name": "Agent"},
        {"tool_input": {"nomos": {}}},
        {"activation": "forged"},
        {"tool_input": {"value": float("nan")}},
        {"tool_input": {"run_in_background": True}},
    ],
)
async def test_invalid_event_denies_before_rpc(binding, event, change):
    broker = Broker(binding)
    reply = await claude_pre({**event, **change}, binding, broker)
    assert reply.decision == "deny" and broker.calls == []


async def test_claim_mismatch_denies(binding, event):
    broker = Broker(binding)
    broker.change_claim = True
    assert (await claude_pre(event, binding, broker)).decision == "deny"


async def test_post_observes_exact_claim_and_hook_only_bytes(binding, event):
    broker = Broker(binding)
    await claude_pre(event, binding, broker)
    reply = await claude_post(
        {**event, "hook_event_name": "PostToolUse", "tool_response": {"ok": True}}, binding, broker
    )
    assert reply.decision == "observed" and reply.stdout == "{}"
    observation = broker.calls[-1][1]["observation"]
    assert observation["native"] == broker.native
    assert observation["claim_id"] == "claim-1"
    assert observation["complete"] is False and observation["truncated"] is False
    assert observation["original_bytes"] is None and observation["finality"] == "terminal"
    assert json.loads(base64.b64decode(observation["captured_base64"])) == {"ok": True}
    assert observation["source"] == "claude.PostToolUse"
    assert observation["executed_arguments_sha256"] is None


@pytest.mark.parametrize("interrupt,expected", [(False, "failure"), (True, "cancelled")])
async def test_failure_observation(binding, event, interrupt, expected):
    broker = Broker(binding)
    await claude_pre(event, binding, broker)
    reply = await claude_failure(
        {**event, "hook_event_name": "PostToolUseFailure", "error": "toy failure", "is_interrupt": interrupt},
        binding,
        broker,
    )
    assert reply.decision == "observed"
    observation = broker.calls[-1][1]["observation"]
    assert observation["outcome"] == expected
    assert observation["source"] == "claude.PostToolUseFailure"


async def test_post_without_claim_denies(binding, event):
    broker = Broker(binding)
    reply = await claude_post(
        {**event, "hook_event_name": "PostToolUse", "tool_response": {}}, binding, broker
    )
    assert reply.exit_code != 0 and reply.decision == "deny"
    assert [m for m, _ in broker.calls] == ["native.resolve"]


@pytest.fixture
def launch(binding):
    native_settings = {"permissions": {"allow": [TOOL], "deny": ["Agent", "Bash", "WebFetch", "WebSearch"]}}
    native_settings["hooks"] = {
        kind: [
            {
                "matcher": ".*",
                "hooks": [
                    {
                        "type": "command",
                        "command": "/fixture/python",
                        "args": [
                            "-m",
                            "nemo_relay_nomos.native_claude",
                            "--manifest",
                            ROOT + "/native-manifest.json",
                            command,
                        ],
                        "timeout": 25,
                        "onFailure": "block",
                    }
                ],
            }
        ]
        for kind, command in (
            ("PreToolUse", "pre"),
            ("PostToolUse", "post"),
            ("PostToolUseFailure", "failure"),
        )
    }
    content = {
        "profile": PROFILE,
        "acknowledge_cooperative_limits": True,
        "runtime_sha256": binding.runtime.executable_sha256,
        "hook_timeout_seconds": 25,
        "synchronous": True,
        "on_failure": "block",
        "tool_bindings": [wire(t) for t in binding.tool_bindings],
        "unsupported_reachable": [],
        "relay_gateway_url": "http://127.0.0.1:4000",
        "relay_registration_digest": "1" * 64,
        "native_settings": native_settings,
    }
    config = EffectiveConfig(content, digest(content), (TOOL,), ())
    isolation = IsolationEvidence(
        binding.runtime.executable_sha256, config.sha256, ROOT, ROOT + "/r", "2" * 64, True
    )
    return LaunchSpec(
        binding.runtime,
        config,
        isolation,
        Activation("act", "epoch", PROFILE, "cooperative"),
        replace(binding, effective_config_sha256=config.sha256),
        ROOT,
        ROOT + "/r",
        "http://127.0.0.1:4000",
        (
            "/fixture/python",
            "-m",
            "nemo_relay_nomos.native_claude",
            "--manifest",
            ROOT + "/native-manifest.json",
        ),
        (),
    )


def test_cooperative_capabilities_and_enforced_refusal(launch):
    report = claude_capabilities(launch.runtime, launch.config, launch.isolation)
    assert report.supports_enforced is False
    assert report.predicates["failure_is_denial"] == "verified"
    assert report.predicates["final_input_binding"] == "unsupported"
    configured = claude_configuration(launch)
    settings = json.loads(configured.files[ROOT + "/claude-config/settings.json"])
    for event in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
        hook = settings["hooks"][event][0]["hooks"][0]
        assert hook["onFailure"] == "block" and hook["timeout"] >= 20
        assert hook.get("async", False) is False
    assert configured.child_environ["XDG_RUNTIME_DIR"] == ROOT + "/r"
    assert configured.child_environ["ANTHROPIC_BASE_URL"] == launch.gateway_url
    with pytest.raises(ValueError):
        claude_configuration(
            replace(launch, activation=replace(launch.activation, profile="native-claude-enforced-v1"))
        )


def test_main_rejects_unknown_command():
    assert claude_main(["nonsense"]) != 0


class AlterBroker(Broker):
    def __init__(self, binding, method, alter):
        super().__init__(binding)
        self.method, self.alter = method, alter

    async def call(self, method, payload):
        result = await super().call(method, payload)
        return self.alter(result) if method == self.method else result


@pytest.mark.parametrize(
    "method,alter",
    [
        ("native.resolve", lambda r: {}),
        ("native.resolve", lambda r: {"binding": {**r["binding"], "claim_id": "claimed"}}),
        (
            "native.resolve",
            lambda r: {"binding": {**r["binding"], "call": {**r["binding"]["call"], "provider_call_id": ""}}},
        ),
        (
            "native.resolve",
            lambda r: {
                "binding": {
                    **r["binding"],
                    "call": {
                        **r["binding"]["call"],
                        "request": {
                            **r["binding"]["call"]["request"],
                            "session": {**r["binding"]["call"]["request"]["session"], "epoch": "other"},
                        },
                    },
                }
            },
        ),
        ("call.authorize", lambda r: {"decision": {**r["decision"], "status": "allow"}}),
        ("call.authorize", lambda r: {"decision": {**r["decision"], "guarantee_level": "enforced"}}),
        ("call.authorize", lambda r: {"decision": {**r["decision"], "status": "denied"}}),
        ("call.authorize", lambda r: {"decision": {**r["decision"], "writ_sha256": "bad"}}),
        ("call.authorize", lambda r: {"decision": {**r["decision"], "permit_id": ""}}),
        ("call.claim", lambda r: {"claim": {**r["claim"], "boundary": "executed"}}),
        ("call.claim", lambda r: {"claim": {**r["claim"], "writ_sha256": "0" * 64}}),
        ("call.claim", lambda r: {"claim": {**r["claim"], "extra": True}}),
        ("call.claim", lambda r: "success"),
    ],
)
async def test_malformed_broker_result_never_allows(binding, event, method, alter):
    reply = await claude_pre(event, binding, AlterBroker(binding, method, alter))
    assert reply.decision == "deny"


@pytest.mark.parametrize(
    "change",
    [
        {"cwd": "/work//subdir"},
        {"cwd": "relative"},
        {"tool_name": False},
        {"duration_ms": -1},
        {"duration_ms": "123"},
        {"permission_mode": 23},
        {"tool_input": []},
        {"tool_input": {"stdin": "more"}},
        {"tool_input": {"__nomos_intent": {}}},
        {"tool_use_id": "a" * 257},
        {"tool_input": {"deep": [[[[]]]] * 1025}},
        {"tool_input": {"value": object()}},
        {"tool_input": {"value": 1 << 4000000}},
    ],
)
async def test_bad_protocol_shape_no_rpc(binding, event, change):
    broker = Broker(binding)
    assert (await claude_pre({**event, **change}, binding, broker)).decision == "deny"
    assert not broker.calls


@pytest.mark.parametrize(
    "change",
    [
        {"profile": "native-claude-enforced-v1"},
        {"supported_tools": ()},
        {"supported_tools": (TOOL, TOOL)},
        {"effective_config_sha256": "wrong"},
        {"tool_bindings": ()},
    ],
)
async def test_bad_binding_denies_before_rpc(binding, event, change):
    broker = Broker(binding)
    assert (await claude_pre(event, replace(binding, **change), broker)).decision == "deny"
    assert not broker.calls


@pytest.mark.parametrize(
    "change",
    [
        {"argument_projection": "reduced"},
        {"schema_sha256": "0" * 64},
        {"native_name": "Agent"},
        {"context": "pty"},
        {"context": "shell"},
        {"context": "cwd"},
    ],
)
async def test_bad_tool_template_before_rpc(binding, event, change):
    if change.get("context") == "pty":
        change = {"context": replace(binding.tool_bindings[0].context, pty=True)}
    elif change.get("context") == "shell":
        change = {"context": replace(binding.tool_bindings[0].context, shell_argv=("/bin/sh",))}
    elif change.get("context") == "cwd":
        change = {"context": replace(binding.tool_bindings[0].context, cwd="relative")}
    tool = replace(binding.tool_bindings[0], **change)
    broker = Broker(binding)
    assert (await claude_pre(event, replace(binding, tool_bindings=(tool,)), broker)).decision == "deny"
    assert not broker.calls


async def test_duplicate_binding_rejected(binding, event):
    broker = Broker(binding)
    assert (
        await claude_pre(event, replace(binding, tool_bindings=binding.tool_bindings * 2), broker)
    ).decision == "deny"


@pytest.mark.parametrize("kind", ["PostToolUse", "PostToolUseFailure"])
async def test_citable_terminal_receipt_becomes_claude_context(binding, event, kind):
    evidence_id = "ev_" + "9" * 32
    receipt = {"evidence_id": evidence_id, "evidence_status": "plugin_certified", "citable": True}
    broker = AlterBroker(binding, "result.observe", lambda r: {"receipt": r["receipt"] | receipt})
    await claude_pre(event, binding, broker)
    if kind == "PostToolUse":
        result = await claude_post(
            {**event, "hook_event_name": kind, "tool_response": {"ok": True}}, binding, broker
        )
    else:
        result = await claude_failure(
            {**event, "hook_event_name": kind, "error": "private tool error", "is_interrupt": False},
            binding,
            broker,
        )
    assert (result.exit_code, result.stderr, result.decision) == (0, "", "observed")
    assert json.loads(result.stdout) == {
        "hookSpecificOutput": {
            "hookEventName": kind,
            "additionalContext": "Nomos tool observation receipt: " + evidence_id,
        }
    }


async def test_post_broker_failure_and_tampered_receipt(binding, event):
    for alter in (
        lambda r: {"receipt": {**r["receipt"], "captured_sha256": "0" * 64}},
        lambda r: {"receipt": {**r["receipt"], "citable": True}},
        lambda r: {"receipt": {**r["receipt"], "evidence_status": "magic"}},
        lambda r: {"receipt": {**r["receipt"], "citable": 1}},
    ):
        broker = AlterBroker(binding, "result.observe", alter)
        await claude_pre(event, binding, broker)
        reply = await claude_post(
            {**event, "hook_event_name": "PostToolUse", "tool_response": {}}, binding, broker
        )
        assert reply.decision == "deny" and reply.exit_code == 2


async def test_observation_truncation_and_event_stability(binding, event):
    small = replace(binding, limits=replace(binding.limits, observation_bytes=5))
    broker = Broker(small)
    await claude_pre(event, small, broker)
    post = {**event, "hook_event_name": "PostToolUse", "tool_response": "abcdefg"}
    first = await claude_post(post, small, broker)
    captured = broker.calls[-1][1]["observation"]
    second = await claude_post(post, small, broker)
    assert first.decision == second.decision == "observed"
    assert captured["truncated"] is True
    assert len(base64.b64decode(captured["captured_base64"])) == 5
    assert captured["event_id"] == broker.calls[-1][1]["observation"]["event_id"]


async def test_known_inert_metadata_and_replayed_pre(binding, event):
    broker = Broker(binding)
    enriched = {
        **event,
        "duration_ms": 10,
        "permission_mode": "dontAsk",
        "agent_id": "agent",
        "turn_id": "turn",
        "model": "local",
        "transcript_path": ROOT + "/log",
        "effort": {"level": "low"},
    }
    assert (await claude_pre(enriched, binding, broker)).decision == "allow"
    count = len(broker.calls)
    replay = await claude_pre(enriched, binding, broker)
    reason = json.loads(json.loads(replay.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    assert replay.decision == "deny" and reason["execution_status"] == "unknown"
    assert [method for method, _ in broker.calls[count:]] == ["native.resolve"]


async def test_failure_schema_invalid_and_observe_rpc_error(binding, event):
    broker = Broker(binding)
    await claude_pre(event, binding, broker)
    assert (
        await claude_failure(
            {**event, "hook_event_name": "PostToolUseFailure", "error": 1, "is_interrupt": False},
            binding,
            broker,
        )
    ).exit_code == 2
    broker.fail = "result.observe"
    assert (
        await claude_post({**event, "hook_event_name": "PostToolUse", "tool_response": {}}, binding, broker)
    ).exit_code == 2


def mutate_config(launch, change):
    content = {**launch.config.content, **change}
    config = replace(launch.config, content=content, sha256=digest(content))
    return replace(
        launch,
        config=config,
        binding=replace(launch.binding, effective_config_sha256=config.sha256),
        isolation=replace(launch.isolation, config_sha256=config.sha256),
    )


@pytest.mark.parametrize(
    "change",
    [
        {"acknowledge_cooperative_limits": False},
        {"synchronous": False},
        {"on_failure": "continue"},
        {"hook_timeout_seconds": 10},
        {"runtime_sha256": "0" * 64},
        {"unsupported_reachable": ["Agent"]},
        {"profile": "unknown"},
    ],
)
def test_config_prerequisite_refusal(launch, change):
    changed = mutate_config(launch, change)
    with pytest.raises(ValueError):
        claude_configuration(changed)


@pytest.mark.parametrize(
    "change",
    [
        {"relay_gateway_url": "file:///root"},
        {"relay_gateway_url": "http://relay.example.test:8000"},
        {"relay_gateway_url": "https://secret:credential@example.test"},
        {"relay_registration_digest": "bad"},
        {"synchronous": 1},
        {"native_settings": []},
    ],
)
def test_malformed_capability_input(launch, change):
    with pytest.raises(ValueError):
        claude_capabilities(launch.runtime, mutate_config(launch, change).config, launch.isolation)


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("runtime", "wrong-version"),
        ("isolation", "unverified"),
        ("isolation", "wrong-binary"),
        ("isolation", "wrong-config"),
        ("config", "wrong-digest"),
    ],
)
def test_runtime_evidence_mismatches_do_not_claim_supported(launch, attribute, value):
    if value == "wrong-version":
        changed = replace(launch, runtime=replace(launch.runtime, version="2.1.999"))
    elif value == "unverified":
        changed = replace(launch, isolation=replace(launch.isolation, verified=False))
    elif value == "wrong-binary":
        changed = replace(launch, isolation=replace(launch.isolation, binary_sha256="0" * 64))
    elif value == "wrong-config":
        changed = replace(launch, isolation=replace(launch.isolation, config_sha256="0" * 64))
    else:
        changed = replace(launch, config=replace(launch.config, sha256="0" * 64))
    report = claude_capabilities(changed.runtime, changed.config, changed.isolation)
    assert report.predicates["scratch_path_conformance"] != "verified"
    with pytest.raises(ValueError):
        claude_configuration(changed)


@pytest.mark.parametrize(
    "change",
    [
        {"env": {"PRIVATE_KEY": "should not be copied"}},
        {"hooks": {}},
        {"enabledPlugins": {"untrusted": True}},
        {"permissions": {"allow": ["Agent"], "deny": ["Bash"]}},
    ],
)
def test_unreviewed_native_settings_rejected(launch, change):
    changed = mutate_config(
        launch, {"native_settings": {**launch.config.content["native_settings"], **change}}
    )
    with pytest.raises(ValueError):
        claude_configuration(changed)


@pytest.mark.parametrize(
    "change",
    [
        {"hook_command": ()},
        {"hook_command": ("relative/python",)},
        {"cli_args": ("--bare",)},
        {"runtime_dir": "/outside"},
        {"scratch_root": ROOT + "/other"},
    ],
)
def test_configuration_rejects_launch_overrides(launch, change):
    with pytest.raises(ValueError):
        claude_configuration(replace(launch, **change))


async def test_excessive_denial_has_safe_bounded_fallback(binding, event):
    broker = AlterBroker(
        binding,
        "call.authorize",
        lambda r: {
            "decision": {
                **r["decision"],
                "status": "denied",
                "permit_id": None,
                "writ_sha256": None,
                "feedback": {"message": "x" * 30000},
            }
        },
    )
    reply = await claude_pre(event, binding, broker)
    assert reply.decision == "deny" and reply.exit_code == 0 and reply.stderr == ""
    assert len(reply.stdout.encode()) <= binding.limits.feedback_bytes
    value = json.loads(json.loads(reply.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    assert value["feedback_truncated"] is True and value["omitted_paths"] == ["/message"]


async def test_native_name_alias_stays_in_native_invocation(binding, event):
    native_name = "local_append"
    alias = replace(binding.tool_bindings[0], native_name=native_name)
    changed = replace(binding, tool_bindings=(alias,))
    broker = Broker(changed)
    reply = await claude_pre({**event, "tool_name": native_name}, changed, broker)
    assert reply.decision == "allow"
    assert broker.calls[1][1]["invocation"]["tool_name"] == native_name
    assert broker.calls[1][1]["invocation"]["arguments"] == event["tool_input"]


def test_enforced_profile_returns_capability_error_before_binding(launch):
    changed = replace(launch, binding=replace(launch.binding, profile="native-claude-enforced-v1"))
    with pytest.raises(ValueError) as exc:
        claude_configuration(changed)
    assert exc.value.code == "unsupported_runtime_capability"


@pytest.mark.parametrize(
    "change",
    [
        {"hooks": {}},
        {"hooks": {"PreToolUse": []}},
        {"permissions": {}},
        {"env": {"UNREVIEWED": "value"}},
        {"enabledPlugins": {"untrusted": True}},
    ],
)
def test_actual_native_settings_are_required_for_failure_denial_evidence(launch, change):
    changed = mutate_config(
        launch, {"native_settings": {**launch.config.content["native_settings"], **change}}
    )
    report = claude_capabilities(changed.runtime, changed.config, changed.isolation)
    assert report.predicates["failure_is_denial"] != "verified"
    with pytest.raises(ValueError):
        claude_configuration(changed)


@pytest.mark.parametrize(
    "change",
    [
        {"async": True},
        {"onFailure": "continue"},
        {"timeout": 1},
        {"args": ["wrong"]},
        {"command": "relative"},
        {"type": "prompt"},
    ],
)
def test_async_or_nonblocking_hook_cannot_claim_failure_denial(launch, change):
    settings = json.loads(json.dumps(launch.config.content["native_settings"]))
    settings["hooks"]["PreToolUse"][0]["hooks"][0].update(change)
    changed = mutate_config(launch, {"native_settings": settings})
    report = claude_capabilities(changed.runtime, changed.config, changed.isolation)
    assert report.predicates["failure_is_denial"] != "verified"


async def test_real_rpc_client_seam(binding, event, native_test_dir):
    import asyncio
    import struct

    from nemo_relay_nomos.native_contracts import Activation
    from nemo_relay_nomos.native_rpc import BrokerClient

    socket_path = native_test_dir / "rpc.sock"
    broker = Broker(binding)
    envelopes = []

    async def connected(reader, writer):
        size = struct.unpack("!I", await reader.readexactly(4))[0]
        request = json.loads(await reader.readexactly(size))
        await reader.read()
        envelopes.append(request)
        response = {
            "v": request["v"],
            "id": request["id"],
            "ok": True,
            "error": None,
            "result": await broker.call(request["method"], request["payload"]),
        }
        raw = json.dumps(response).encode()
        writer.write(struct.pack("!I", len(raw)) + raw)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(connected, path=socket_path)
    try:
        client = BrokerClient(
            str(socket_path),
            "native",
            b"n" * 32,
            Activation("act", "epoch", PROFILE, "cooperative"),
            binding.limits,
        )
        reply = await claude_pre(event, binding, client)
        assert reply.decision == "allow"
        assert [item["method"] for item in envelopes] == ["native.resolve", "call.authorize", "call.claim"]
        assert all(item["activation"] == "act" and item["epoch"] == "epoch" for item in envelopes)
        assert all(item["role"] == "native" for item in envelopes)
    finally:
        server.close()
        await server.wait_closed()
        socket_path.unlink(missing_ok=True)


@pytest.mark.parametrize(
    "arguments",
    [
        {"value": "\ud800"},
        {"\ud800": "value"},
        {"value": 10**640},
        {"value": float("inf")},
        {"value": {1: "not JSON"}},
    ],
)
async def test_noncanonical_json_never_reaches_rpc(binding, event, arguments):
    broker = Broker(binding)
    reply = await claude_pre({**event, "tool_input": arguments}, binding, broker)
    assert reply.decision == "deny" and not broker.calls


@pytest.mark.parametrize("status", ["not_executed", "unknown"])
async def test_broker_correlation_refusal_keeps_execution_status(binding, event, status):
    from nemo_relay_nomos.native_contracts import NativeError

    class Refusal:
        calls = []

        async def call(self, method, payload):
            self.calls.append(method)
            raise NativeError("native_correlation_unavailable", status, "private diagnostic")

    broker = Refusal()
    reply = await claude_pre(event, binding, broker)
    reason = json.loads(json.loads(reply.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    assert reply.decision == "deny" and reason["execution_status"] == status
    assert broker.calls == ["native.resolve"] and "private diagnostic" not in reply.stdout


async def test_claim_reply_uncertainty_never_retries_or_claims_no_execution(binding, event):
    broker = Broker(binding)
    broker.fail = "call.claim"
    reply = await claude_pre(event, binding, broker)
    assert reply.decision == "deny"
    reason = json.loads(json.loads(reply.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    assert reason["execution_status"] == "unknown"
    assert [m for m, _ in broker.calls].count("call.claim") == 1


@pytest.mark.parametrize(
    "result,outcome,finality",
    [
        ({"isError": True}, "failure", "terminal"),
        ({"isError": False}, "success", "terminal"),
        ({"isError": "false"}, "unknown", "unknown"),
        ({"interrupted": True}, "cancelled", "unknown"),
    ],
)
async def test_post_error_and_interrupt_indicators_are_honest(binding, event, result, outcome, finality):
    broker = Broker(binding)
    await claude_pre(event, binding, broker)
    reply = await claude_post(
        {**event, "hook_event_name": "PostToolUse", "tool_response": result}, binding, broker
    )
    assert reply.decision == "observed"
    observation = broker.calls[-1][1]["observation"]
    assert observation["outcome"] == outcome and observation["finality"] == finality


def test_supported_native_print_model_and_output_flags(launch):
    args = (
        "-p",
        "Read the toy marker.",
        "--model",
        "claude-sonnet-4-6",
        "--verbose",
        "--output-format",
        "stream-json",
    )
    configured = claude_configuration(replace(launch, cli_args=args))
    assert configured.argv[1 : len(args) + 1] == args
    assert (
        configured.argv[configured.argv.index("--session-id") + 1] == launch.binding.session.native_session_id
    )


@pytest.mark.parametrize(
    "args",
    [
        ("--model",),
        ("--model", "--bare"),
        ("--output-format", "unknown"),
        ("--input-format", "stream-json"),
        ("--plugin-dir", ROOT),
        ("--settings", ROOT + "/other"),
        ("one", "two"),
        ("--background",),
    ],
)
def test_only_reviewed_native_cli_flags_are_allowed(launch, args):
    with pytest.raises(ValueError):
        claude_configuration(replace(launch, cli_args=args))


@pytest.fixture
def operator_case(launch, native_test_dir, linux_native_host):
    import socket
    import time

    root = native_test_dir / "work dir"
    root.mkdir(mode=0o700)
    runtime_dir = root / "r"
    runtime_dir.mkdir(mode=0o700)
    executable = root / "claude-fixture"
    executable.write_bytes(b"fixture native image - tests never execute this")
    executable.chmod(0o600)
    runtime = replace(
        launch.runtime,
        executable=str(executable),
        executable_sha256=hashlib.sha256(executable.read_bytes()).hexdigest(),
    )
    tool = replace(
        launch.binding.tool_bindings[0],
        context=replace(launch.binding.tool_bindings[0].context, cwd=str(root)),
    )
    session = replace(launch.binding.session, native_session_id="11111111-1111-4111-8111-111111111111")
    binding = replace(launch.binding, runtime=runtime, tool_bindings=(tool,), session=session)
    manifest_path = str(root / "native-manifest.json")
    hook_command = (
        "/fixture/install dir/python",
        "-m",
        "nemo_relay_nomos.native_claude",
        "--manifest",
        manifest_path,
    )
    settings = json.loads(json.dumps(launch.config.content["native_settings"]))
    for kind, command in (("PreToolUse", "pre"), ("PostToolUse", "post"), ("PostToolUseFailure", "failure")):
        settings["hooks"][kind][0]["hooks"][0]["command"] = hook_command[0]
        settings["hooks"][kind][0]["hooks"][0]["args"] = [*hook_command[1:], command]
    content = {
        **launch.config.content,
        "native_settings": settings,
        "tool_bindings": [wire(tool)],
        "runtime_sha256": runtime.executable_sha256,
    }
    config = replace(launch.config, content=content, sha256=digest(content))
    spec = replace(
        launch,
        runtime=runtime,
        config=config,
        scratch_root=str(root),
        runtime_dir=str(runtime_dir),
        binding=replace(binding, effective_config_sha256=config.sha256),
        hook_command=hook_command,
        isolation=replace(
            launch.isolation,
            scratch_root=str(root),
            runtime_dir=str(runtime_dir),
            binary_sha256=runtime.executable_sha256,
            config_sha256=config.sha256,
        ),
    )
    configured = claude_configuration(spec)

    def write(name, value):
        path = root / name
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value))
        path.chmod(0o600)
        return path

    for name, value in configured.files.items():
        write(name, value)
    credential = write("native.credential", "private-role-test-credential\n")
    client_file = write(
        "broker-native-client.json",
        {
            "schema_version": 1,
            "socket_path": str(runtime_dir / "b.sock"),
            "role": "native",
            "credential": {"file": str(credential)},
        },
    )
    now = time.time()
    readiness = {
        "schema_version": 1,
        "kind": "native-readiness",
        "activation_id": "act",
        "epoch": "epoch",
        "route_id": "route",
        "config_sha256": config.sha256,
        "registration_sha256": content["relay_registration_digest"],
        "binding_evidence_sha256": "3" * 64,
        "gateway_canary_sha256": "4" * 64,
        "isolation_trace_sha256": spec.isolation.trace_sha256,
        "checked_at": now - 1,
        "expires_at": now + 30,
        "ready": True,
    }
    readiness_file = write("native-readiness.json", readiness)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(runtime_dir / "b.sock"))
    (runtime_dir / "b.sock").chmod(0o600)
    listener.listen()
    case = {
        "root": root,
        "manifest": manifest_path,
        "spec": spec,
        "config": configured,
        "write": write,
        "client_file": client_file,
        "readiness": readiness,
        "readiness_file": readiness_file,
        "credential": credential,
        "endpoint": runtime_dir / "b.sock",
    }
    try:
        yield case
    finally:
        listener.close()


def test_main_configuration_prepares_files_without_readiness(operator_case, capsys):
    case = operator_case
    case["readiness_file"].unlink()
    case["client_file"].unlink()
    assert claude_main(["configuration", "--manifest", case["manifest"]]) == 0
    manifest = json.loads(case["root"].joinpath("native-manifest.json").read_text())
    assert set(manifest) == {"schema_version", "kind", "launch_spec", "broker_client_file", "readiness_file"}
    assert manifest["kind"] == "native-launch"
    assert "private-role" not in json.dumps(manifest)
    assert case["root"].joinpath("native-manifest.json").stat().st_mode & 0o777 == 0o600
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("legacy", [False, True])
def test_main_launch_uses_actual_pinned_argv_with_explicit_environment(operator_case, monkeypatch, legacy):
    from types import SimpleNamespace

    import nemo_relay_nomos.native_claude as module

    case = operator_case
    if legacy:
        from pathlib import Path

        manifest = json.loads(Path(case["manifest"]).read_text())
        del manifest["launch_spec"]["binding"]["observed_tool_inventory"]
        case["write"](case["manifest"], json.dumps(manifest, sort_keys=True, separators=(",", ":")))
    seen = []
    monkeypatch.setenv("NOMOS_SIGNING_KEY", "do-not-inherit")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "do-not-inherit")
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: seen.append((args, kwargs)) or SimpleNamespace(returncode=7),
    )
    assert claude_main(["--manifest", case["manifest"], "launch"]) == 7
    args, kwargs = seen[0]
    assert args[0] == case["config"].argv and kwargs["cwd"] == str(case["root"])
    assert kwargs["env"]["ANTHROPIC_BASE_URL"] == case["spec"].gateway_url
    assert "NOMOS_SIGNING_KEY" not in kwargs["env"]
    assert "do-not-inherit" not in json.dumps(kwargs)
    assert "shell" not in kwargs


@pytest.mark.parametrize("command", ["pre", "post", "failure"])
def test_main_hook_uses_frozen_binding_and_native_role(operator_case, monkeypatch, capsys, command):
    import asyncio
    import io

    import nemo_relay_nomos.native_claude as module

    case = operator_case
    binding = case["spec"].binding
    broker = Broker(binding)
    event = {
        "hook_event_name": "PreToolUse",
        "session_id": binding.session.native_session_id,
        "cwd": str(case["root"]),
        "tool_name": TOOL,
        "tool_input": {"value": "marker"},
        "tool_use_id": "call-1",
    }
    if command != "pre":
        asyncio.run(claude_pre(event, binding, broker))
        if command == "post":
            event.update(hook_event_name="PostToolUse", tool_response={"ok": True})
        else:
            event.update(hook_event_name="PostToolUseFailure", error="toy failure", is_interrupt=False)
    seen = []
    monkeypatch.setattr(module, "BrokerClient", lambda *args: seen.append(args) or broker)
    monkeypatch.setattr(module.sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(event).encode())))
    assert claude_main([command, "--manifest", case["manifest"]]) == 0
    assert seen[0][1] == "native" and seen[0][2] == b"private-role-test-credential"
    output = capsys.readouterr()
    assert "private-role" not in output.out + output.err
    if command == "pre":
        assert json.loads(output.out)["hookSpecificOutput"]["permissionDecision"] == "allow"
    else:
        assert output.out == "{}"
        assert broker.calls[-1][1]["deadline"] == case["readiness"]["expires_at"]


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": True},
        {"kind": "wrong"},
        {"ready": False},
        {"epoch": "other"},
        {"activation_id": "other"},
        {"config_sha256": "0" * 64},
        {"registration_sha256": "0" * 64},
        {"isolation_trace_sha256": "0" * 64},
        {"checked_at": 1, "expires_at": 2},
        {"checked_at": "now"},
        {"expires_at": 1e100},
        {"binding_evidence_sha256": "not-digest"},
        {"extra": True},
    ],
)
def test_main_readiness_denies_before_native_process(operator_case, monkeypatch, change):
    import nemo_relay_nomos.native_claude as module

    case = operator_case
    case["write"]("native-readiness.json", {**case["readiness"], **change})
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: pytest.fail("native process must not run"))
    assert claude_main(["--manifest", case["manifest"], "launch"]) == 2


@pytest.mark.parametrize(
    "bad", ["wrong-role", "version", "extra", "mode", "symlink", "missing", "blank", "credential-mode"]
)
def test_main_protected_client_and_credentials(operator_case, event, monkeypatch, bad):
    import io

    import nemo_relay_nomos.native_claude as module

    case = operator_case
    actual_event = event | {
        "session_id": case["spec"].binding.session.native_session_id,
        "cwd": str(case["root"]),
    }
    monkeypatch.setattr(module.sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(actual_event).encode())))
    monkeypatch.setattr(
        module,
        "BrokerClient",
        lambda *args: pytest.fail("invalid credentials must be refused before broker construction"),
    )
    value = json.loads(case["client_file"].read_text())
    if bad == "wrong-role":
        case["write"]("broker-native-client.json", {**value, "role": "supervisor"})
    elif bad == "version":
        case["write"]("broker-native-client.json", {**value, "schema_version": True})
    elif bad == "extra":
        case["write"]("broker-native-client.json", {**value, "auth": "forbidden"})
    elif bad == "mode":
        case["client_file"].chmod(0o644)
    elif bad == "symlink":
        case["client_file"].unlink()
        case["client_file"].symlink_to(case["credential"])
    elif bad == "missing":
        case["credential"].unlink()
    elif bad == "blank":
        case["write"]("native.credential", "\n")
    else:
        case["credential"].chmod(0o644)
    assert claude_main(["--manifest", case["manifest"], "pre"]) == 2


@pytest.mark.parametrize(
    "raw",
    [
        b"{}",
        b'{"schema_version":1,"schema_version":1}',
        b"[]",
        b'{"x":NaN}',
        b'{"x":"\xff"}',
        b'{"schema_version":true}',
        b" " * 65537,
    ],
)
def test_main_strict_manifest_parser(operator_case, raw):
    path = operator_case["root"] / "native-manifest.json"
    path.write_bytes(raw)
    assert claude_main(["launch", "--manifest", str(path)]) == 2


@pytest.mark.parametrize(
    "bad", ["binary", "settings", "manifest-sidecar", "directory", "socket-mode", "hook-stdin"]
)
def test_main_mismatches_refuse_dispatch(operator_case, monkeypatch, bad):
    import io

    import nemo_relay_nomos.native_claude as module

    case = operator_case
    if bad == "binary":
        case["root"].joinpath("claude-fixture").write_bytes(b"changed")
    elif bad == "settings":
        case["write"]("claude-config/settings.json", "{}")
    elif bad == "manifest-sidecar":
        manifest = json.loads(case["root"].joinpath("native-manifest.json").read_text())
        manifest["broker_client_file"] = {"file": str(case["root"] / "wrong.json")}
        case["write"]("native-manifest.json", manifest)
    elif bad == "directory":
        case["root"].chmod(0o755)
    elif bad == "socket-mode":
        case["endpoint"].chmod(0o666)
    else:
        monkeypatch.setattr(module.sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"broken"')))
        assert claude_main(["pre", "--manifest", case["manifest"]]) == 2
        return
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: pytest.fail("native process must not run"))
    assert claude_main(["launch", "--manifest", case["manifest"]]) == 2


@pytest.mark.parametrize(
    "args,expected",
    [
        ([], 2),
        (["--help"], 0),
        (["--manifest"], 2),
        (["--manifest", "/x", "other"], 2),
        (["--manifest", "/x", "--manifest", "/y", "pre"], 2),
    ],
)
def test_main_cli_exact_argument_shape(args, expected):
    assert claude_main(args) == expected


@pytest.mark.parametrize(
    "limits",
    [
        {"rpc_bytes": 1048577},
        {"rpc_seconds": 16},
        {"feedback_bytes": 0},
        {"observation_bytes": -1},
        {"retention_seconds": True},
        {"response_seconds": float("nan")},
    ],
)
async def test_limits_are_lower_only(binding, event, limits):
    broker = Broker(binding)
    invalid = replace(binding, limits=replace(binding.limits, **limits))
    assert (await claude_pre(event, invalid, broker)).decision == "deny"
    assert not broker.calls


def test_native_settings_must_call_the_actual_nominal_bridge(launch):
    command = ("/fixture/python", "-c", "print allow")
    with pytest.raises(ValueError):
        claude_configuration(replace(launch, hook_command=command))


@pytest.mark.parametrize(
    "result",
    [
        {"stdout": "launched", "backgroundTaskId": "task-1"},
        {"stdout": "launched", "backgroundedByUser": True},
        {"stdout": "launched", "timedOutAfterMs": 1000},
    ],
)
async def test_native_auto_background_results_are_launch_observations(binding, event, result):
    tool = replace(binding.tool_bindings[0], provider_name="Bash", native_name="Bash")
    binding = replace(binding, tool_bindings=(tool,), supported_tools=("Bash",))
    event = {**event, "tool_name": "Bash", "tool_input": {"command": "printf marker"}}
    broker = Broker(binding)
    await claude_pre(event, binding, broker)
    assert (
        await claude_post(
            {**event, "hook_event_name": "PostToolUse", "tool_response": result}, binding, broker
        )
    ).decision == "observed"
    observation = broker.calls[-1][1]["observation"]
    assert observation["finality"] == "launch" and observation["outcome"] == "unknown"
    assert observation["complete"] is False


@pytest.mark.parametrize(
    "reason", ["雪" * 6000, "雪" * 10000, '\\"\n雪' * 6000], ids=["fits", "oversize", "escaping"]
)
async def test_denial_utf8_budget_preserves_structured_feedback(binding, event, reason):
    feedback = {
        "version": "nomos-native/v1",
        "status": "denied",
        "execution_status": "not_executed",
        "guarantee_level": "cooperative",
        "decision_id": "decision-1",
        "council": {
            "status": "denied",
            "guidance": ["Use a read-only check"],
            "missing_permissions": ["write"],
            "retryable": True,
            "reasoning": {"reason": reason},
        },
        "feedback_truncated": False,
        "omitted_paths": [],
    }
    broker = AlterBroker(
        binding,
        "call.authorize",
        lambda r: {
            "decision": {
                **r["decision"],
                "status": "denied",
                "permit_id": None,
                "writ_sha256": None,
                "feedback": feedback,
            }
        },
    )
    reply = await claude_pre(event, binding, broker)
    assert reply.decision == "deny" and reply.exit_code == 0 and reply.stderr == ""
    assert len(reply.stdout.encode("utf-8")) <= binding.limits.feedback_bytes
    output = json.loads(reply.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    received = json.loads(output["permissionDecisionReason"])
    assert received["council"]["guidance"] == feedback["council"]["guidance"]
    assert received["council"]["missing_permissions"] == ["write"]
    assert received["decision_id"] == "decision-1"
    assert received["status"] == "denied" and received["execution_status"] == "not_executed"
    if reason == "雪" * 6000:
        assert received == feedback
    else:
        assert received["feedback_truncated"] is True
        assert "/council/reasoning/reason" in received["omitted_paths"]
        assert reason.startswith(received["council"]["reasoning"]["reason"])
    assert feedback["feedback_truncated"] is False and feedback["omitted_paths"] == []
    assert [method for method, _ in broker.calls] == ["native.resolve", "call.authorize"]


def test_configuration_preparation_requires_only_first_six_predicates(launch, monkeypatch):
    import nemo_relay_nomos.native_claude as adapter

    report = claude_capabilities(launch.runtime, launch.config, launch.isolation)
    report = replace(
        report,
        predicates={**report.predicates, "failure_is_denial": "unknown"},
        limits=(*report.limits, "failure_is_denial has not been measured."),
    )
    monkeypatch.setattr(adapter, "claude_capabilities", lambda *args: report)
    configured = claude_configuration(launch)
    assert "failure_is_denial has not been measured." in configured.limitations
    settings = json.loads(configured.files[ROOT + "/claude-config/settings.json"])
    for event in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
        hook = settings["hooks"][event][0]["hooks"][0]
        assert hook["onFailure"] == "block" and hook["timeout"] >= 20


def structural_preparation(launch):
    import shlex

    command = (
        "/fixture/install dir/python",
        "-m",
        "nemo_relay_nomos.native_claude",
        "--manifest",
        "/fixture/work dir/native-manifest.json",
    )
    settings = json.loads(json.dumps(launch.config.content["native_settings"]))
    for kind, verb in (("PreToolUse", "pre"), ("PostToolUse", "post"), ("PostToolUseFailure", "failure")):
        entry = settings["hooks"][kind][0]
        entry["matcher"] = TOOL
        entry["hooks"][0].pop("args")
        entry["hooks"][0]["command"] = shlex.join((*command, verb))
    return replace(mutate_config(launch, {"native_settings": settings}), hook_command=command)


def test_structural_hook_quotes_long_install_and_manifest_paths(launch):
    import shlex

    spec = structural_preparation(launch)
    executable = "/fixture/" + "long install/" * 14 + "python"
    manifest = "/fixture/" + "work dir/" * 8 + "native-manifest.json"
    command = (executable, "-m", "nemo_relay_nomos.native_claude", "--manifest", manifest)
    settings = json.loads(json.dumps(spec.config.content["native_settings"]))
    for event, verb in (("PreToolUse", "pre"), ("PostToolUse", "post"), ("PostToolUseFailure", "failure")):
        settings["hooks"][event][0]["hooks"][0]["command"] = shlex.join((*command, verb))
    changed = replace(mutate_config(spec, {"native_settings": settings}), hook_command=command)
    result = claude_configuration(changed)
    normalized = json.loads(result.files[ROOT + "/claude-config/settings.json"])
    hook = normalized["hooks"]["PreToolUse"][0]["hooks"][0]
    assert (hook["command"], *hook["args"]) == (*command, "pre")


def test_structural_preparation_emits_safe_hooks_without_sidecars(launch):
    spec = structural_preparation(launch)
    configured = claude_configuration(spec)
    settings = json.loads(configured.files[ROOT + "/claude-config/settings.json"])
    for kind, verb in (("PreToolUse", "pre"), ("PostToolUse", "post"), ("PostToolUseFailure", "failure")):
        hook = settings["hooks"][kind][0]["hooks"][0]
        assert hook["command"] == spec.hook_command[0]
        assert hook["args"] == [*spec.hook_command[1:], verb]
        assert hook["timeout"] >= 20 and hook["onFailure"] == "block"
    assert configured.config_sha256 == spec.config.sha256
    assert spec.config.content["native_settings"]["hooks"]["PreToolUse"][0]["matcher"] == TOOL


@pytest.mark.parametrize("command", ["launch", "pre", "post", "failure"])
def test_structural_preparation_never_silently_upgrades_actual_launch(operator_case, monkeypatch, command):
    import nemo_relay_nomos.native_claude as module

    case = operator_case
    spec = structural_preparation(case["spec"])
    # Deliberately install generated normalized bytes too: production must still refuse.
    configured = claude_configuration(spec)
    for name, value in configured.files.items():
        case["write"](name, value)
    seen = []
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: seen.append("process"))
    monkeypatch.setattr(module, "BrokerClient", lambda *a: seen.append("broker"))
    assert claude_main([command, "--manifest", case["manifest"]]) == 2
    assert seen == []


def test_readiness_registration_hash_is_value_only(operator_case, monkeypatch):
    from types import SimpleNamespace

    import nemo_relay_nomos.native_claude as module

    case = operator_case
    manifest = {
        "names": ["native-intent-h1", "native-intent-h2", "native-intent-stream-h2"],
        "surfaces": ["llm.request", "llm.execute", "llm.stream.execute"],
        "sdk_version": "1.0.0",
        "capture_registered": True,
    }
    expected = "beb33fc27522fd8da4dfc7cb1ff2e361c7632e0b4a16c3b9c4f9a040d4157fd2"  # pragma: allowlist secret -- SHA-256 of the synthetic registration manifest
    assert digest(manifest) == expected
    spec = mutate_config(case["spec"], {"relay_registration_digest": expected})
    for name, value in claude_configuration(spec).files.items():
        case["write"](name, value)
    readiness = {**case["readiness"], "config_sha256": spec.config.sha256, "registration_sha256": expected}
    case["write"]("native-readiness.json", readiness)
    seen = []
    monkeypatch.setattr(
        module.subprocess, "run", lambda *a, **k: seen.append(a) or SimpleNamespace(returncode=0)
    )
    assert claude_main(["launch", "--manifest", case["manifest"]]) == 0
    assert len(seen) == 1
    wrapper = {
        "schema_version": 1,
        "kind": "native-relay-registration",
        "activation_id": "act",
        "epoch": "epoch",
        "route_id": "route",
        "registration": manifest,
    }
    for change in (
        {"registration_sha256": digest(wrapper)},
        {"epoch": "replayed"},
        {"activation_id": "other"},
    ):
        case["write"]("native-readiness.json", {**readiness, **change})
        assert claude_main(["launch", "--manifest", case["manifest"]]) == 2
    assert len(seen) == 1


@pytest.mark.parametrize(
    "change",
    [
        "empty",
        "unknown-matcher",
        "missing-coverage",
        "async",
        "continue",
        "foreign-command",
        "bad-args",
        "extra-key",
    ],
)
def test_structural_preparation_denies_unsafe_hooks(launch, change):
    spec = structural_preparation(launch)
    settings = json.loads(json.dumps(spec.config.content["native_settings"]))
    entry = settings["hooks"]["PreToolUse"][0]
    hook = entry["hooks"][0]
    if change == "empty":
        settings["hooks"]["PreToolUse"] = []
    elif change == "unknown-matcher":
        entry["matcher"] = TOOL + "|Agent"
    elif change == "missing-coverage":
        entry["matcher"] = "Read"
    elif change == "async":
        hook["async"] = True
    elif change == "continue":
        hook["onFailure"] = "continue"
    elif change == "foreign-command":
        hook["command"] = "/fixture/python -c 'print allow'"
    elif change == "bad-args":
        hook["args"] = "pre"
    else:
        hook["unreviewed"] = True
    with pytest.raises(ValueError):
        claude_configuration(mutate_config(spec, {"native_settings": settings}))


@pytest.mark.parametrize("command", ["launch", "pre", "post", "failure"])
def test_bound_but_normalized_settings_cannot_reuse_old_readback(operator_case, monkeypatch, command):
    import shlex

    import nemo_relay_nomos.native_claude as module

    case = operator_case
    spec = case["spec"]
    settings = json.loads(json.dumps(spec.config.content["native_settings"]))
    for kind, verb in (("PreToolUse", "pre"), ("PostToolUse", "post"), ("PostToolUseFailure", "failure")):
        entry = settings["hooks"][kind][0]
        entry["matcher"] = TOOL
        entry["hooks"][0].pop("args")
        entry["hooks"][0]["command"] = shlex.join((*spec.hook_command, verb))
    changed = mutate_config(spec, {"native_settings": settings})
    for name, value in claude_configuration(changed).files.items():
        case["write"](name, value)
    seen = []
    monkeypatch.setattr(module, "BrokerClient", lambda *a: seen.append("broker"))
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: seen.append("process"))
    assert claude_main([command, "--manifest", case["manifest"]]) == 2
    assert seen == []


@pytest.mark.parametrize("blocking", [True, False])
def test_capability_limits_identify_every_unverified_cooperative_guarantee(launch, blocking):
    settings = json.loads(json.dumps(launch.config.content["native_settings"]))
    if not blocking:
        settings["hooks"]["PreToolUse"][0]["hooks"][0]["onFailure"] = "continue"
    spec = mutate_config(launch, {"native_settings": settings})
    report = claude_capabilities(spec.runtime, spec.config, spec.isolation)
    assert report.supports_enforced is False
    for predicate in ("failure_is_denial", "final_input_binding", "protected_origin", "protected_signer"):
        if report.predicates[predicate] != "verified":
            assert predicate in report.limits, (
                f"input=blocking:{blocking},predicate:{predicate}: "
                "broker cannot admit this cooperative report without the exact limit identifier"
            )
    assert any("same-UID" in limit for limit in report.limits)
    assert any("independent effects" in limit for limit in report.limits)


def test_generated_exec_hooks_bind_manifest_and_verb_without_shell_parsing(launch):
    configured = claude_configuration(launch)
    settings = json.loads(configured.files[ROOT + "/claude-config/settings.json"])
    for event, verb in (("PreToolUse", "pre"), ("PostToolUse", "post"), ("PostToolUseFailure", "failure")):
        hook = settings["hooks"][event][0]["hooks"][0]
        native_argv = (hook["command"], *hook["args"])
        assert native_argv == (*launch.hook_command, verb), f"input={event}: wrong exec argv"
        manifest_index = native_argv.index("--manifest")
        assert native_argv[manifest_index + 1] == ROOT + "/native-manifest.json"
        assert hook["onFailure"] == "block" and hook["timeout"] >= 20


async def test_native_bash_effort_metadata_reaches_exact_claim(binding):
    actual = {
        "session_id": binding.session.native_session_id,
        "transcript_path": ROOT + "/transcript.jsonl",
        "cwd": ROOT,
        "prompt_id": "fixture-prompt",
        "permission_mode": "dontAsk",
        "effort": {"level": "high"},
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "printf marker", "description": "Test output"},
        "tool_use_id": "toolu_test_001",
    }
    template = binding.tool_bindings[0]
    tool = replace(
        template,
        provider_name="Bash",
        native_name="Bash",
        context=replace(template.context, cwd=actual["cwd"]),
    )
    bound = replace(
        binding,
        tool_bindings=(tool,),
        supported_tools=("Bash",),
        session=replace(binding.session, native_session_id=actual["session_id"]),
    )
    broker = Broker(bound)
    before = json.dumps(actual, sort_keys=True)
    reply = await claude_pre(actual, bound, broker)
    assert reply.decision == "allow"
    assert [method for method, _ in broker.calls] == ["native.resolve", "call.authorize", "call.claim"]
    invocation = broker.calls[1][1]["invocation"]
    assert invocation["arguments"] == actual["tool_input"]
    assert invocation["context"] == wire(tool.context)
    assert invocation["native"]["native_call_id"] == actual["tool_use_id"]
    assert "effort" not in invocation
    assert json.dumps(actual, sort_keys=True) == before


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", "max"])
async def test_known_effort_object_is_inert_for_all_tool_hook_kinds(binding, event, level):
    broker = Broker(binding)
    event = {**event, "effort": {"level": level}}
    assert (await claude_pre(event, binding, broker)).decision == "allow"
    post = {**event, "hook_event_name": "PostToolUse", "tool_response": {"ok": True}}
    assert (await claude_post(post, binding, broker)).decision == "observed"
    failure = {**event, "hook_event_name": "PostToolUseFailure", "error": "toy error", "is_interrupt": False}
    assert (await claude_failure(failure, binding, broker)).decision == "observed"
    assert all("effort" not in payload for _, payload in broker.calls)


@pytest.mark.parametrize(
    "effort",
    [
        None,
        False,
        "high",
        [],
        {},
        {"level": False},
        {"level": 1},
        {"level": "unknown"},
        {"level": "h" * 1024},
        {"level": {"high": True}},
        {"level": "high", "cwd": ROOT},
        {"level": "high", "session_id": "forged"},
    ],
)
async def test_unknown_or_unbounded_effort_denies_before_rpc(binding, event, effort):
    broker = Broker(binding)
    assert (await claude_pre({**event, "effort": effort}, binding, broker)).decision == "deny"
    assert broker.calls == []


@pytest.mark.parametrize(
    "change",
    [
        {"session_id": "forged"},
        {"agent_id": "child"},
        {"cwd": "/work/../outside"},
        {"tool_name": "Agent"},
        {"tool_input": {"nomos": {}}},
        {"tool_input": {"run_in_background": True}},
        {"activation": "forged"},
    ],
)
async def test_known_effort_does_not_relax_security_fields(binding, event, change):
    broker = Broker(binding)
    reply = await claude_pre({**event, "effort": {"level": "high"}, **change}, binding, broker)
    assert reply.decision == "deny" and broker.calls == []


@pytest.mark.parametrize("command", ["post", "failure"])
def test_terminal_refusal_diagnostic(operator_case, capsys, command):
    case = operator_case
    case["write"]("native-readiness.json", case["readiness"] | {"ready": False})
    assert claude_main([command, "--manifest", case["manifest"]]) == 2
    assert capsys.readouterr().err.strip() == "Nomos could not confirm the tool outcome."


@pytest.mark.parametrize(
    "gateway",
    ["https://relay.example.test", "http://localhost:8000", "http://127.0.0.1:8000", "http://[::1]:8000"],
)
def test_supported_gateway_transports(launch, gateway):
    spec = mutate_config(launch, {"relay_gateway_url": gateway})
    spec = replace(spec, gateway_url=gateway)
    assert claude_configuration(spec).child_environ["ANTHROPIC_BASE_URL"] == gateway


@pytest.mark.parametrize("change_at", [None, "call.authorize", "call.claim"])
def test_pre_hook_checks_current_attestation_after_deliberation(
    operator_case, monkeypatch, capsys, change_at
):
    import io
    from types import SimpleNamespace

    import nemo_relay_nomos.native_claude as module

    case = operator_case
    binding = case["spec"].binding
    now = [1000.0]
    initial = case["readiness"] | {"checked_at": 999.0, "expires_at": 1020.0}
    case["write"]("native-readiness.json", initial)

    class HeartbeatBroker(Broker):
        async def call(self, method, payload):
            result = await super().call(method, payload)
            if method == "call.authorize":
                now[0] = 1030.0
                fresh = initial | {"checked_at": 1029.0, "expires_at": 1050.0}
                case["write"]("native-readiness.json", fresh)
            if method == change_at:
                changed = initial | {"checked_at": 1029.0, "expires_at": 1050.0, "route_id": "other"}
                case["write"]("native-readiness.json", changed)
            return result

    broker = HeartbeatBroker(binding)
    event = {
        "hook_event_name": "PreToolUse",
        "tool_use_id": "call-1",
        "session_id": binding.session.native_session_id,
        "tool_name": TOOL,
        "tool_input": {"value": "marker"},
        "cwd": str(case["root"]),
    }
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(module, "BrokerClient", lambda *args: broker)
    monkeypatch.setattr(module.sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(event).encode())))
    code = claude_main(["pre", "--manifest", case["manifest"]])
    output = capsys.readouterr()
    if change_at is None:
        assert code == 0 and json.loads(output.out)["hookSpecificOutput"]["permissionDecision"] == "allow"
    else:
        assert code == 2 and not output.out and output.err.strip() == module._UNAVAILABLE
    assert broker.claimed is (change_at != "call.authorize")


@pytest.mark.parametrize("command", ["post", "failure"])
def test_main_terminal_receipt_wait_ends_at_readiness_deadline(operator_case, monkeypatch, capsys, command):
    import asyncio
    import io
    from types import SimpleNamespace

    import nemo_relay_nomos.native_claude as module

    case = operator_case
    binding = case["spec"].binding
    pre = {
        "hook_event_name": "PreToolUse",
        "tool_use_id": "call-1",
        "session_id": binding.session.native_session_id,
        "tool_name": TOOL,
        "tool_input": {"value": "marker"},
        "cwd": str(case["root"]),
    }
    event = pre | (
        {"hook_event_name": "PostToolUse", "tool_response": {"ok": True}}
        if command == "post"
        else {"hook_event_name": "PostToolUseFailure", "error": "fixture", "is_interrupt": False}
    )
    submitted = []
    cancelled = []

    class NoReceipt(Broker):
        async def call(self, method, payload):
            if method == "result.observe":
                submitted.append(payload["deadline"])
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.append(True)
            return await super().call(method, payload)

    broker = NoReceipt(binding)
    assert asyncio.run(claude_pre(pre, binding, broker)).decision == "allow"
    case["write"]("native-readiness.json", case["readiness"] | {"checked_at": 999.0, "expires_at": 1000.05})
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: 1000.0))
    monkeypatch.setattr(module, "BrokerClient", lambda *args: broker)
    monkeypatch.setattr(module.sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(event).encode())))
    assert claude_main([command, "--manifest", case["manifest"]]) == 2
    assert submitted == [1000.05] and cancelled == [True]
    assert capsys.readouterr().err.strip() == "Nomos could not confirm the tool outcome."


def test_artifact_policy_is_validated_during_configuration(launch):
    accepted = mutate_config(launch, {"persisted_artifact": {"root": "/private/session"}})
    assert claude_configuration(accepted).files
    invalid = mutate_config(launch, {"persisted_artifact": {"root": "relative"}})
    with pytest.raises(ValueError):
        claude_configuration(invalid)


async def test_no_room_for_capture_keeps_claim_unresolved(binding, event):
    class NoSpace(Broker):
        def remaining_request_bytes(self, method, payload):
            return 3

    broker = NoSpace(binding)
    assert (await claude_pre(event, binding, broker)).decision == "allow"
    reply = await claude_post(
        {**event, "hook_event_name": "PostToolUse", "tool_response": "é"}, binding, broker
    )
    assert reply.exit_code == 2
    assert all(method != "result.observe" for method, _ in broker.calls)


async def test_observed_tool_uses_captured_schema_and_defers_to_native_permissions(binding, event):
    from nemo_relay_nomos.tool_call import canonical_tool_arguments

    binding = replace(binding, observed_tool_inventory=True)
    name = "mcp__research__sample"
    event = {
        **event,
        "tool_name": name,
        "prompt_id": "p1",
        "cwd": "/another/current/directory",
        "tool_input": {"stdin": "a field"},
    }

    def observed(result):
        return {
            "binding": {**result["binding"], "observed_tool_name": name, "observed_schema_sha256": "3" * 64}
        }

    broker = AlterBroker(binding, "native.resolve", observed)
    reply = await claude_pre(event, binding, broker)
    assert (reply.exit_code, reply.stdout, reply.decision) == (0, "{}", "allow")
    invocation = broker.calls[1][1]["invocation"]
    assert broker.calls[1][1]["prompt_id"] == "p1"
    assert "prompt_id" not in broker.calls[2][1]
    assert invocation["tool_name"] == name
    assert invocation["context"]["cwd"] == event["cwd"]
    assert invocation["context"]["schema_sha256"] == "3" * 64
    assert broker.claimed
    post = await claude_post(
        {**event, "hook_event_name": "PostToolUse", "tool_response": "done"}, binding, broker
    )
    assert post.decision == "observed"
    assert (
        broker.calls[-1][1]["observation"]["executed_arguments_sha256"]
        == hashlib.sha256(canonical_tool_arguments(event["tool_input"])).hexdigest()
    )
    mismatched = AlterBroker(binding, "native.resolve", observed)
    assert (await claude_pre({**event, "tool_name": "OtherTool"}, binding, mismatched)).decision == "deny"
    assert [method for method, _ in mismatched.calls] == ["native.resolve"]


def test_observed_claude_configuration_has_wildcard_hooks_and_stock_permissions(launch):
    from nemo_relay_nomos.native_claude_bootstrap import claude_hook_settings

    hooks = claude_hook_settings(launch.hook_command, launch.config.content["hook_timeout_seconds"])
    content = {**launch.config.content, "observed_tool_inventory": True, "native_settings": hooks}
    config = replace(launch.config, content=content, sha256=digest(content))
    launch = replace(
        launch,
        config=config,
        binding=replace(launch.binding, observed_tool_inventory=True, effective_config_sha256=config.sha256),
        isolation=replace(launch.isolation, config_sha256=config.sha256),
    )
    settings_path = ROOT + "/claude-config/settings.json"
    result = claude_configuration(launch)
    assert json.loads(result.files[settings_path]) == hooks
    assert result.argv == (
        launch.runtime.executable,
        "--settings",
        settings_path,
        "--session-id",
        launch.binding.session.native_session_id,
    )


async def test_batch_forwards_only_session_and_exact_call_identities(binding, event):
    from nemo_relay_nomos.native_claude import claude_batch

    class BatchBroker:
        payload = None

        async def call(self, method, payload):
            assert method == "batch.complete"
            self.payload = payload
            return {"recorded": True}

    binding = replace(binding, observed_tool_inventory=True)
    broker = BatchBroker()
    batch = {
        **event,
        "hook_event_name": "PostToolBatch",
        "tool_calls": [
            {
                "tool_name": TOOL,
                "tool_input": {"x": 1},
                "tool_use_id": "call-1",
                "tool_response": "A string resembling a permission rejection",
            }
        ],
    }
    reply = await claude_batch(batch, binding, broker, 100.0)
    assert reply.stdout == "{}"
    assert broker.payload == {
        "binding": wire(binding.session),
        "deadline": 100.0,
        "calls": [{"tool_use_id": "call-1", "tool_name": TOOL, "arguments_sha256": digest({"x": 1})}],
    }


async def test_selected_batch_skips_native_only_inputs_and_never_contacts_broker_for_native_only_batch(
    binding, event
):
    from nemo_relay_nomos.native_claude import claude_batch

    class BatchBroker:
        calls = []

        async def call(self, method, payload):
            self.calls.append((method, payload["calls"]))
            return {"recorded": True}

    broker = BatchBroker()
    binding = replace(binding, observed_tool_inventory=True, guarded_tool_names=(TOOL,))
    native = {"tool_name": "Read", "tool_input": {"path": "private"}, "tool_use_id": "local"}
    guarded = {"tool_name": TOOL, "tool_input": {"x": 1}, "tool_use_id": "chosen"}
    batch = {**event, "hook_event_name": "PostToolBatch", "tool_calls": [native]}
    assert (await claude_batch(batch, binding, broker, 100)).stdout == "{}"
    assert not broker.calls
    assert (
        await claude_batch({**batch, "tool_calls": [native, guarded]}, binding, broker, 100)
    ).stdout == "{}"
    assert len(broker.calls) == 1 and broker.calls[0][0] == "batch.complete"
    (seen,) = broker.calls[0][1]
    assert seen["tool_name"] == TOOL and seen["tool_use_id"] == "chosen"


def test_selected_binding_must_match_reviewed_settings_and_hashed_configuration(launch):
    from nemo_relay_nomos.native_claude_bootstrap import claude_hook_settings

    selected = ("Bash", "Edit", "Write")
    hooks = claude_hook_settings(launch.hook_command, launch.config.content["hook_timeout_seconds"], selected)
    content = {
        **launch.config.content,
        "observed_tool_inventory": True,
        "guarded_tool_names": list(selected),
        "native_settings": hooks,
    }
    config = replace(launch.config, content=content, sha256=digest(content))
    candidate = replace(
        launch,
        config=config,
        isolation=replace(launch.isolation, config_sha256=config.sha256),
        binding=replace(
            launch.binding,
            observed_tool_inventory=True,
            guarded_tool_names=selected,
            effective_config_sha256=config.sha256,
        ),
    )
    result = claude_configuration(candidate)
    assert "--tools" not in result.argv
    with pytest.raises(ValueError):
        claude_configuration(replace(candidate, binding=replace(candidate.binding, guarded_tool_names=None)))


@pytest.mark.parametrize("name", ["Agent", "Task", "Workflow"])
@pytest.mark.parametrize("background", [False, True])
async def test_guarded_child_tools_denied_before_resolution(binding, event, name, background):
    binding = replace(binding, observed_tool_inventory=True, guarded_tool_names=(name,))
    broker = Broker(binding)
    event.update(tool_name=name, tool_input={"prompt": "Report a greeting", "run_in_background": background})
    reply = await claude_pre(event, binding, broker)
    assert reply.decision == "deny" and not broker.calls
    reason = json.loads(json.loads(reply.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    assert reason["code"] == "child_session_unsupported" and reason["stage"] == "PreToolUse"
    assert reason["execution_status"] == "not_executed" and reason["decision_id"] is None


@pytest.mark.parametrize(
    "name,response,expected",
    [
        ("Agent", {"isAsync": True, "status": "async_launched", "agentId": "a1"}, "launch"),
        ("Agent", {"isAsync": True}, "launch"),
        ("Task", {"status": "async_launched"}, "launch"),
        ("Task", {"agentId": "a1"}, "launch"),
        ("Workflow", {"status": "async_launched", "workflowId": "w1"}, "launch"),
        ("Agent", {"agentId": "a1", "isError": True}, "terminal"),
        ("Agent", {"status": "completed", "agentId": "a1", "content": []}, "terminal"),
        (TOOL, {"isAsync": True, "status": "async_launched", "backgroundTaskId": "a1"}, "terminal"),
        ("Bash", {"stdout": "status=async_launched"}, "terminal"),
    ],
)
async def test_only_stock_lifecycle_markers_indicate_launch(binding, event, name, response, expected):
    # Replay a PostToolUse for an existing claim. New child claims are independently refused.
    binding = replace(binding, observed_tool_inventory=True)
    broker = AlterBroker(
        binding,
        "native.resolve",
        lambda r: {
            "binding": {
                **r["binding"],
                "observed_schema_sha256": "c" * 64,
                "observed_tool_name": name,
            }
        },
    )
    broker.claimed = True
    broker.native = {
        "session": wire(binding.session),
        "native_call_id": event["tool_use_id"],
        "invocation_attempt_id": "attempt",
    }
    event.update(hook_event_name="PostToolUse", tool_name=name, tool_response=response)
    if name in ("Agent", "Task", "Workflow"):
        event["tool_input"] = {"description": "Report a greeting", "prompt": "Reply with hello."}
    reply = await claude_post(event, binding, broker)
    assert reply.decision == "observed"
    if expected == "terminal":
        assert "no citable receipt" in json.loads(reply.stdout)["hookSpecificOutput"]["additionalContext"]
    else:
        assert reply.stdout == "{}"
    observation = broker.calls[-1][1]["observation"]
    assert observation["finality"] == expected
    terminal_outcome = "failure" if response.get("isError") else "success"
    assert observation["outcome"] == ("unknown" if expected == "launch" else terminal_outcome)


async def test_hook_confirmed_expiry_is_not_an_uncertain_claim(binding, event):
    def expired(_result):
        raise BrokerRefusal("evidence_expired", "not_executed", "private diagnostic")

    reply = await claude_pre(event, binding, AlterBroker(binding, "call.claim", expired))
    assert reply.decision == "deny" and "private diagnostic" not in reply.stdout
    reason = json.loads(json.loads(reply.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    assert reason["code"] == "evidence_expired" and reason["execution_status"] == "not_executed"


@pytest.mark.parametrize(
    "method,code,status",
    [
        ("call.authorize", "native_hook_timeout", "not_executed"),
        ("call.claim", "claim_status_unknown", "unknown"),
    ],
)
async def test_hook_timeout_preserves_claim_uncertainty(binding, event, method, code, status):
    def timeout(_result):
        raise TimeoutError("private diagnostic")

    broker = AlterBroker(binding, method, timeout)
    reply = await claude_pre(event, binding, broker)
    assert reply.decision == "deny" and "private diagnostic" not in reply.stdout
    reason = json.loads(json.loads(reply.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    assert reason["code"] == code and reason["execution_status"] == status
    assert reason["stage"] == "PreToolUse" and reason["decision_id"] is None
    assert broker.claimed is (status == "unknown")


@pytest.mark.parametrize("tool_count", [12, 55, 60])
def test_private_launch_spec_roundtrip_and_digest_check(operator_case, tool_count):
    from nemo_relay_nomos.native_claude_bootstrap import claude_hook_settings

    case = operator_case
    spec = case["spec"]
    tool = spec.binding.tool_bindings[0]
    tools = tuple(
        replace(tool, provider_name=f"local{i}", native_name=f"local{i}") for i in range(tool_count)
    )
    settings = claude_hook_settings(
        spec.hook_command, spec.config.content["hook_timeout_seconds"], prompt_capture=True
    )
    content = {
        **spec.config.content,
        "observed_tool_inventory": True,
        "prompt_capture": True,
        "native_settings": settings,
        "tool_bindings": [wire(t) for t in tools],
    }
    names = tuple(t.provider_name for t in tools)
    config = replace(spec.config, content=content, sha256=digest(content), tool_inventory=names)
    spec = replace(
        spec,
        config=config,
        cli_args=("--print", "q" * 64000),
        binding=replace(
            spec.binding,
            observed_tool_inventory=True,
            tool_bindings=tools,
            supported_tools=names,
            effective_config_sha256=config.sha256,
        ),
        isolation=replace(spec.isolation, config_sha256=config.sha256),
    )
    files = claude_configuration(spec).files
    for name, value in files.items():
        case["write"](name, value)
    manifest = case["root"] / "native-manifest.json"
    assert manifest.stat().st_size < 1024 and json.loads(manifest.read_text())["schema_version"] == 2
    assert claude_main(["configuration", "--manifest", case["manifest"]]) == 0
    sidecar = case["root"] / "native-launch-spec.json"
    sidecar.write_bytes(sidecar.read_bytes().replace(b"qqqq", b"xxxx", 1))
    assert claude_main(["configuration", "--manifest", case["manifest"]]) == 2


async def test_submit_prompt_before_manifest_and_reject_conflicting_reuse(
    native_test_dir, linux_native_host, monkeypatch, capsys
):
    import asyncio
    import io
    import sys
    from types import SimpleNamespace

    from nemo_relay_nomos.native_broker import prompt_receiver

    manifest = native_test_dir / "native-manifest.json"
    args = ["--manifest", str(manifest), "prompt"]

    async def submit(text, event="UserPromptSubmit"):
        message = {"session_id": "local", "prompt_id": "original", "hook_event_name": event, "prompt": text}
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(message).encode())))
        return await asyncio.to_thread(claude_main, args)

    from nemo_relay_nomos.signing import PluginSigner

    async with prompt_receiver(
        native_test_dir, "local", signer=PluginSigner(bytes(32)), agent_id="a", council_id="c"
    ) as lookup:
        assert await submit("literal user text") == 0
        assert await submit("different text") == 2
        assert await submit("wrong hook", "PreToolUse") == 2
        assert lookup("local", "original").text == "literal user text"
    assert not manifest.exists()
    assert "literal user text" not in capsys.readouterr().err


@pytest.mark.parametrize("failure", [True, False])
async def test_child_hooks_match_actor_on_pre_terminal_and_batch(binding, event, failure):
    from nemo_relay_nomos.native_claude import claude_batch

    binding = replace(
        binding,
        session=replace(binding.session, native_agent_id="root"),
        observed_tool_inventory=True,
        guarded_tool_names=(TOOL,),
    )
    actor = replace(binding, session=replace(binding.session, native_agent_id="a1234"))
    event = {**event, "agent_id": "a1234", "agent_type": "general-purpose", "prompt_id": "submitted"}

    def observed(result):
        return {
            "binding": {**result["binding"], "observed_tool_name": TOOL, "observed_schema_sha256": "3" * 64}
        }

    broker = AlterBroker(actor, "native.resolve", observed)
    for invalid in ({"agent_id": "root"}, {"agent_id": None}, {"agent_id": "a/b"}, {"agent_type": ""}):
        assert (await claude_pre({**event, **invalid}, binding, broker)).decision == "deny"
    partial = {k: v for k, v in event.items() if k != "agent_id"}
    assert (await claude_pre(partial, binding, broker)).decision == "deny"
    assert not broker.calls
    assert (await claude_pre({**event, "agent_id": "sibling"}, binding, broker)).decision == "deny"
    assert (await claude_pre(event, binding, broker)).decision == "allow"
    terminal = (
        {"hook_event_name": "PostToolUseFailure", "error": "failed", "is_interrupt": False}
        if failure
        else {"hook_event_name": "PostToolUse", "tool_response": "ok"}
    )
    post = claude_failure if failure else claude_post
    assert (await post({**event, **terminal}, binding, broker)).decision == "observed"
    assert broker.calls[-1][1]["observation"]["native"]["session"] == wire(actor.session)

    class Batch:
        async def call(self, method, payload):
            assert method == "batch.complete" and payload["binding"] == wire(actor.session)
            assert [call["tool_name"] for call in payload["calls"]] == [TOOL]
            return {"recorded": True}

    batch = {**event, "hook_event_name": "PostToolBatch", "tool_calls": [{"tool_name": "Read"}]}
    assert (await claude_batch(batch, binding, None, 1.0)).exit_code == 0
    batch["tool_calls"].append(event)
    assert (await claude_batch(batch, binding, Batch(), 1.0)).exit_code == 0
