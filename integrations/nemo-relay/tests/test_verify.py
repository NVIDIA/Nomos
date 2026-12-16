# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A signed operation can run only with the runtime facts admitted for that call."""

import base64
import json
import time
from copy import deepcopy

import pytest
from support import COUNCIL_KEY, Next, base_config, call, make_tool_call_writ, turn

from nemo_relay_nomos.runtime_context import RuntimeContextError, normalize_runtime_context
from nemo_relay_nomos.tool_call import StructuredToolCall
from nemo_relay_nomos.verify import EvidenceError, verify_tool_call_writ
from nemo_relay_nomos.wire import canonical

TOOL = "read_file"
ARGS = {"path": "/host/demo/note.txt"}
RUNTIME = {
    "version": 1,
    "source": "example.application",
    "runtime": {
        "working_directory": "/host/demo",
        "workspace_mappings": [{"logical_root": "/workspace/demo", "execution_root": "/host/demo"}],
    },
}


def signed_sample(runtime):
    """Sign realistic v2 payload bytes with the fixed public test Council key."""
    structured = StructuredToolCall.build(TOOL, ARGS, "opaque-test-user")
    fields = {"agent_id": "agent", "council_id": "council", "tool_call": structured.authorization()}
    outer = make_tool_call_writ(fields)
    payload = json.loads(base64.b64decode(outer["payload_base64"]))
    if runtime is not None:
        payload["runtime_context"] = deepcopy(runtime)
    sign_payload(outer, payload)
    return outer, payload, structured


def sign_payload(outer, payload):
    """Replace signed bytes without bypassing cryptographic verification."""
    raw = canonical(payload)
    outer["payload_base64"] = base64.b64encode(raw).decode()
    outer["signature"] = COUNCIL_KEY.sign(raw).hex()


def verify(outer, payload, structured, expected):
    return verify_tool_call_writ(
        outer,
        base_config()["trust"],
        agent_id="agent",
        council_id="council",
        operation=structured.operation,
        writ_id=payload["writ_id"],
        runtime_context=expected,
        dispatch=True,
    )


def test_signed_runtime_is_verified_alongside_the_exact_operation():
    outer, payload, structured = signed_sample(RUNTIME)
    assert verify(outer, payload, structured, RUNTIME)["operation"] == structured.operation


@pytest.mark.parametrize(
    "runtime",
    [{"working_directory": "/host/demo"}, {"workspace_mappings": RUNTIME["runtime"]["workspace_mappings"]}],
)
def test_optional_runtime_defaults_match_without_changing_signed_bytes(runtime):
    expected = {"version": 1, "source": RUNTIME["source"], "runtime": runtime}
    outer, payload, structured = signed_sample(normalize_runtime_context(expected))
    original_bytes = outer["payload_base64"]
    verify(outer, payload, structured, expected)
    assert outer["payload_base64"] == original_bytes
    # An older issuer may omit empty optional members; this does not change the condition.
    outer, payload, structured = signed_sample(expected)
    verify(outer, payload, structured, normalize_runtime_context(expected))


@pytest.mark.parametrize("case", ["cwd", "logical_root", "execution_root", "source", "missing", "unexpected"])
def test_runtime_condition_must_match_the_admitted_snapshot(case):
    expected = deepcopy(RUNTIME)
    signed = deepcopy(RUNTIME)
    if case == "cwd":
        signed["runtime"]["working_directory"] = "/other"
    elif case in {"logical_root", "execution_root"}:
        signed["runtime"]["workspace_mappings"][0][case] = "/other"
    elif case == "source":
        signed["source"] = "another.application"
    elif case == "missing":
        signed = None
    else:
        expected = None
    outer, payload, structured = signed_sample(signed)
    with pytest.raises(EvidenceError, match="writ_runtime_context_mismatch"):
        verify(outer, payload, structured, expected)


def test_old_runtime_free_writ_still_verifies_when_no_runtime_is_expected():
    outer, payload, structured = signed_sample(None)
    assert "runtime_context" not in payload
    assert verify(outer, payload, structured, None)["writ_id"] == payload["writ_id"]


def test_changed_runtime_fails_signature_before_schema_or_binding_checks():
    outer, payload, structured = signed_sample(RUNTIME)
    payload["runtime_context"] = {"untrusted": "/private/path"}
    outer["payload_base64"] = base64.b64encode(canonical(payload)).decode()
    with pytest.raises(EvidenceError, match="invalid_signature"):
        verify(outer, payload, structured, RUNTIME)


