# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Own tests for detached native boundary records; no broker or native execution."""

import dataclasses
import hashlib
import inspect
import json
import subprocess
import sys

import pytest

from nemo_relay_nomos import native_contracts as c
from nemo_relay_nomos.settings import Limits


@pytest.mark.parametrize("path", ["/", "/tmp", "/usr/local/share", "/project/My Data"])
def test_shell_cwd_may_be_any_canonical_absolute_directory(path):
    assert c.valid_working_directory(path)


@pytest.mark.parametrize("path", [None, False, "relative", "/a/../b", "/a/./b", "/a//b", "/a\x00b"])
def test_shell_cwd_rejects_malformed_event_paths(path):
    assert not c.valid_working_directory(path)


@pytest.mark.parametrize("names", [None, ("Bash",), ("Edit", "Write", "mcp__example__read")])
def test_exact_guard_names(names):
    assert c.valid_guarded_tool_names(names)


@pytest.mark.parametrize("names", [(), [], "Bash", ("Bash", "Bash"), ("Bash*",), ("^Read$",), ([],)])
def test_malformed_guard_names(names):
    assert not c.valid_guarded_tool_names(names)


def keys():
    session = c.SessionBinding("activation-a", "epoch-a", "subject-a", "session-a", "root")
    request = c.RequestBinding(session, "request-a", "attempt-a", "route-a")
    return c.CallKey(request, "response-a", "call-a"), c.NativeKey(session, "call-a", "invocation-a")


def context():
    return c.ExecutionContext(
        "/fixture/work",
        (),
        "01" * 32,
        False,
        "none",
        False,
        "02" * 32,
        "03" * 32,
    )


@pytest.mark.parametrize(
    "kind",
    [
        "EffectiveConfig",
        "ToolSchema",
        "CapturedCall.arguments",
        "CapturedCall.intent",
        "NativeInvocation",
        "GateDecision",
        "EvidenceEntry",
        "ModelRequest",
        "AugmentedRequest",
        "ProviderResponse",
        "ProviderFrame",
    ],
)
def test_json_acceptance_detaches_nested_caller_values(kind):
    payload = {"nested": [{"value": "original"}], "unicode": "μ", "flag": False, "null": None}
    call, native = keys()
    handle = c.RequestHandle(call.request, "nt_" + "a" * 32, "01" * 32, "02" * 32, "03" * 32)
    if kind == "EffectiveConfig":
        record = c.EffectiveConfig(payload, "01" * 32, ("toy",), ())
        field = "content"
    elif kind == "ToolSchema":
        record = c.ToolSchema("toy", payload, True)
        field = "definition"
    elif kind.startswith("CapturedCall"):
        record = c.CapturedCall(call, handle, "toy", payload, payload, "04" * 32, "call-a")
        field = "intent" if kind.endswith("intent") else "business_arguments"
    elif kind == "NativeInvocation":
        record = c.NativeInvocation(call, native, "toy", payload, context())
        field = "arguments"
    elif kind == "GateDecision":
        record = c.GateDecision("denied", payload, None, None, "cooperative")
        field = "feedback"
    elif kind == "EvidenceEntry":
        record = c.EvidenceEntry("ev_" + "a" * 32, "toy", payload, "success", 1001.0)
        field = "arguments"
    elif kind == "ModelRequest":
        record = c.ModelRequest(call.request, "openai_responses", payload)
        field = "body"
    elif kind == "AugmentedRequest":
        record = c.AugmentedRequest(handle, "openai_responses", payload)
        field = "body"
    elif kind == "ProviderResponse":
        record = c.ProviderResponse("anthropic_messages", payload)
        field = "body"
    else:
        record = c.ProviderFrame("openai_chat", "chunk", payload)
        field = "body"
    expected = json.loads(json.dumps(payload))
    payload["nested"][0]["value"] = "changed"
    payload["new"] = "caller-owned"
    assert getattr(record, field) == expected
    assert json.loads(json.dumps(dataclasses.asdict(record)))[field] == expected
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(record, field, {})


def test_capture_has_separate_private_and_business_snapshots():
    call, _ = keys()
    request = c.RequestHandle(call.request, "nt_" + "a" * 32, "01" * 32, "02" * 32, "03" * 32)
    original = {"values": ["one"]}
    capture = c.CapturedCall(call, request, "toy", original, original, "04" * 32, "call-a")
    assert capture.business_arguments is not capture.intent
    assert capture.business_arguments["values"] is not capture.intent["values"]
    replacement = dataclasses.replace(capture)
    assert replacement.business_arguments is not capture.business_arguments
    assert replacement.business_arguments == capture.business_arguments


def test_exact_keys_keep_all_scope_dimensions():
    call, native = keys()
    assert len({call, dataclasses.replace(call, provider_call_id="call-b")}) == 2
    changed_request = dataclasses.replace(call.request, attempt_id="attempt-b")
    assert dataclasses.replace(call, request=changed_request) != call
    other_session = dataclasses.replace(native.session, native_agent_id="child")
    assert dataclasses.replace(native, session=other_session) != native
    assert dataclasses.replace(native, invocation_attempt_id="invocation-b") != native
    assert c.InvocationBinding(call, None, None).native is None


def test_capability_and_broker_configuration_detach_mutable_catalogs():
    runtime = c.RuntimeManifest("/fixture/claude", "2.1.318", "01" * 32, "linux")
    predicates = {"failure_is_denial": "verified"}
    report = c.CapabilityReport(
        "claude", "cooperative", runtime, "02" * 32, predicates, False, (), ("03" * 32,)
    )
    credentials = {"native": b"dummy-role-credential"}
    broker = c.BrokerConfig("/fixture/broker.sock", 1000, credentials, c.NativeLimits())
    predicates["failure_is_denial"] = "unknown"
    credentials.clear()
    assert report.predicates == {"failure_is_denial": "verified"}
    assert broker.role_credentials == {"native": b"dummy-role-credential"}


def test_configuration_detaches_files_and_child_environment():
    files = {"settings.json": "{}"}
    environ = {"XDG_RUNTIME_DIR": "/fixture/runtime"}
    config = c.NativeConfiguration(files, ("claude",), environ, "01" * 32, ())
    files.clear()
    environ["XDG_RUNTIME_DIR"] = "/untrusted"
    assert config.files == {"settings.json": "{}"}
    assert config.child_environ == {"XDG_RUNTIME_DIR": "/fixture/runtime"}


def test_observation_preserves_exact_binary_capture():
    call, native = keys()
    captured = b"\x00\xff\xc3\xa9\n"
    observation = c.NativeObservation(
        call,
        native,
        "claim-a",
        "event-a",
        "claude.PostToolUse",
        "success",
        "hook_preview",
        captured,
        False,
        True,
        8192,
        "terminal",
        None,
    )
    assert observation.captured == captured
    assert observation.original_bytes == 8192
    assert observation.complete is False
    assert observation.truncated is True
    assert observation.executed_arguments_sha256 is None


def test_limits_are_per_record_with_frozen_defaults():
    limits = c.NativeLimits()
    assert limits.rpc_bytes == 1048576
    assert limits.response_bytes == 2097152
    assert limits.feedback_bytes == 24576
    assert limits.calls_per_response == 64
    assert limits.council_seconds < limits.rpc_seconds
    with pytest.raises(dataclasses.FrozenInstanceError):
        limits.rpc_bytes = 1


def test_native_error_preserves_safe_public_diagnostics():
    error = c.NativeError("capture_conflict", "not_executed", "Capture conflicts with held call")
    assert isinstance(error, ValueError)
    assert error.code == "capture_conflict"
    assert error.execution_status == "not_executed"
    assert error.message == "Capture conflicts with held call"
    assert str(error) == error.message
    assert c.NativeError("internal_error", "unknown", "Outcome uncertain").execution_status == "unknown"


def test_required_supervisor_bindings_have_no_implicit_default():
    assert inspect.signature(c.NativeSettings).parameters["tool_bindings"].default is inspect.Parameter.empty
    assert inspect.signature(c.HookBinding).parameters["tool_bindings"].default is inspect.Parameter.empty


def test_plain_contract_import_does_not_load_relay_sdk():
    script = """
import sys
class DenyRelay:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'nemo_relay', 'nemo_relay_plugin'}:
            raise AssertionError('Contract import attempted Relay SDK initialization')
sys.meta_path.insert(0, DenyRelay())
import nemo_relay_nomos.native_contracts
assert 'nemo_relay_nomos.plugin' not in sys.modules
"""
    subprocess.run([sys.executable, "-c", script], check=True, capture_output=True, text=True)


def test_settings_preserve_existing_limits_and_detach_trust():
    trust = {"executors": {"observer": ["01" * 32]}}
    observer = c.ObserverTrust(
        "observer", "01" * 32, "council-a", "agent-a", "unverified", 1002.0, "v1", None
    )
    binding = c.NativeToolBinding("toy", "native-toy", "02" * 32, "identity", context())
    store_limits = Limits(certified_local_results=True)
    settings = c.NativeSettings(
        "agent-a",
        "council-a",
        "subject-a",
        trust,
        observer,
        store_limits,
        "native-claude-2.1.318-cooperative-v1",
        True,
        ("toy",),
        (binding,),
        c.NativeLimits(),
        "03" * 32,
        "observer-v1",
    )
    trust["executors"]["observer"].clear()
    assert settings.trust == {"executors": {"observer": ["01" * 32]}}
    assert c.StoreLimits is Limits
    assert settings.store_limits is store_limits
    assert settings.tool_bindings == (binding,)