@pytest.mark.parametrize(
    "value",
    [
        None,
        {},
        {**RUNTIME, "version": True},
        {**RUNTIME, "version": 1.0},
        {**RUNTIME, "source": "not a source"},
        {**RUNTIME, "extra": True},
        {**RUNTIME, "runtime": {"working_directory": "/host/../other"}},
        {**RUNTIME, "runtime": {"workspace_mappings": []}},
    ],
)
def test_valid_signature_cannot_make_a_malformed_runtime_condition_acceptable(value):
    outer, payload, structured = signed_sample(RUNTIME)
    payload["runtime_context"] = deepcopy(value)
    sign_payload(outer, payload)
    with pytest.raises(EvidenceError, match="invalid_writ_(payload|runtime_context)"):
        verify(outer, payload, structured, RUNTIME)


def test_runtime_normalization_snapshots_nested_mappings():
    supplied = deepcopy(RUNTIME)
    snapshot = normalize_runtime_context(supplied)
    supplied["runtime"]["workspace_mappings"].clear()
    assert snapshot == RUNTIME
    with pytest.raises(RuntimeContextError):
        normalize_runtime_context({**RUNTIME, "source": "s" * 129})


def runtime_config():
    return base_config(
        guard={"include": [TOOL]},
        tools={TOOL: {"executor": "local"}},
        runtime_context={"source": RUNTIME["source"], "tools": [TOOL]},
    )


def runtime_call(plugin):
    ctx = call(name=TOOL, turn=turn(plugin), **ARGS)
    ctx.execution_context = {
        "data": {
            "runtime_context": {
                **deepcopy(RUNTIME),
                "tool_name": TOOL,
                "tool_call_id": ctx.tool_call_id,
                "arguments": deepcopy(ARGS),
            }
        }
    }
    return ctx


@pytest.mark.parametrize(
    "case",
    ["missing", "unexpected", "cwd", "logical_root", "execution_root", "source", "arguments", "tampered"],
)
async def test_incompatible_signed_context_never_claims_or_calls_continuation(setup, monkeypatch, case):
    plugin, council, _, _ = setup(config=runtime_config())
    original_authorize = council.authorize

    async def changed_reply(**fields):
        decision = await original_authorize(**fields)
        outer = json.loads(base64.b64decode(decision["writ"]))
        payload = json.loads(base64.b64decode(outer["payload_base64"]))
        if case == "missing":
            payload.pop("runtime_context")
        elif case == "unexpected":
            payload["runtime_context"] = deepcopy(RUNTIME)
        elif case == "arguments":
            payload["operation"]["arguments_sha256"] = "0" * 64
        elif case == "source":
            payload["runtime_context"]["source"] = "another.application"
        elif case == "cwd":
            payload["runtime_context"]["runtime"]["working_directory"] = "/private/changed"
        elif case in {"logical_root", "execution_root"}:
            payload["runtime_context"]["runtime"]["workspace_mappings"][0][case] = "/private/changed"
        else:
            payload["runtime_context"]["runtime"]["working_directory"] = "/private/changed"
        if case == "tampered":
            outer["payload_base64"] = base64.b64encode(canonical(payload)).decode()
        else:
            sign_payload(outer, payload)
        decision["writ"] = base64.b64encode(canonical(outer)).decode()
        return decision

    def unexpected_claim(*args, **kwargs):
        pytest.fail("An invalid runtime binding must be rejected before claiming execution")

    council.authorize = changed_reply
    monkeypatch.setattr(plugin.store, "claim_writ", unexpected_claim)
    nxt = Next()
    context = runtime_call(plugin)
    if case == "unexpected":
        context.execution_context = None
    result = await plugin.h3(context, nxt)
    assert result.result["status"] in {
        "writ_runtime_context_mismatch",
        "writ_binding_mismatch",
        "invalid_signature",
    }
    assert not nxt.calls
    assert "/private/changed" not in json.dumps(result.result)


def test_host_approved_writ_is_unusable_for_an_ordinary_tool_call():
    now = time.time()
    call = StructuredToolCall.build(TOOL, ARGS, "opaque-test-user")
    outer = make_tool_call_writ(
        {
            "agent_id": "agent",
            "council_id": "council",
            "tool_call": call.authorization(),
            "host_approval": {
                "version": 2,
                "origin": "host_policy",
                "source": "example.application",
                "approval_id": "approval-1",
                "operation": call.operation,
                "attested_at": now,
                "expires_at": now + 30,
            },
        }
    )
    payload = json.loads(base64.b64decode(outer["payload_base64"]))
    with pytest.raises(EvidenceError, match="writ_host_approval_mismatch"):
        verify(outer, payload, call, None)