def test_launch_keeps_detached_effective_config():
    runtime = c.RuntimeManifest("/fixture/claude", "2.1.318", "01" * 32, "linux")
    config = c.EffectiveConfig({"nested": ["original"]}, "02" * 32, ("toy",), ())
    call, _ = keys()
    binding = c.HookBinding(
        (),
        call.request.session,
        runtime,
        "native-claude-2.1.318-cooperative-v1",
        config.sha256,
        ("toy",),
        c.NativeLimits(),
    )
    isolation = c.IsolationEvidence(
        runtime.executable_sha256, config.sha256, "/fixture/scratch", "/fixture/runtime", "03" * 32, True
    )
    activation = c.Activation("activation-a", "epoch-a", binding.profile, "cooperative")
    launch = c.LaunchSpec(
        runtime,
        config,
        isolation,
        activation,
        binding,
        "/fixture/scratch",
        "/fixture/runtime",
        "http://fixture",
        ("hook",),
        (),
    )
    config.content["nested"].append("caller-mutation")
    assert launch.config.content == {"nested": ["original"]}


def test_broker_configuration_repr_hides_role_credentials():
    broker = c.BrokerConfig(
        "/fixture/broker.sock", 1000, {"native": b"dummy-private-role-value"}, c.NativeLimits()
    )
    assert "dummy-private-role-value" not in repr(broker)


@pytest.fixture
def receipt():
    return c.ObservationReceipt(
        "observation-id", "ev_" + "f" * 32, "plugin_certified", hashlib.sha256(b"x").hexdigest(), True
    )


@pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure"])
def test_observed_reply_contains_only_validated_receipt_id(receipt, event):
    reply = c.HookReply.from_observation(receipt, b"x", event=event, terminal=True, feedback_bytes=8192)
    assert (reply.exit_code, reply.stderr, reply.decision) == (0, "", "observed")
    assert json.loads(reply.stdout) == {
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": "Nomos tool observation receipt: " + receipt.evidence_id,
        }
    }
    at_limit = dict(event=event, terminal=True, feedback_bytes=len(reply.stdout))
    assert c.HookReply.from_observation(receipt, b"x", **at_limit) == reply
    at_limit["feedback_bytes"] -= 1
    assert c.HookReply.from_observation(receipt, b"x", **at_limit).stdout == "{}"


@pytest.mark.parametrize("status", ["plugin_certified", "signed_unaccepted", "unavailable", "quarantined"])
def test_non_citable_receipt_omits_hint(receipt, status):
    hidden = dataclasses.replace(receipt, citable=False, evidence_status=status)
    reply = c.HookReply.from_observation(
        hidden, b"x", event="PostToolUse", terminal=True, feedback_bytes=8192
    )
    assert reply == c.HookReply(0, "{}", "", "observed")


@pytest.mark.parametrize(
    "change,terminal",
    [
        ({"captured_sha256": "0" * 64}, True),
        ({"evidence_status": "quarantined"}, True),
        ({"evidence_id": None}, True),
        ({"evidence_id": "ev_" + "0" * 32 + "\n"}, True),
        ({"evidence_id": "ev_" + "A" * 32}, True),
        ({}, False),
    ],
)
def test_inconsistent_citable_receipt_never_reaches_hook_context(receipt, change, terminal):
    with pytest.raises(ValueError):
        c.HookReply.from_observation(
            dataclasses.replace(receipt, **change),
            b"x",
            event="PostToolUse",
            terminal=terminal,
            feedback_bytes=8192,
        )


@pytest.mark.parametrize(
    ("code", "expected"),
    [("response_size_exceeded", "response_size_exceeded"), ("private-data", "native_capture_failed")],
)
def test_response_diagnostic_uses_only_public_categories(code, expected):
    error = c.NativeError(code, "not_executed", "Safe.")
    assert error.code == code and error.diagnostic == expected


@pytest.mark.parametrize(
    "terminal, size, visible", [(False, 8192, False), (True, 8, False), (True, 8192, True)]
)
def test_unavailable_hint_never_returns_an_evidence_id(receipt, terminal, size, visible):
    hidden = dataclasses.replace(receipt, citable=False, evidence_status="unavailable")
    reply = c.HookReply.from_observation(
        hidden, b"x", event="PostToolUse", terminal=terminal, feedback_bytes=size, report_unavailable=True
    )
    assert ("no citable receipt" in reply.stdout) is visible
    assert receipt.evidence_id not in reply.stdout
    assert reply.exit_code == 0


@pytest.mark.parametrize("agent", ["root", "", "a b", "a/b", "x" * 129, "a\n", False, None])
def test_claude_child_requires_distinct_bounded_identity(agent):
    root = keys()[1].session
    with pytest.raises(c.NativeError):
        c.claude_child_session(root, agent)
    child = c.claude_child_session(root, "a123")
    assert dataclasses.replace(child, native_agent_id="root") == root
    with pytest.raises(c.NativeError):
        c.claude_child_session(child, "a456")
