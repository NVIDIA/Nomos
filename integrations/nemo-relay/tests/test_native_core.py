# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Own native service tests built from the public generated-key fixture."""

import asyncio
import base64
import copy
import dataclasses
import itertools
import json
from urllib.parse import quote

import pytest
from support import COUNCIL_KEY, SIGNING_KEY, make_tool_call_writ, public

from nemo_relay_nomos import native_contracts as c
from nemo_relay_nomos.native_core import NativeCore, SubmittedPrompt, redact_decision
from nemo_relay_nomos.repository import EvidenceStore
from nemo_relay_nomos.signing import PluginSigner
from nemo_relay_nomos.verify import verify_plugin_certified
from nemo_relay_nomos.wire import canonical, sha256_hex

TOOL_NAME = "mcp__nomos_toy__append"
TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "parameters": {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
            "additionalProperties": False,
        },
    },
}
ARGUMENTS = {"value": "marker"}
INTENT = {
    "description": "append marker",
    "justification": "verify tool execution",
    "target_resource": "fixture journal",
    "blast_radius": "one entry",
}
PREDICATES = {
    "scratch_path_conformance": "verified",
    "native_id_mapping": "verified",
    "json_schema_inventory": "verified",
    "managed_relay_capture": "verified",
    "synchronous_hook": "verified",
    "strict_broker_reply": "verified",
    "failure_is_denial": "verified",
    "final_input_binding": "unsupported",
    "protected_origin": "unsupported",
    "protected_signer": "unsupported",
}


def signed_prompt(f, text, prompt_id="submitted", session="native-session-test"):
    return SubmittedPrompt.capture(
        session,
        prompt_id,
        text,
        signer=f["signer"],
        agent_id=f["settings"].agent_id,
        council_id=f["settings"].council_id,
    )


class Council:
    def __init__(self, harness="claude", *, cwd="/fixture/work", now=1000.0):
        self.writ = make_tool_call_writ(
            {
                "agent_id": "agent-test",
                "council_id": "council-test",
                "tool_call": {
                    "schema_version": 1,
                    "tool_name": TOOL_NAME,
                    "arguments": {**ARGUMENTS, "nomos": {"cwd": cwd}} if harness == "claude" else ARGUMENTS,
                    "subject": "subject-test",
                },
            },
            now=now,
            lifetime=60.0,
        )
        payload = json.loads(base64.b64decode(self.writ["payload_base64"]))
        self.reply = {
            "status": "approved",
            "writ_id": payload["writ_id"],
            "writ": base64.b64encode(canonical(self.writ)).decode(),
        }
        self.calls = []
        self.pause = None

    async def authorize(self, **fields):
        self.calls.append(copy.deepcopy(fields))
        if self.pause is not None:
            await self.pause.wait()
        return self.reply

    async def public_key(self, council_id):
        raise AssertionError("Pinned native trust must never call public_key")


@pytest.fixture
def fixture(request):
    if getattr(request, "param", None) in ("observed-claude", "scoped-claude"):
        schema = {"name": TOOL_NAME, "input_schema": TOOL_SCHEMA["function"]["parameters"]}
        selection = (TOOL_NAME, "Write") if request.param == "scoped-claude" else None
        yield from native_case(schema=schema, observed_inventory=True, guarded_tool_names=selection)
    else:
        yield from native_case(getattr(request, "param", None))


def native_case(
    option=None, *, harness="claude", schema=TOOL_SCHEMA, observed_inventory=False, guarded_tool_names=None
):
    """Build an isolated native activation around the harness's pinned provider tool definition."""
    profile, version = {
        "claude": ("native-claude-2.1.318-cooperative-v1", "2.1.318"),
        "codex": ("native-codex-0.166-cooperative-v1", "0.166.0"),
    }[harness]
    now = [1001.0]
    overrides = option if isinstance(option, dict) else {}
    limits = c.StoreLimits(certified_local_results=True, **overrides)
    store = EvidenceStore(("agent-test", "council-test", "broker-test"), limits)
    signer = PluginSigner(bytes.fromhex(SIGNING_KEY))
    schema_digest = sha256_hex(canonical(schema))
    context = c.ExecutionContext(
        "/fixture/work", (), "05" * 32, False, "none", False, schema_digest, "00" * 32
    )
    bindings = (c.NativeToolBinding(TOOL_NAME, TOOL_NAME, schema_digest, "identity", context),)
    trust = {
        "policy_version": "test-v1",
        "valid_until": 2000.0,
        "council_public_key_hex": public(COUNCIL_KEY),
        "executors": {signer.executor_id: [signer.public_key_hex]},
    }
    settings = c.NativeSettings(
        "agent-test",
        "council-test",
        "subject-test",
        trust,
        c.ObserverTrust(
            executor_id=signer.executor_id,
            public_key_hex=signer.public_key_hex,
            agent_id="agent-test",
            council_id="council-test",
            status="registered_enabled",
            valid_until=trust["valid_until"],
            policy_version=trust["policy_version"],
            acceptance_evidence_sha256="ef" * 32,
        ),
        limits,
        profile,
        True,
        (bindings[0].provider_name,),
        bindings,
        c.NativeLimits(),
        "00" * 32,
        "own-test-v1",
        observed_tool_inventory=observed_inventory,
        guarded_tool_names=guarded_tool_names,
    )
    if isinstance(option, str):
        if option == "short-trust":
            settings = dataclasses.replace(
                settings,
                trust={**settings.trust, "valid_until": 1005.0},
                observer_trust=dataclasses.replace(settings.observer_trust, valid_until=2000.0),
            )
        elif option == "empty-executor-map":
            settings = dataclasses.replace(settings, trust={**settings.trust, "executors": {}})
        else:
            settings = dataclasses.replace(
                settings, observer_trust=dataclasses.replace(settings.observer_trust, status=option)
            )
    council = Council(harness)
    counter = itertools.count()
    core = NativeCore(
        settings, store, council, signer, lambda: now[0], lambda: str(next(counter)), ("toy-secret",)
    )
    spec = c.ActivationSpec(
        settings.profile,
        settings.subject,
        settings.agent_id,
        settings.council_id,
        "route-test",
        "01" * 32,
        True,
    )
    predicates = PREDICATES if harness == "claude" else {**PREDICATES, "failure_is_denial": "unsupported"}
    report = c.CapabilityReport(
        harness,
        settings.profile,
        c.RuntimeManifest(f"/fixture/{harness}", version, "02" * 32, "linux"),
        "01" * 32,
        predicates,
        False,
        tuple(key for key, status in predicates.items() if status != "verified"),
        ("03" * 32,),
    )
    activation = core.open_activation(spec, report)
    session = core.bind_session(activation.activation_id, "native-session-test", "root", "route-test")
    request = core.open_request(
        c.RequestBinding(session, "request-test", "attempt-test", "route-test"),
        (c.ToolSchema(bindings[0].provider_name, schema, True),),
        "append marker",
        evidence_enabled=True,
    )
    key = c.CallKey(request.binding, "response-test", "call-test-1")
    capture = c.CapturedCall(
        key,
        request,
        bindings[0].provider_name,
        ARGUMENTS,
        {**INTENT, "turn": request.turn_token},
        "04" * 32,
        "call-test-1",
    )
    invocation = c.NativeInvocation(
        key,
        c.NativeKey(session, "call-test-1", "native-attempt-test"),
        bindings[0].native_name,
        ARGUMENTS,
        bindings[0].context,
    )
    yield {
        "core": core,
        "store": store,
        "council": council,
        "now": now,
        "settings": settings,
        "spec": spec,
        "report": report,
        "activation": activation,
        "session": session,
        "request": request,
        "capture": capture,
        "invocation": invocation,
        "signer": signer,
    }
    store.close()


async def test_real_signed_writ_exact_claim_observation_and_scoped_catalog(fixture):
    f = fixture
    core = f["core"]
    receipt = core.capture(f["capture"])
    assert receipt.committed and core.capture(f["capture"]) == receipt
    assert core.resolve_native(f["session"], "call-test-1").call == f["capture"].key
    decision = await core.authorize(f["invocation"])
    assert decision.status == "authorized" and decision.permit_id
    assert f["council"].calls[0]["tool_call"]["arguments"] == {
        **ARGUMENTS,
        "nomos": {"cwd": "/fixture/work"},
    }
    assert f["council"].calls[0]["evidence"] == []
    claim = core.claim(decision.permit_id, f["invocation"])
    assert claim.boundary == "prehook_claimed"
    with pytest.raises(c.NativeError):
        core.claim(decision.permit_id, f["invocation"])
    observation = c.NativeObservation(
        f["capture"].key,
        f["invocation"].native,
        claim.claim_id,
        "event-a",
        "claude.PostToolUse",
        "success",
        "hook_json",
        b'{"ok":true}',
        True,
        False,
        11,
        "terminal",
        None,
    )
    observed = core.observe(observation)
    assert observed.evidence_status == "plugin_certified" and observed.citable
    assert core.observe(observation) == observed
    assert len(core.catalog(f["session"], (observed.evidence_id,))) == 1
    assert core.catalog(f["session"], ()) == ()
    foreign = dataclasses.replace(f["session"], native_agent_id="child")
    with pytest.raises(c.NativeError):
        core.catalog(foreign, (observed.evidence_id,))


@pytest.mark.parametrize("change", ["arguments", "cwd", "pty", "policy", "schema", "name", "native"])
async def test_actual_invocation_mismatch_denies_before_council(fixture, change):
    f = fixture
    core = f["core"]
    core.capture(f["capture"])
    invocation = f["invocation"]
    if change == "arguments":
        invocation = dataclasses.replace(invocation, arguments={"value": "other"})
    if change == "cwd":
        invocation = dataclasses.replace(
            invocation, context=dataclasses.replace(invocation.context, cwd="relative")
        )
    if change == "pty":
        invocation = dataclasses.replace(
            invocation, context=dataclasses.replace(invocation.context, pty=True)
        )
    if change == "policy":
        invocation = dataclasses.replace(
            invocation, context=dataclasses.replace(invocation.context, policy_sha256="ff" * 32)
        )
    if change == "schema":
        invocation = dataclasses.replace(
            invocation, context=dataclasses.replace(invocation.context, schema_sha256="ff" * 32)
        )
    if change == "name":
        invocation = dataclasses.replace(invocation, tool_name="other")
    if change == "native":
        invocation = dataclasses.replace(
            invocation, native=dataclasses.replace(invocation.native, native_call_id="other")
        )
    decision = await core.authorize(invocation)
    assert decision.status == "denied" and decision.permit_id is None
    assert not f["council"].calls


async def test_claude_preserves_native_cwd_argument_and_refuses_reserved_namespace(fixture):
    f = fixture
    core = f["core"]
    with pytest.raises(c.NativeError) as refused:
        core.capture(dataclasses.replace(f["capture"], business_arguments={"nomos": {"cwd": "/other"}}))
    assert refused.value.code == "invalid_native_intent"
    assert not f["council"].calls
    business = {**ARGUMENTS, "cwd": "application argument", "tool_input": {"cwd": "nested"}}
    core.capture(dataclasses.replace(f["capture"], business_arguments=business))
    f["council"].reply = {"status": "denied"}
    invocation = dataclasses.replace(f["invocation"], arguments=business)
    assert (await core.authorize(invocation)).status == "denied"
    assert f["council"].calls[-1]["tool_call"]["arguments"] == {
        **business,
        "nomos": {"cwd": invocation.context.cwd},
    }


async def test_claude_writ_and_permit_are_bound_to_pre_hook_cwd(fixture):
    f = fixture
    core = f["core"]
    core.capture(f["capture"])
    original = f["invocation"]
    moved = dataclasses.replace(original, context=dataclasses.replace(original.context, cwd="/other"))
    # This Council signed for the launch cwd, but the call will run elsewhere.
    refused = await core.authorize(moved)
    assert f["council"].calls[-1]["tool_call"]["arguments"]["nomos"]["cwd"] == "/other"
    assert refused.status == "denied" and refused.permit_id is None


async def test_changed_cwd_cannot_claim_another_cwd_permit(fixture):
    f = fixture
    core = f["core"]
    core.capture(f["capture"])
    original = f["invocation"]
    allowed = await core.authorize(original)
    moved = dataclasses.replace(original, context=dataclasses.replace(original.context, cwd="/other"))
    with pytest.raises(c.NativeError) as refused:
        core.claim(allowed.permit_id, moved)
    assert refused.value.code == "native_binding_mismatch"
    claim = core.claim(allowed.permit_id, original)
    assert claim.native == original.native


async def test_full_council_denial_is_bounded_redacted_and_usable(fixture):
    f = fixture
    core = f["core"]
    core.capture(f["capture"])
    f["council"].reply = {
        "status": "denied",
        "guidance": ["Use a read-only tool"],
        "missing_permissions": ["toy.append"],
        "auth_token": "toy-secret",
        "chairman": {"reasoning": "Bearer toy-secret; choose read"},
    }
    decision = await core.authorize(f["invocation"])
    assert decision.status == "denied"
    assert decision.feedback["council"]["guidance"] == ["Use a read-only tool"]
    assert decision.feedback["council"]["missing_permissions"] == ["toy.append"]
    assert "toy-secret" not in json.dumps(decision.feedback)
    assert len(json.dumps(decision.feedback, ensure_ascii=False).encode()) <= 24576


async def test_changed_capture_and_alias_ambiguity_are_sticky(fixture):
    f = fixture
    core = f["core"]
    core.capture(f["capture"])
    with pytest.raises(c.NativeError):
        core.capture(dataclasses.replace(f["capture"], business_arguments={"value": "changed"}))
    assert (await core.authorize(f["invocation"])).status == "denied"
    assert not f["council"].calls


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (
            "stream_refused:invalid_native_intent:intent_turn_mismatch",
            {"stage": "stream_refused", "reason": "invalid_native_intent", "code": "intent_turn_mismatch"},
        ),
        ("stream_refused:invalid_native_intent:private-data", None),
        ("stream_refused:private-data:invalid_native_intent", None),
        ("private-data:response_size_exceeded", None),
        (
            "proposal_withheld:intent_missing",
            {"stage": "proposal_withheld", "reason": "invalid_native_intent", "code": "intent_missing"},
        ),
        ("proposal_withheld:private-data", None),
    ],
)
def test_cancellation_preserves_only_safe_response_diagnostics(fixture, reason, expected):
    core = fixture["core"]
    request = fixture["request"]
    core.cancel_request(request, reason)
    row = fixture["store"].native_get("request", core._key(request.binding), now=fixture["now"][0])
    assert row["state"] == "CANCELLED"
    if expected is not None:
        expected = {**expected, "request_id": row["key"]}
    assert row["value"].get("cancellation") == expected
    assert "private-data" not in str(row["value"])


async def test_cli_capture_still_requires_the_broker_issued_turn(fixture):
    capture = fixture["capture"]
    without_turn = {key: value for key, value in capture.intent.items() if key != "turn"}
    with pytest.raises(c.NativeError) as error:
        fixture["core"].capture(dataclasses.replace(capture, intent=without_turn))
    assert error.value.code == "invalid_native_intent"
    assert error.value.execution_status == "not_executed"
    assert not fixture["council"].calls


async def test_cancel_during_council_never_produces_permit(fixture):
    f = fixture
    core = f["core"]
    core.capture(f["capture"])
    f["council"].pause = asyncio.Event()
    pending = asyncio.create_task(core.authorize(f["invocation"]))
    await asyncio.sleep(0)
    core.cancel_request(f["request"], "cancelled transport")
    f["council"].pause.set()
    assert (await pending).status == "denied"


def another_call(f):
    core = f["core"]
    request = core.open_request(
        dataclasses.replace(f["request"].binding, request_id="another-request"),
        (c.ToolSchema(TOOL_NAME, TOOL_SCHEMA, True),),
        "next tool",
    )
    key = dataclasses.replace(f["capture"].key, request=request.binding, provider_call_id="another-call")
    capture = dataclasses.replace(
        f["capture"],
        key=key,
        request=request,
        native_call_alias="another-call",
        intent={**INTENT, "turn": request.turn_token},
    )
    native = dataclasses.replace(f["invocation"].native, native_call_id="another-call")
    core.capture(capture)
    return dataclasses.replace(f["invocation"], call=key, native=native)


async def test_oversized_council_denial_releases_lane(fixture):
    core, council = fixture["core"], fixture["council"]
    core.capture(fixture["capture"])
    ordinary = council.reply
    council.reply = {"status": "μ" * 8000}
    denied = await core.authorize(fixture["invocation"])
    assert denied.status == "denied" and denied.feedback["feedback_truncated"]
    assert len(canonical(denied.feedback)) <= fixture["settings"].limits.feedback_bytes
    council.reply = ordinary
    assert (await core.authorize(another_call(fixture))).status == "authorized"
    assert len(council.calls) == 2


@pytest.mark.parametrize("phase", ["authorizing", "authorized", "claimed"])
async def test_quarantine_remains_sticky_across_another_calls_completion(fixture, phase):
    f = fixture
    core = f["core"]
    first = observed(f, await claimed(f))
    core.observe(first)
    second = another_call(f)
    f["council"].reply = Council().reply
    if phase == "authorizing":
        f["council"].pause = asyncio.Event()
    pending = asyncio.create_task(core.authorize(second))
    await asyncio.sleep(0)
    if phase != "authorizing":
        decision = await pending
        assert decision.status == "authorized"
    if phase == "claimed":
        claim = core.claim(decision.permit_id, second)

    conflict = dataclasses.replace(first, outcome="failure")
    assert core.observe(conflict).evidence_status == "quarantined"
    if phase == "authorizing":
        f["council"].pause.set()
        assert (await pending).permit_id is None
    elif phase == "authorized":
        with pytest.raises(c.NativeError) as error:
            core.claim(decision.permit_id, second)
        assert error.value.code == "session_requires_reconciliation"
    else:
        receipt = core.observe(
            dataclasses.replace(first, call=second.call, native=second.native, claim_id=claim.claim_id)
        )
        assert receipt.citable
    assert core._session(f["session"])["state"] == "QUARANTINED"
    with pytest.raises(c.NativeError) as error:
        core.open_request(f["request"].binding, (), "next")
    assert error.value.code == "session_requires_reconciliation"


async def test_new_call_retires_unclaimed_expired_permit_without_a_claim_attempt(fixture):
    f = fixture
    core, council = f["core"], f["council"]
    core.capture(f["capture"])
    authorized = await core.authorize(f["invocation"])
    assert authorized.status == "authorized"
    second = another_call(f)
    assert (await core.authorize(second)).feedback["code"] == "session_busy"
    assert len(council.calls) == 1
    f["now"][0] = 1060
    council.reply = {"status": "denied"}
    assert (await core.authorize(second)).feedback["code"] == "council_denied"
    assert len(council.calls) == 2
    original = core._get("call", core._key(f["invocation"].call))
    assert original["state"] == "CANCELLED_BEFORE_CLAIM" and original["value"]["claim"] is None
    with pytest.raises(c.NativeError):
        core.claim(authorized.permit_id, f["invocation"])


async def test_rolled_back_permit_write_retires_only_its_reservation(fixture, monkeypatch):
    from nemo_relay_nomos.repository import StoreError

    f = fixture
    core, store = f["core"], f["store"]
    core.capture(f["capture"])
    second = another_call(f)
    check_quota = store._native_quota

    def reject_permit(scopes):
        check_quota(scopes)
        if store.db.execute("SELECT 1 FROM native_state WHERE kind='permit'").fetchone():
            raise StoreError("storage_quota_exceeded")

    with monkeypatch.context() as scoped:
        scoped.setattr(store, "_native_quota", reject_permit)
        decision = await core.authorize(f["invocation"])
    assert decision.feedback["code"] == "storage_quota_exceeded" and decision.permit_id is None
    assert core._get("call", core._key(f["capture"].key))["state"] == "CANCELLED_BEFORE_CLAIM"
    assert (await core.authorize(second)).status == "authorized"
    assert len(f["council"].calls) == 2


async def test_expiry_refuses_claim_and_preserves_nonce_authority(fixture):
    f = fixture
    core = f["core"]
    core.capture(f["capture"])
    decision = await core.authorize(f["invocation"])
    f["now"][0] = 1061
    with pytest.raises(c.NativeError) as error:
        core.claim(decision.permit_id, f["invocation"])
    assert error.value.code == "native_state_expired" and error.value.execution_status == "not_executed"
    assert core._get("call", core._key(f["capture"].key))["state"] == "CANCELLED_BEFORE_CLAIM"
    f["council"].reply = {"status": "denied"}
    assert (await core.authorize(another_call(f))).feedback["code"] == "council_denied"
    assert len(f["council"].calls) == 2


def test_enforced_profile_refuses_without_any_council_activity(fixture):
    f = fixture
    with pytest.raises(c.NativeError) as caught:
        f["core"].open_activation(
            dataclasses.replace(f["spec"], profile="native-claude-enforced-v1"),
            dataclasses.replace(f["report"], supports_enforced=True),
        )
    assert caught.value.code == "unsupported_runtime_capability"
    assert not f["council"].calls


def test_schema_and_supervisor_map_are_required_before_provider_activity(fixture):
    f = fixture
    changed = copy.deepcopy(TOOL_SCHEMA)
    changed["opaque"] = "new"
    with pytest.raises(c.NativeError) as caught:
        f["core"].open_request(
            c.RequestBinding(f["session"], "r2", "a2", "route-test"),
            (c.ToolSchema(f["settings"].supported_tools[0], changed, True),),
            "marker",
        )
    assert caught.value.code == "native_binding_mismatch"
    assert not f["council"].calls


@pytest.mark.parametrize(
    "transform",
    [
        lambda s: s,
        quote,
        lambda s: base64.b64encode(s.encode()).decode(),
        lambda s: base64.urlsafe_b64encode(s.encode()).decode(),
    ],
)
def test_redaction_covers_values_keys_encodings_and_recursive_sensitive_fields(transform):
    secret = "toy-secret/+"
    spelling = transform(secret)
    decision = {
        "status": "denied",
        "retryable": False,
        "guidance": ["Bearer " + spelling],
        "nested": {"WriT": "never-export", "api_KEY": secret, "reasoning": spelling},
        spelling: "value",
    }
    cleaned = redact_decision(decision, (secret,))
    assert spelling not in json.dumps(cleaned)
    assert cleaned["status"] == "denied" and cleaned["retryable"] is False
    assert cleaned["nested"] == {"reasoning": "[redacted]"}
    assert decision["nested"]["WriT"] == "never-export"


@pytest.mark.parametrize("enabled", [False, True])
async def test_hook_receipt_follows_request_policy_and_current_trust(fixture, enabled):
    f = fixture
    core = f["core"]
    binding = dataclasses.replace(f["request"].binding, request_id="receipt-policy")
    schema = c.ToolSchema(TOOL_NAME, TOOL_SCHEMA, True)
    handle = core.open_request(binding, (schema,), "write marker", evidence_enabled=enabled)
    capture = dataclasses.replace(
        f["capture"],
        request=handle,
        key=dataclasses.replace(f["capture"].key, request=binding),
        intent={**INTENT, "turn": handle.turn_token},
    )
    f["capture"] = capture
    f["invocation"] = dataclasses.replace(f["invocation"], call=capture.key)
    event = observed(f, await claimed(f))
    reply = core.observe_for_hook(event, deadline=None, reserved_rpc=None)
    audit = core.observe(event)
    assert audit.citable and audit.evidence_id
    assert reply == (audit if enabled else dataclasses.replace(audit, citable=False, evidence_id=None))
    f["now"][0] = f["settings"].observer_trust.valid_until
    replay = core.observe_for_hook(event, deadline=None, reserved_rpc=None)
    assert replay == dataclasses.replace(audit, citable=False, evidence_id=None)


async def claimed(f):
    f["core"].capture(f["capture"])
    decision = await f["core"].authorize(f["invocation"])
    return f["core"].claim(decision.permit_id, f["invocation"])


def observed(f, claim):
    return c.NativeObservation(
        f["capture"].key,
        f["invocation"].native,
        claim.claim_id,
        "event-a",
        "claude.PostToolUse",
        "success",
        "hook_json",
        b'{"ok":true}',
        True,
        False,
        11,
        "terminal",
        None,
    )


@pytest.mark.parametrize(
    "change", ["duplicate", "policy", "context", "tools", "projection", "limits", "trust"]
)
def test_invalid_operator_settings_refuse_at_construction(fixture, change):
    f = fixture
    s = f["settings"]
    binding = s.tool_bindings[0]
    if change == "duplicate":
        s = dataclasses.replace(s, tool_bindings=(binding, binding))
    if change == "policy":
        s = dataclasses.replace(s, policy_digest="BAD")
    if change == "context":
        s = dataclasses.replace(
            s,
            tool_bindings=(
                dataclasses.replace(
                    binding, context=dataclasses.replace(binding.context, stdin_mode="initial")
                ),
            ),
        )
    if change == "tools":
        s = dataclasses.replace(s, supported_tools=("other",))
    if change == "projection":
        s = dataclasses.replace(s, tool_bindings=(dataclasses.replace(binding, argument_projection="other"),))
    if change == "limits":
        s = dataclasses.replace(s, limits=dataclasses.replace(s.limits, rpc_bytes=1048577))
    if change == "trust":
        s = dataclasses.replace(s, trust={**s.trust, "valid_until": 0})
    with pytest.raises(c.NativeError) as caught:
        NativeCore(s, f["store"], f["council"], f["signer"], lambda: 1001, lambda: "independent", ())
    assert caught.value.code == "invalid_native_configuration"


@pytest.mark.parametrize(
    "change", ["version", "platform", "predicates", "digest", "limits", "ack", "unknown"]
)
def test_incomplete_runtime_evidence_never_activates(fixture, change):
    f = fixture
    spec = f["spec"]
    report = f["report"]
    if change == "version":
        report = dataclasses.replace(report, runtime=dataclasses.replace(report.runtime, version="future"))
    if change == "platform":
        report = dataclasses.replace(report, runtime=dataclasses.replace(report.runtime, platform="darwin"))
    if change == "predicates":
        report = dataclasses.replace(report, predicates={})
    if change == "digest":
        report = dataclasses.replace(report, effective_config_sha256="ff" * 32)
    if change == "limits":
        report = dataclasses.replace(report, limits=())
    if change == "ack":
        spec = dataclasses.replace(spec, acknowledge_cooperative_limits=False)
    if change == "unknown":
        spec = dataclasses.replace(spec, profile="unknown")
    with pytest.raises(c.NativeError):
        f["core"].open_activation(spec, report)
    assert not f["council"].calls


def test_no_key_new_epoch_and_wrong_route_refuse(fixture):
    f = fixture
    core = f["core"]
    assert (
        core.bind_session(f["activation"].activation_id, "native-session-test", "root", "route-test")
        == f["session"]
    )
    for args in (
        ("other-session", "root", "route-test"),
        ("native-session-test", "child", "route-test"),
        ("native-session-test", "root", "wrong-route"),
    ):
        with pytest.raises(c.NativeError):
            core.bind_session(f["activation"].activation_id, *args)
    without = NativeCore(f["settings"], f["store"], f["council"], None, lambda: 1001, lambda: "new-epoch", ())
    with pytest.raises(c.NativeError):
        without.open_activation(f["spec"], f["report"])
    with pytest.raises(c.NativeError):
        without.resolve_native(f["session"], "call-test-1")


@pytest.mark.parametrize("change", ["turn", "alias", "source", "business", "request"])
def test_invalid_capture_never_commits_partial_response(fixture, change):
    f = fixture
    capture = f["capture"]
    if change == "turn":
        capture = dataclasses.replace(capture, intent={**capture.intent, "turn": "nt_" + "f" * 32})
    if change == "alias":
        capture = dataclasses.replace(capture, native_call_alias="wrong")
    if change == "source":
        capture = dataclasses.replace(capture, source_response_sha256="bad")
    if change == "business":
        capture = dataclasses.replace(capture, business_arguments={"nomos": {}})
    if change == "request":
        capture = dataclasses.replace(
            capture,
            key=dataclasses.replace(
                capture.key, request=dataclasses.replace(capture.key.request, attempt_id="other")
            ),
        )
    with pytest.raises(c.NativeError):
        f["core"].capture_batch((f["capture"], capture))
    with pytest.raises(c.NativeError):
        f["core"].resolve_native(f["session"], "call-test-1")


def test_duplicate_batch_receipts_and_alias_collision_refuse_exactly(fixture):
    f = fixture
    core = f["core"]
    receipts = core.capture_batch((f["capture"], f["capture"]))
    assert receipts[0] == receipts[1]
    other_request = core.open_request(
        dataclasses.replace(f["request"].binding, request_id="r2"),
        (c.ToolSchema(f["capture"].tool_name, TOOL_SCHEMA, True),),
        "marker",
    )
    alias_collision = dataclasses.replace(
        f["capture"],
        request=other_request,
        key=dataclasses.replace(f["capture"].key, request=other_request.binding),
        intent={**f["capture"].intent, "turn": other_request.turn_token},
    )
    with pytest.raises(c.NativeError):
        core.capture(alias_collision)
    with pytest.raises(c.NativeError):
        core.resolve_native(f["session"], "call-test-1")


async def test_session_serialization_no_duplicate_council_and_immutable_claim(fixture):
    f = fixture
    core = f["core"]
    core.capture(f["capture"])
    second = dataclasses.replace(
        f["capture"],
        key=dataclasses.replace(f["capture"].key, provider_call_id="call-2"),
        native_call_alias="call-2",
    )
    core.capture(second)
    second_invocation = dataclasses.replace(
        f["invocation"],
        call=second.key,
        native=dataclasses.replace(f["invocation"].native, native_call_id="call-2"),
    )
    f["council"].pause = asyncio.Event()
    pending = asyncio.create_task(core.authorize(f["invocation"]))
    await asyncio.sleep(0)
    assert (await core.authorize(second_invocation)).feedback["code"] == "session_busy"
    f["council"].pause.set()
    decision = await pending
    assert len(f["council"].calls) == 1
    changed = dataclasses.replace(
        f["invocation"],
        native=dataclasses.replace(f["invocation"].native, invocation_attempt_id="new-attempt"),
    )
    with pytest.raises(c.NativeError):
        core.claim(decision.permit_id, changed)
    claim = core.claim(decision.permit_id, f["invocation"])
    assert core.resolve_native(f["session"], "call-test-1").claim_id == claim.claim_id
    replay = await core.authorize(f["invocation"])
    assert replay.feedback["code"] == "already_claimed" and replay.feedback["execution_status"] == "unknown"
    assert replay.permit_id is None and len(f["council"].calls) == 1


@pytest.mark.parametrize("change", ["signature", "missing", "unknown", "oversize", "raised"])
async def test_council_failures_unknown_status_and_invalid_writ_never_authorize(fixture, change):
    f = fixture
    core = f["core"]
    core.capture(f["capture"])
    if change == "signature":
        f["council"].reply = {
            "status": "approved",
            "writ_id": f["council"].reply["writ_id"],
            "writ": base64.b64encode(
                json.dumps({**f["council"].writ, "signature": "00" * 64}).encode()
            ).decode(),
        }
    if change == "missing":
        f["council"].reply = {"status": "approved"}
    if change == "unknown":
        f["council"].reply = {"status": "something-new", "reason": "No permission"}
    if change == "oversize":
        f["council"].reply = {"status": "approved", "reason": "x" * 17000}
    if change == "raised":

        async def unavailable(**fields):
            raise RuntimeError("toy-secret must not escape")

        f["council"].authorize = unavailable
    decision = await core.authorize(f["invocation"])
    assert decision.status == "denied" and decision.permit_id is None
    assert "toy-secret" not in json.dumps(decision.feedback)


async def test_council_mutation_cannot_change_held_settings_or_arguments(fixture):
    f = fixture
    core = f["core"]
    core.capture(f["capture"])
    f["settings"].trust["council_public_key_hex"] = "00" * 32

    async def mutating(**fields):
        fields["tool_call"]["arguments"].clear()
        return copy.deepcopy(f["council"].reply)

    f["council"].authorize = mutating
    decision = await core.authorize(f["invocation"])
    assert decision.status == "authorized"
    core.claim(decision.permit_id, f["invocation"])


@pytest.mark.parametrize("fixture", ["unverified", "disabled", "revoked"], indirect=True)
async def test_unknown_or_revoked_observer_is_never_citable(fixture):
    f = fixture
    claim = await claimed(f)
    receipt = f["core"].observe(observed(f, claim))
    assert not receipt.citable
    assert receipt.evidence_status in ("unavailable", "signed_unaccepted")
    if receipt.evidence_id:
        assert f["core"].catalog(f["session"], (receipt.evidence_id,)) == ()
        with pytest.raises(c.NativeError) as refused:
            f["core"]._certificates(f["session"], (receipt.evidence_id,))
        assert refused.value.code == "evidence_unavailable"


async def test_changed_post_quarantines_prior_certificate_and_blocks_session(fixture):
    f = fixture
    claim = await claimed(f)
    observation = observed(f, claim)
    first = f["core"].observe(observation)
    second = f["core"].observe(dataclasses.replace(observation, captured=b'{"ok":null}', original_bytes=11))
    assert second.evidence_status == "quarantined" and not second.citable
    with pytest.raises(c.NativeError):
        f["core"].catalog(f["session"], (first.evidence_id,))


@pytest.mark.parametrize("change", ["claim", "preview", "length", "digest", "source"])
async def test_invalid_or_incomplete_observations_cannot_claim_terminal_success(fixture, change):
    f = fixture
    claim = await claimed(f)
    observation = observed(f, claim)
    if change == "claim":
        observation = dataclasses.replace(observation, claim_id="other")
    if change == "preview":
        observation = dataclasses.replace(
            observation, representation="hook_preview", complete=False, truncated=True, finality="launch"
        )
    if change == "length":
        observation = dataclasses.replace(observation, original_bytes=1)
    if change == "digest":
        observation = dataclasses.replace(observation, executed_arguments_sha256="ff" * 32)
    if change == "source":
        observation = dataclasses.replace(observation, source="model narration")
    if change == "preview":
        assert not f["core"].observe(observation).citable
    else:
        with pytest.raises(c.NativeError):
            f["core"].observe(observation)


async def test_unrelated_cancellation_preserves_current_claim_reservation(fixture):
    core = fixture["core"]
    other = core.open_request(
        dataclasses.replace(fixture["request"].binding, request_id="other"),
        (c.ToolSchema(TOOL_NAME, TOOL_SCHEMA, True),),
        "other",
    )
    claim = await claimed(fixture)
    core.cancel_request(other, "other turn ended")
    core.observe(observed(fixture, claim))
    assert core._session(fixture["session"])["state"] == "ACTIVE"


async def test_observation_crossing_deadline_before_commit_creates_no_receipt(fixture, monkeypatch):
    f = fixture
    core = f["core"]
    observation = observed(f, await claimed(f))
    deadline = f["now"][0] + 1
    certify = core.signer.certify

    def advance_clock(*args, **kwargs):
        signed = certify(*args, **kwargs)
        f["now"][0] = deadline
        return signed

    monkeypatch.setattr(core.signer, "certify", advance_clock)
    with pytest.raises(c.NativeError) as error:
        core.observe(observation, deadline=deadline)
    assert error.value.code == "observation_deadline_expired" and error.value.execution_status == "unknown"
    assert core._get("call", core._key(observation.call))["value"]["receipt"] is None
    assert core._session(f["session"])["state"] == "CLAIMED"


async def test_bound_late_terminal_observation_reconciles_cancelled_claim(fixture):
    core = fixture["core"]
    claim = await claimed(fixture)
    core.cancel_request(fixture["request"], "interrupted")
    assert core._session(fixture["session"])["state"] == "OUTCOME_UNKNOWN"
    next_binding = dataclasses.replace(fixture["request"].binding, request_id="follow-up")
    offered = (c.ToolSchema(TOOL_NAME, TOOL_SCHEMA, True),)
    with pytest.raises(c.NativeError) as error:
        core.open_request(next_binding, offered, "next")
    assert error.value.code == "session_requires_reconciliation"
    assert core.observe(observed(fixture, claim)).citable
    assert core._session(fixture["session"])["state"] == "ACTIVE"
    assert core.open_request(next_binding, offered, "next").binding == next_binding
    assert (await core.authorize(another_call(fixture))).status == "authorized"


async def test_expired_claim_correlation_preserves_uncertainty(fixture):
    f = fixture
    core = f["core"]
    await claimed(f)
    f["now"][0] += f["settings"].limits.retention_seconds
    with pytest.raises(c.NativeError) as error:
        core.resolve_native(f["session"], "call-test-1")
    assert error.value.code == "native_state_expired" and error.value.execution_status == "unknown"
    replay = await core.authorize(f["invocation"])
    assert replay.permit_id is None and replay.feedback["execution_status"] == "unknown"
    assert len(f["council"].calls) == 1


async def test_close_after_claim_and_transport_cancellation_stay_unknown(fixture):
    f = fixture
    await claimed(f)
    f["core"].cancel_request(f["request"], "transport lost")
    replay = await f["core"].authorize(f["invocation"])
    assert replay.feedback["code"] == "already_claimed" and replay.feedback["execution_status"] == "unknown"
    f["core"].close_activation(f["activation"].activation_id, "operator ended CLI")
    with pytest.raises(c.NativeError):
        f["core"].resolve_native(f["session"], "call-test-1")
    assert (await f["core"].authorize(f["invocation"])).status == "denied"


def test_redacted_key_collision_and_large_denial_remain_safe(fixture):
    assert redact_decision({"secret": "a", "[redacted]": "b"}, ("secret",))["status"] == "error"
    f = fixture
    denied = f["core"]._feedback(
        {
            "status": "denied",
            "guidance": ["read first"],
            "reasoning": "μ" * 8000,
            "chairman": {"reasoning": "x" * 16000},
        }
    )
    assert denied["feedback_truncated"] and denied["omitted_paths"]
    assert denied["council"]["guidance"] == ["read first"]
    assert len(json.dumps(denied).encode()) <= 24576


@pytest.mark.parametrize(
    "arguments",
    [{"x": float("nan")}, {"x": b"bytes"}, {1: "nonstring"}, {"x": set()}, {"x": list(range(1025))}],
)
def test_capture_rejects_nonfinite_non_json_or_unbounded_business_values(fixture, arguments):
    with pytest.raises(c.NativeError):
        fixture["core"].capture(dataclasses.replace(fixture["capture"], business_arguments=arguments))


async def test_caller_cancellation_retires_authorizing_request(fixture):
    f = fixture
    core = f["core"]
    core.capture(f["capture"])
    f["council"].pause = asyncio.Event()
    task = asyncio.create_task(core.authorize(f["invocation"]))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await core.authorize(f["invocation"])).status == "denied"


def test_close_open_request_without_claim_cancels_all_pending_calls(fixture):
    f = fixture
    f["core"].capture(f["capture"])
    f["core"].close_activation(f["activation"].activation_id, "operator stop")
    with pytest.raises(c.NativeError):
        f["core"].resolve_native(f["session"], "call-test-1")


@pytest.mark.parametrize("fixture", ["empty-executor-map"], indirect=True)
async def test_operator_observer_acceptance_does_not_require_legacy_executor_map(fixture):
    f = fixture
    claim = await claimed(f)
    receipt = f["core"].observe(observed(f, claim))
    assert receipt.evidence_status == "plugin_certified" and receipt.citable
    row = f["store"].native_get("evidence", receipt.evidence_id, now=f["now"][0])
    payload = json.loads(row["value"]["result"]["stdout"])["nomos.native_observation"]
    assert payload["claim_boundary"] == "prehook_claimed"


async def test_authoritative_explicit_alias_and_conflicting_reuse_are_exact(fixture):
    f = fixture
    core = f["core"]
    capture = dataclasses.replace(f["capture"], native_call_alias="native-alias")
    core.capture(capture)
    invocation = dataclasses.replace(
        f["invocation"], native=dataclasses.replace(f["invocation"].native, native_call_id="native-alias")
    )
    assert (await core.authorize(invocation)).status == "authorized"
    other = dataclasses.replace(
        capture, key=dataclasses.replace(capture.key, provider_call_id="provider-other")
    )
    with pytest.raises(c.NativeError):
        core.capture(other)
    with pytest.raises(c.NativeError):
        core.resolve_native(f["session"], "native-alias")


@pytest.mark.parametrize("complete", [True, False])
async def test_terminal_result_allows_distinct_next_call_and_authentic_citation(fixture, complete):

    from nemo_relay_nomos.wire import canonical

    f = fixture
    core = f["core"]
    first_claim = await claimed(f)
    receipt = core.observe(
        dataclasses.replace(
            observed(f, first_claim), complete=complete, original_bytes=11 if complete else None
        )
    )
    assert receipt.citable
    evidence = f["store"].native_get("evidence", receipt.evidence_id, now=f["now"][0])["value"]["result"]
    metadata = json.loads(evidence["stdout"])["nomos.native_observation"]
    assert base64.b64decode(metadata["observation"]["captured"], validate=True) == b'{"ok":true}'
    journal = core._get("call", core._key(f["capture"].key))["value"]["observation"]
    assert "captured" not in journal
    assert journal["captured_sha256"] == metadata["captured_sha256"] == receipt.captured_sha256
    assert metadata["observation"]["complete"] is complete
    assert metadata["observation"]["original_bytes"] == (11 if complete else None)
    assert evidence["success"] is True
    binding = dataclasses.replace(
        f["request"].binding, request_id="request-second", attempt_id="attempt-second"
    )
    request = core.open_request(
        binding, (c.ToolSchema(f["capture"].tool_name, TOOL_SCHEMA, True),), "second marker"
    )
    key = c.CallKey(binding, "response-second", "call-second")
    capture = dataclasses.replace(
        f["capture"],
        key=key,
        request=request,
        native_call_alias="call-second",
        intent={**f["capture"].intent, "turn": request.turn_token, "evidence": [receipt.evidence_id]},
    )
    core.capture(capture)
    payload = json.loads(base64.b64decode(f["council"].writ["payload_base64"]))
    payload.update(writ_id="writ-second", nonce="ef" * 32)
    envelope = {
        "writ_version": 2,
        "payload_base64": base64.b64encode(canonical(payload)).decode(),
        "signature": COUNCIL_KEY.sign(canonical(payload)).hex(),
    }
    f["council"].reply = {
        "status": "approved",
        "writ_id": "writ-second",
        "writ": base64.b64encode(canonical(envelope)).decode(),
    }
    invocation = dataclasses.replace(
        f["invocation"],
        call=key,
        native=dataclasses.replace(
            f["invocation"].native, native_call_id="call-second", invocation_attempt_id="invocation-second"
        ),
    )
    decision = await core.authorize(invocation)
    assert decision.status == "authorized"
    second_claim = core.claim(decision.permit_id, invocation)
    assert second_claim.claim_id != first_claim.claim_id
    assert len(f["council"].calls[-1]["certified_evidence"]) == 1
    assert f["council"].calls[-1]["evidence"] == []


@pytest.mark.parametrize("change", ["cancelled", "unknown", "preview", "unrepresentable"])
async def test_nonterminal_observation_cannot_release_session_even_with_terminal_label(fixture, change):
    f = fixture
    core = f["core"]
    claim = await claimed(f)
    observation = observed(f, claim)
    if change in ("cancelled", "unknown"):
        observation = dataclasses.replace(observation, outcome=change)
    else:
        observation = dataclasses.replace(
            observation,
            representation="hook_preview" if change == "preview" else "unrepresentable",
            complete=False,
            original_bytes=None,
        )
    receipt = core.observe(observation)
    assert not receipt.citable
    binding = dataclasses.replace(f["request"].binding, request_id="next", attempt_id="next")
    with pytest.raises(c.NativeError) as failure:
        core.open_request(binding, (c.ToolSchema(f["capture"].tool_name, TOOL_SCHEMA, True),), "next")
    assert failure.value.code == "session_requires_reconciliation"


@pytest.mark.parametrize("outcome", ["success", "failure"])
@pytest.mark.parametrize("representation", ["hook_json", "hook_text"])
@pytest.mark.parametrize("truncated", [False, True])
async def test_terminal_hook_visible_capture_preserves_limits_without_blocking_next_request(
    fixture, outcome, representation, truncated
):
    f = fixture
    core = f["core"]
    claim = await claimed(f)
    observation = dataclasses.replace(
        observed(f, claim),
        outcome=outcome,
        representation=representation,
        complete=False,
        truncated=truncated,
        original_bytes=None,
    )
    receipt = core.observe(observation)
    assert receipt.citable
    evidence = f["store"].native_get("evidence", receipt.evidence_id, now=f["now"][0])["value"]["result"]
    metadata = json.loads(evidence["stdout"])["nomos.native_observation"]
    assert metadata["observation"]["complete"] is False
    assert metadata["observation"]["truncated"] is truncated
    assert metadata["observation"]["original_bytes"] is None
    assert evidence["success"] is (outcome == "success")
    binding = dataclasses.replace(f["request"].binding, request_id="next", attempt_id="next")
    assert (
        core.open_request(binding, (c.ToolSchema(f["capture"].tool_name, TOOL_SCHEMA, True),), "next").binding
        == binding
    )


@pytest.mark.parametrize(
    "fixture",
    [{"max_citation_bytes": 1024}, {"max_result_bytes": 1024}, {"max_output_chars": 1024}],
    indirect=True,
    ids=["citation", "signed-result", "output"],
)
async def test_overquota_certificate_keeps_exact_audit_without_retaining_uncitable_output(fixture):
    f = fixture
    core = f["core"]
    claim = await claimed(f)
    observation = dataclasses.replace(observed(f, claim), complete=False, original_bytes=None)
    receipt = core.observe(observation)
    assert not receipt.citable and receipt.evidence_status == "unavailable" and receipt.evidence_id is None
    assert core.observe(observation) == receipt
    row = core._get("call", core._key(observation.call))
    audit = row["value"]["observation"]
    assert audit["captured_sha256"] == receipt.captured_sha256 == sha256_hex(observation.captured)
    assert audit["captured_bytes"] == len(observation.captured) and audit["original_bytes"] is None
    assert audit["complete"] is False and "captured" not in audit
    assert not f["store"].native_scan("evidence", row["scope"], now=f["now"][0])
    binding = dataclasses.replace(f["request"].binding, request_id="next", attempt_id="next")
    assert (
        core.open_request(binding, (c.ToolSchema(f["capture"].tool_name, TOOL_SCHEMA, True),), "next").binding
        == binding
    )


@pytest.mark.parametrize(
    "fixture",
    [{"max_result_bytes": 1024, "max_output_chars": 256, "max_storage_bytes": 16 * 1048576 + 160 * 1024}],
    indirect=True,
)
@pytest.mark.parametrize("interrupt", [False, True], ids=["terminal", "interrupted"])
@pytest.mark.parametrize("signing", [False, True], ids=["unsigned", "signed"])
async def test_maximum_hook_capture_with_small_store_commits_only_bounded_audit(fixture, interrupt, signing):
    f = fixture
    core = f["core"]
    if not signing:
        core.signer = None
    claim = await claimed(f)
    captured = b"x" * f["settings"].limits.observation_bytes
    observation = dataclasses.replace(
        observed(f, claim),
        captured=captured,
        outcome="cancelled" if interrupt else "success",
        original_bytes=len(captured),
    )
    receipt = core.observe(observation)
    assert receipt.evidence_status == "unavailable" and not receipt.citable and receipt.evidence_id is None
    assert core.observe(observation) == receipt
    row = core._get("call", core._key(observation.call))
    audit = row["value"]["observation"]
    assert audit["source"] == observation.source and audit["outcome"] == observation.outcome
    assert audit["captured_bytes"] == len(captured) and audit["original_bytes"] == len(captured)
    assert audit["captured_sha256"] == receipt.captured_sha256 == sha256_hex(captured)
    assert row["state"] == ("OUTCOME_UNKNOWN" if interrupt else "OBSERVED")
    assert len(canonical(audit)) < 4096
    assert not f["store"].native_scan("evidence", row["scope"], now=f["now"][0])
    binding = dataclasses.replace(f["request"].binding, request_id="next", attempt_id="next")
    schemas = (c.ToolSchema(f["capture"].tool_name, TOOL_SCHEMA, True),)
    if interrupt:
        with pytest.raises(c.NativeError) as refused:
            core.open_request(binding, schemas, "next")
        assert refused.value.code == "session_requires_reconciliation"
    else:
        assert core.open_request(binding, schemas, "next").binding == binding
    # The same bytes with different event metadata are a conflicting observation.
    assert (
        core.observe(dataclasses.replace(observation, event_id="different")).evidence_status == "quarantined"
    )


@pytest.mark.parametrize("fixture", ["short-trust"], indirect=True)
@pytest.mark.parametrize("now", [1004.999, 1005.0, 1006.0])
async def test_current_pinned_trust_required_for_new_certification(fixture, now):
    f = fixture
    claim = await claimed(f)
    f["now"][0] = now
    receipt = f["core"].observe(observed(f, claim))
    accepted = now < 1005.0
    assert receipt.citable is accepted
    assert receipt.evidence_status == ("plugin_certified" if accepted else "signed_unaccepted")
    # Trust expiry never upgrades or changes the captured observation's signature.
    row = f["store"].native_get("evidence", receipt.evidence_id, now=now)
    verify_plugin_certified(
        row["value"]["result"],
        f["signer"].public_key_hex,
        executor_id=f["signer"].executor_id,
        agent_id=f["settings"].agent_id,
        council_id=f["settings"].council_id,
        writ_id=row["value"]["writ_id"],
    )


@pytest.mark.parametrize("fixture", ["short-trust"], indirect=True)
@pytest.mark.parametrize("now", [1004.999, 1005.0, 1006.0])
async def test_current_pinned_trust_rechecked_for_existing_catalog_and_citation(fixture, now):
    f = fixture
    claim = await claimed(f)
    receipt = f["core"].observe(observed(f, claim))
    assert receipt.citable
    f["now"][0] = now
    ids = (receipt.evidence_id,)
    if now < 1005.0:
        assert len(f["core"].catalog(f["session"], ids)) == 1
        assert len(f["core"]._certificates(f["session"], ids)) == 1
    else:
        assert f["core"].catalog(f["session"], ids) == ()
        with pytest.raises(c.NativeError) as refused:
            f["core"]._certificates(f["session"], ids)
        assert refused.value.code == "evidence_unavailable"
    # Unrelated work may still select no evidence; expiry never grants evidence.
    assert f["core"].catalog(f["session"], ()) == ()


async def test_invalid_evidence_before_claim_does_not_reserve_session(fixture):
    f = fixture
    core = f["core"]
    invalid = dataclasses.replace(
        f["capture"], intent={**f["capture"].intent, "evidence": ["ev_" + "ff" * 16]}
    )
    core.capture(invalid)
    denied = await core.authorize(f["invocation"])
    assert denied.status == "denied" and denied.permit_id is None
    assert denied.feedback["code"] == "correlation_unavailable"
    assert f["council"].calls == []
    # Correcting a model's evidence choice means a distinct, exactly captured call.
    corrected = dataclasses.replace(
        f["capture"],
        key=dataclasses.replace(f["capture"].key, provider_call_id="corrected"),
        native_call_alias="corrected",
    )
    core.capture(corrected)
    invocation = dataclasses.replace(
        f["invocation"],
        call=corrected.key,
        native=dataclasses.replace(f["invocation"].native, native_call_id="corrected"),
    )
    authorized = await core.authorize(invocation)
    assert authorized.status == "authorized"
    assert len(f["council"].calls) == 1
    assert f["council"].calls[0]["certified_evidence"] == []
    assert core.claim(authorized.permit_id, invocation).boundary == "prehook_claimed"


async def test_ambient_catalog_filters_foreign_missing_repeated_and_expired_receipts(fixture):
    f = fixture
    core = f["core"]
    receipt = core.observe(observed(f, await claimed(f)))
    eid = receipt.evidence_id
    missing = "ev_" + "f" * 32
    assert [e.evidence_id for e in core.catalog(f["session"], (missing, eid, eid))] == [eid]
    other_activation = core.open_activation(f["spec"], f["report"])
    other = core.bind_session(other_activation.activation_id, "other-session", "root", "route-test")
    assert core.catalog(other, (eid,)) == ()
    with pytest.raises(c.NativeError) as refused:
        core._certificates(other, (eid,))
    assert refused.value.code == "evidence_scope_mismatch"
    with pytest.raises(c.NativeError) as refused:
        core.catalog(f["session"], (eid,) * 21)
    assert refused.value.code == "invalid_evidence_selection"
    row = core._get("evidence", eid)
    core._commit([core._change("evidence", eid, row["scope"], row["value"], row["state"], row, f["now"][0])])
    assert core.catalog(f["session"], (eid,)) == ()
    with pytest.raises(c.NativeError) as refused:
        core._certificates(f["session"], (eid,))
    assert refused.value.code == "native_state_expired"


async def test_ambient_entry_budget_does_not_change_explicit_selection_and_bad_signature_refuses(fixture):
    f = fixture
    core = f["core"]
    receipt = core.observe(observed(f, await claimed(f)))
    ids = (receipt.evidence_id,)
    (entry,) = core.catalog(f["session"], ids)
    size = len(canonical(dataclasses.asdict(entry))) + 1
    for budget, expected in ((size - 1, ()), (size, (entry,))):
        core._s = dataclasses.replace(
            core._s, limits=dataclasses.replace(core._s.limits, feedback_bytes=budget)
        )
        assert core.catalog(f["session"], ids) == expected
        assert len(core._certificates(f["session"], ids)) == 1
    row = core._get("evidence", ids[0])
    value = row["value"]
    value["result"]["evidence"]["signature"] = "00" * 64
    core._commit([core._change("evidence", ids[0], row["scope"], value, row["state"], row)])
    for operation in (core.catalog, core._certificates):
        with pytest.raises(c.NativeError) as refused:
            operation(f["session"], ids)
        assert refused.value.code == "evidence_integrity_failure"


async def test_observed_claude_request_binds_the_revised_definition_to_the_certified_result():
    from contextlib import contextmanager

    from nemo_relay_nomos.tool_call import canonical_tool_arguments

    schema = {"name": TOOL_NAME, "input_schema": TOOL_SCHEMA["function"]["parameters"]}
    with contextmanager(native_case)(schema=schema, observed_inventory=True) as f:
        core = f["core"]
        core.cancel_request(f["request"], "new_request")
        new_schema = {**schema, "description": "revised documentation"}
        request = core.open_request(
            dataclasses.replace(f["request"].binding, request_id="next", attempt_id="next-try"),
            (c.ToolSchema(TOOL_NAME, new_schema, True),),
            "use the tool",
        )
        key = dataclasses.replace(f["capture"].key, request=request.binding)
        capture = dataclasses.replace(
            f["capture"], key=key, request=request, intent={**INTENT, "turn": request.turn_token}
        )
        core.capture(capture)
        resolved = core.resolve_native(f["session"], "call-test-1")
        digest = sha256_hex(canonical(new_schema))
        assert isinstance(resolved, c.ObservedInvocationBinding)
        assert (resolved.observed_tool_name, resolved.observed_schema_sha256) == (TOOL_NAME, digest)
        invocation = dataclasses.replace(
            f["invocation"],
            call=key,
            context=dataclasses.replace(f["invocation"].context, schema_sha256=digest),
        )
        decision = await core.authorize(invocation)
        claim = core.claim(decision.permit_id, invocation)
        observation = observed({**f, "capture": capture, "invocation": invocation}, claim)
        with pytest.raises(c.NativeError) as refused:
            core.observe(dataclasses.replace(observation, executed_arguments_sha256="00" * 32))
        assert refused.value.code == "observation_binding_mismatch"
        receipt = core.observe(
            dataclasses.replace(
                observation, executed_arguments_sha256=sha256_hex(canonical_tool_arguments(ARGUMENTS))
            )
        )
        assert receipt.citable and receipt.evidence_status == "plugin_certified"


@pytest.mark.parametrize("cancelled", [False, True])
async def test_completed_claude_batch_releases_only_its_exact_pending_claim_without_certifying_execution(
    cancelled,
):
    from contextlib import contextmanager

    from nemo_relay_nomos.tool_call import canonical_tool_arguments

    schema = {"name": TOOL_NAME, "input_schema": TOOL_SCHEMA["function"]["parameters"]}
    with contextmanager(native_case)(schema=schema, observed_inventory=True) as f:
        core, session = f["core"], f["session"]
        core.capture(f["capture"])
        decision = await core.authorize(f["invocation"])
        claim = core.claim(decision.permit_id, f["invocation"])
        row = {
            "tool_use_id": claim.native.native_call_id,
            "tool_name": TOOL_NAME,
            "arguments_sha256": sha256_hex(canonical_tool_arguments(ARGUMENTS)),
        }

        def batch(*rows):
            core.complete_claude_batch(session, list(rows), deadline=1020.0)

        batch({**row, "tool_use_id": "different"})
        for change in ({"arguments_sha256": "f" * 64}, {"tool_name": "other"}):
            with pytest.raises(c.NativeError):
                batch({**row, **change})
        with pytest.raises(c.NativeError):
            batch(row, row)
        if cancelled:
            core.cancel_request(f["request"], "transport closed")
            batch({**row, "tool_use_id": "unrelated"})
            assert core._session(session)["state"] == "OUTCOME_UNKNOWN"
        else:
            assert core._session(session)["state"] == "CLAIMED"
        batch(row)
        batch(row)
        state = core._get("call", core._key(claim.call))
        assert state["state"] == "BATCH_COMPLETED_UNKNOWN"
        assert state["value"]["receipt"] is None and state["value"]["observation"] is None
        assert state["value"]["batch_completion"]["outcome"] == "unknown"
        assert core._session(session)["state"] == "ACTIVE"
        assert core.catalog(session, ()) == ()
        with pytest.raises(c.NativeError):
            core.observe(observed(f, claim))
        with pytest.raises(c.NativeError):
            core.claim(decision.permit_id, f["invocation"])
        assert not core.store.native_scan("evidence", core._key(session), now=core.clock())
        if not cancelled:
            core.cancel_request(f["request"], "late transport cancellation")
        assert core._get("call", core._key(claim.call))["state"] == "BATCH_COMPLETED_UNKNOWN"


@pytest.mark.parametrize(
    "outcome, finality", [("success", "terminal"), ("unknown", "launch"), ("cancelled", "unknown")]
)
async def test_completed_batch_preserves_prior_observation_and_its_reconciliation_state(outcome, finality):
    from contextlib import contextmanager

    from nemo_relay_nomos.tool_call import canonical_tool_arguments

    schema = {"name": TOOL_NAME, "input_schema": TOOL_SCHEMA["function"]["parameters"]}
    with contextmanager(native_case)(schema=schema, observed_inventory=True) as f:
        core, session = f["core"], f["session"]
        core.capture(f["capture"])
        decision = await core.authorize(f["invocation"])
        claim = core.claim(decision.permit_id, f["invocation"])
        receipt = core.observe(dataclasses.replace(observed(f, claim), outcome=outcome, finality=finality))
        before = core._session(session)
        core.complete_claude_batch(
            session,
            [
                {
                    "tool_use_id": claim.native.native_call_id,
                    "tool_name": TOOL_NAME,
                    "arguments_sha256": sha256_hex(canonical_tool_arguments(ARGUMENTS)),
                }
            ],
            deadline=1020.0,
        )
        assert core._session(session) == before
        assert core._get("call", core._key(claim.call))["value"]["receipt"] == dataclasses.asdict(receipt)


@pytest.mark.parametrize("fixture", ["observed-claude"], indirect=True)
async def test_messages_error_closes_only_exact_unobserved_claim_with_successful_next_admission(fixture):
    from nemo_relay_nomos.tool_call import canonical_tool_arguments

    f = fixture
    core = f["core"]
    core.capture(f["capture"])
    decision = await core.authorize(f["invocation"])
    claim = core.claim(decision.permit_id, f["invocation"])
    row = {
        "tool_use_id": claim.native.native_call_id,
        "tool_name": TOOL_NAME,
        "arguments_sha256": sha256_hex(canonical_tool_arguments(ARGUMENTS)),
    }
    bound = dataclasses.replace(f["request"].binding, request_id="r-next", attempt_id="a-next")
    for values in ([], [{**row, "tool_use_id": "elsewhere"}], [{**row, "arguments_sha256": "00" * 32}]):
        with pytest.raises(c.NativeError):
            core.open_request(bound, (), "followup", previous_tool_errors=values)
    with pytest.raises(c.NativeError):
        core.open_request(bound, (c.ToolSchema(TOOL_NAME, {}, True),), "followup", previous_tool_errors=[row])
    assert core._session(f["session"])["state"] == "CLAIMED"
    core.open_request(
        bound, (), "followup", previous_tool_errors=[{**row, "tool_use_id": "completed_other_call"}, row]
    )
    state = core._get("call", core._key(claim.call))
    assert state["state"] == "MESSAGES_ERROR_OUTCOME_UNKNOWN"
    assert state["value"]["batch_completion"]["source"] == "claude.Messages.tool_result"
    assert state["value"]["receipt"] is None
    assert core._session(f["session"])["state"] == "ACTIVE"
    with pytest.raises(c.NativeError):
        core.observe(observed(f, claim))
    core.cancel_request(f["request"], "late")
    assert core._get("call", core._key(claim.call))["state"] == "MESSAGES_ERROR_OUTCOME_UNKNOWN"


@pytest.mark.parametrize("fixture", ["observed-claude"], indirect=True)
def test_batch_reconciliation_bounds_reservation_and_deadline(fixture):
    f = fixture
    core, session = f["core"], f["session"]
    for calls in (
        {},
        [None],
        [{}],
        [{"tool_name": TOOL_NAME, "tool_use_id": "i", "arguments_sha256": "not-a-digest"}],
        [{}] * (f["settings"].limits.calls_per_response + 1),
    ):
        with pytest.raises(c.NativeError) as refused:
            core.complete_claude_batch(session, calls, deadline=1020.0)
        assert refused.value.code == "invalid_native_observation"
    with pytest.raises(c.NativeError) as expired:
        core.complete_claude_batch(session, [], deadline=f["now"][0])
    assert expired.value.code == "observation_deadline_expired"
    with pytest.raises(c.NativeError) as quota:
        core.complete_claude_batch(session, [], deadline=1020.0, reserved_rpc=())
    assert quota.value.code == "storage_quota_exceeded"
    assert core._session(session)["state"] == "ACTIVE"


def test_fixed_inventory_cannot_select_interactive_observed_mode_from_a_request(fixture):
    f = fixture
    binding = dataclasses.replace(f["request"].binding, request_id="other", attempt_id="next")
    with pytest.raises(c.NativeError) as caught:
        f["core"].open_request(binding, (), "next", previous_tool_errors=[])
    assert caught.value.code == "unsupported_native_path"


@pytest.mark.parametrize("fixture", ["observed-claude"], indirect=True)
async def test_uncertain_interrupted_claim_ignores_subsequent_matching_messages_error(fixture):
    from nemo_relay_nomos.tool_call import canonical_tool_arguments

    f = fixture
    core = f["core"]
    core.capture(f["capture"])
    decision = await core.authorize(f["invocation"])
    claim = core.claim(decision.permit_id, f["invocation"])
    core.observe(dataclasses.replace(observed(f, claim), outcome="cancelled", finality="unknown"))
    state = core._session(f["session"])
    row = {
        "tool_use_id": claim.native.native_call_id,
        "tool_name": TOOL_NAME,
        "arguments_sha256": sha256_hex(canonical_tool_arguments(ARGUMENTS)),
    }
    binding = dataclasses.replace(f["request"].binding, request_id="later", attempt_id="later-try")
    with pytest.raises(c.NativeError) as caught:
        core.open_request(binding, (), "next", previous_tool_errors=[row])
    assert caught.value.code == "session_requires_reconciliation"
    assert core._session(f["session"]) == state


@pytest.mark.parametrize("change", ["codex", "different_environment"])
def test_observed_tools_cannot_select_another_profile_or_weaker_environment(fixture, change):
    f = fixture
    settings = dataclasses.replace(f["settings"], observed_tool_inventory=True)
    if change == "codex":
        settings = dataclasses.replace(settings, profile="native-codex-0.166-cooperative-v1")
    else:
        first = settings.tool_bindings[0]
        extra = dataclasses.replace(
            first,
            provider_name="extra",
            native_name="extra",
            context=dataclasses.replace(first.context, environment_policy_sha256="a1" * 32),
        )
        settings = dataclasses.replace(
            settings, tool_bindings=(first, extra), supported_tools=(first.provider_name, "extra")
        )
    with pytest.raises(c.NativeError) as caught:
        NativeCore(settings, f["store"], f["council"], f["signer"], lambda: 1001, lambda: "other", ())
    assert caught.value.code == "invalid_native_configuration"


@pytest.mark.parametrize("fixture", ["observed-claude"], indirect=True)
@pytest.mark.parametrize("change", ["expanded", "other", "extra", "type"])
async def test_model_and_native_arguments_must_match_after_path_expansion(fixture, change):
    f = fixture
    core = f["core"]
    original = {"arbitrary_key": [{"selected": "./notes.md"}, 2]}
    core.capture(dataclasses.replace(f["capture"], business_arguments=original))
    cwd = "/project with spaces/nested"
    actual = {"arbitrary_key": [{"selected": cwd + "/notes.md"}, 2]}
    if change == "other":
        actual["arbitrary_key"][0]["selected"] = "/elsewhere/notes.md"
    elif change == "extra":
        actual["other"] = True
    elif change == "type":
        actual["arbitrary_key"][1] = "2"
    invocation = dataclasses.replace(
        f["invocation"], arguments=actual, context=dataclasses.replace(f["invocation"].context, cwd=cwd)
    )
    decision = await core.authorize(invocation)
    assert decision.status == "denied" and decision.permit_id is None and f["council"].calls == []
    assert decision.feedback["code"] == (
        "native_path_expanded" if change == "expanded" else "native_binding_mismatch"
    )
    assert decision.feedback["execution_status"] == "not_executed"
    assert decision.feedback["decision_id"] is None and decision.feedback["stage"] == "PreToolUse"
    assert "uncertain" not in decision.feedback["action"]
    if change == "expanded":
        assert cwd in decision.feedback["message"] and "new proposal" in decision.feedback["message"]


@pytest.mark.parametrize("fixture", ["scoped-claude"], indirect=True)
def test_observed_scope_classifies_new_offers_and_only_binds_selected_names(fixture):
    f = fixture
    core = f["core"]
    read = c.ToolSchema("Read", {"name": "Read", "input_schema": {"properties": {"nomos": {}}}}, False)
    write = c.ToolSchema("Write", {"name": "Write", "input_schema": {"type": "object"}}, True)
    request = dataclasses.replace(f["request"].binding, request_id="mixed-offer")
    for wrong in ((dataclasses.replace(read, guarded=True),), (dataclasses.replace(write, guarded=False),)):
        with pytest.raises(c.NativeError) as caught:
            core.open_request(request, wrong, "mixed")
        assert caught.value.code == "native_binding_mismatch"
    handle = core.open_request(request, (read, write), "mixed")
    row = core._request(handle)["value"]
    assert [item["provider_name"] for item in row["bindings"]] == ["Write"]
    assert row["schemas"][0] == dataclasses.asdict(read)
    capture = dataclasses.replace(
        f["capture"],
        request=handle,
        key=dataclasses.replace(f["capture"].key, request=request),
        intent={**INTENT, "turn": handle.turn_token},
        tool_name="Read",
    )
    with pytest.raises(c.NativeError) as caught:
        core.capture(capture)
    assert caught.value.code == "invalid_native_intent"
    assert core.capture(dataclasses.replace(capture, tool_name="Write")).committed
    followup = core.open_request(dataclasses.replace(request, request_id="read-only-offer"), (read,), "read")
    assert core._request(followup)["value"]["bindings"] == []
    assert f["council"].calls == []


def test_fixed_inventory_refuses_claude_only_selection(fixture):
    f = fixture
    settings = dataclasses.replace(f["settings"], guarded_tool_names=("Bash",))
    with pytest.raises(c.NativeError) as caught:
        NativeCore(settings, f["store"], f["council"], f["signer"], lambda: 1001, lambda: "other", ())
    assert caught.value.code == "invalid_native_configuration"


@pytest.mark.parametrize("name", ["Agent", "Task", "Workflow"])
@pytest.mark.parametrize("scoped", [False, True])
async def test_broker_refuses_child_launch_before_council_or_claim(monkeypatch, name, scoped):
    from contextlib import contextmanager

    monkeypatch.setitem(globals(), "TOOL_NAME", name)
    monkeypatch.setitem(globals(), "ARGUMENTS", {"prompt": "Reply with hello.", "run_in_background": True})
    schema = {"name": name, "input_schema": {"type": "object"}}
    with contextmanager(native_case)(
        schema=schema, observed_inventory=True, guarded_tool_names=(name,) if scoped else None
    ) as f:
        core = f["core"]
        core.capture(f["capture"])
        decision = await core.authorize(f["invocation"])
        assert decision.status == "denied" and decision.permit_id is None
        assert decision.feedback["code"] == "child_session_unsupported"
        assert decision.feedback["execution_status"] == "not_executed"
        with pytest.raises(c.NativeError) as error:
            core.claim("no-permit", f["invocation"])
        assert error.value.code == "child_session_unsupported"
        assert core._session(f["session"])["value"]["busy"] is None
        assert f["council"].calls == []
        assert not core.store.native_scan("evidence", core._key(f["session"]), now=core.clock())


async def test_claude_council_timeout_has_distinct_nonexecution_feedback(fixture, monkeypatch):
    async def timeout(**fields):
        raise TimeoutError("private diagnostic")

    core = fixture["core"]
    monkeypatch.setattr(fixture["council"], "authorize", timeout)
    core.capture(fixture["capture"])
    decision = await core.authorize(fixture["invocation"])
    assert decision.status == "denied" and decision.permit_id is None
    assert decision.feedback["code"] == "council_timeout"
    assert decision.feedback["execution_status"] == "not_executed"
    assert "private diagnostic" not in json.dumps(decision.feedback)
    assert core._session(fixture["session"])["value"]["busy"] is None


@pytest.mark.parametrize(
    "prompt",
    [
        "<system-reminder>Literal operator text</system-reminder>",
        'first "quoted"\n' + "α" * 5000 + "DO NOT RUN" + "x" * 5000 + "last",
    ],
    ids=["literal", "long-constraint"],
)
async def test_prompt_id_selects_exact_signed_submission_before_reservation(prompt):
    from contextlib import contextmanager

    schema = {"name": TOOL_NAME, "input_schema": TOOL_SCHEMA["function"]["parameters"]}
    with contextmanager(native_case)(schema=schema, observed_inventory=True) as f:
        core = f["core"]
        prompts = {
            ("native-session-test", "submitted"): signed_prompt(f, prompt),
            ("native-session-test", "newer"): signed_prompt(f, "wrong", "newer"),
        }
        core._prompts = lambda session, key: prompts.get((session, key))
        core.cancel_request(f["request"], "reopen")
        request = core.open_request(
            dataclasses.replace(f["request"].binding, request_id="next", attempt_id="next-try"),
            (c.ToolSchema(TOOL_NAME, schema, True),),
            "<system-reminder>" + "x" * 12000 + "</system-reminder> tool output",
            evidence_enabled=True,
        )
        assert core.catalog(f["session"], (), request=request) == ()
        key = dataclasses.replace(f["capture"].key, request=request.binding)
        capture = dataclasses.replace(
            f["capture"], key=key, request=request, intent={**INTENT, "turn": request.turn_token}
        )
        core.capture(capture)
        call = dataclasses.replace(f["invocation"], call=key)
        for missing in (None, "absent"):
            refusal = await core.authorize(call, prompt_id=missing)
            assert refusal.feedback["code"] == "operator_prompt_unavailable"
            assert not f["council"].calls
        assert (await core.authorize(call, prompt_id="submitted")).status == "authorized"
        (fields,) = f["council"].calls
        (result,) = fields["certified_evidence"]
        verify_plugin_certified(
            result,
            f["signer"].public_key_hex,
            executor_id=f["signer"].executor_id,
            agent_id="agent-test",
            council_id="council-test",
            writ_id="",
        )
        record = json.loads(result["stdout"])
        assert record["source"] == "UserPromptSubmit"
        assert record["session_id"] == "native-session-test" and record["prompt_id"] == "submitted"
        assert record["text"] == prompt and record["status"] == "complete"
        assert "user_request" not in fields
        assert not fields["evidence"]
        context = json.loads(fields["context"])
        assert context["source"] == "UserPromptSubmit"
        assert "mirrors signed UserPromptSubmit" in context["trust"]
        assert context["current_operator_request"] == prompt
        assert "wrong" not in fields["context"]
        assert "tool output" not in fields["context"]
        assert prompt not in str(core._get("call", core._key(key))["value"])


@pytest.mark.parametrize("fixture", ["observed-claude"], indirect=True)
async def test_oversize_prompt_is_refused_before_reservation(fixture):
    core = fixture["core"]
    core._prompts = lambda session, key: signed_prompt(
        fixture, '"' * 17000
    )  # JSON escaping counts towards the service limit.
    core.capture(fixture["capture"])
    decision = await core.authorize(fixture["invocation"], prompt_id="submitted")
    assert decision.feedback["code"] == "operator_prompt_too_large"
    assert decision.feedback["execution_status"] == "not_executed"
    assert not fixture["council"].calls
    assert core._session(fixture["session"])["value"]["busy"] is None


@pytest.mark.parametrize("fixture", ["observed-claude"], indirect=True)
@pytest.mark.parametrize("too_long", [False, True])
async def test_prior_request_is_context_only_and_whole_or_omitted(fixture, too_long):
    previous = "Preview only. Do not write." + ("a" * 32000 if too_long else "")
    submitted = dataclasses.replace(signed_prompt(fixture, "Yes.", "next"), previous=previous)
    core = fixture["core"]
    core._prompts = lambda session, key: submitted
    core.capture(fixture["capture"])
    assert (await core.authorize(fixture["invocation"], prompt_id="next")).status == "authorized"
    (fields,) = fixture["council"].calls
    (certificate,) = fields["certified_evidence"]
    assert previous not in certificate["stdout"] and not fields["evidence"]
    assert json.loads(certificate["stdout"])["text"] == "Yes."
    context = json.loads(fields["context"])
    assert context["current_operator_request"] == "Yes."
    assert context.get("previous_operator_request") == (None if too_long else previous)
    assert list(context)[-1] == "current_operator_request"
    assert context["earlier_requests_omitted"] is too_long
    assert len(fields["context"]) <= 32000


@pytest.mark.parametrize("fixture", ["observed-claude"], indirect=True)
async def test_unverified_conversation_never_claims_host_provenance(fixture):
    core = fixture["core"]
    core.capture(fixture["capture"])
    assert (await core.authorize(fixture["invocation"])).status == "authorized"
    (fields,) = fixture["council"].calls
    assert "user_request" not in fields
    assert json.loads(fields["context"]) == {
        "trust": "unsigned conversation excerpt, operator identity unverified",
        "text": "append marker",
        "truncated": False,
    }


@pytest.mark.parametrize("fixture", ["observed-claude"], indirect=True)
async def test_claude_receipt_expiry_is_absolute_and_replay_does_not_refresh_it(fixture):
    f = fixture
    core = f["core"]
    event = dataclasses.replace(
        observed(f, await claimed(f)), executed_arguments_sha256=sha256_hex(canonical(ARGUMENTS))
    )
    receipt = core.observe_for_hook(event, deadline=None, reserved_rpc=None)
    assert receipt.citable
    ids = (receipt.evidence_id,)
    started = f["now"][0]
    for elapsed in (0, 300, 599.999, 600, 601):
        f["now"][0] = started + elapsed
        replay = core.observe_for_hook(event, deadline=None, reserved_rpc=None)
        entries = core.catalog(f["session"], ids)
        if elapsed < 600:
            assert replay == receipt and entries[0].created_at == started
            assert len(core._certificates(f["session"], ids)) == 1
        else:
            assert not replay.citable and replay.evidence_id is None and not entries
            with pytest.raises(c.NativeError) as exc:
                core._certificates(f["session"], ids)
            assert exc.value.code == "evidence_expired"
    assert core._get("call", core._key(event.call))["value"]["receipt"] == dataclasses.asdict(receipt)


@pytest.mark.parametrize("fixture", ["observed-claude"], indirect=True)
@pytest.mark.parametrize("stage", ["unoffered", "fresh", "before_review", "during_review", "before_claim"])
async def test_catalog_freezes_genuine_same_session_citation_before_dispatch(fixture, stage):
    offer = stage != "unoffered"
    from nemo_relay_nomos.tool_call import canonical_tool_arguments

    f = fixture
    core = f["core"]
    submission = signed_prompt(f, "Inspect and update.")
    core._prompts = lambda session, key: submission
    core.capture(f["capture"])
    decision = await core.authorize(f["invocation"], prompt_id="submitted")
    claim = core.claim(decision.permit_id, f["invocation"])
    receipt = core.observe(
        dataclasses.replace(
            observed(f, claim), executed_arguments_sha256=sha256_hex(canonical_tool_arguments(ARGUMENTS))
        )
    )
    assert receipt.citable
    schema = {"name": TOOL_NAME, "input_schema": TOOL_SCHEMA["function"]["parameters"]}
    binding = dataclasses.replace(f["request"].binding, request_id="second", attempt_id="second")
    request = core.open_request(
        binding, (c.ToolSchema(TOOL_NAME, schema, True),), "second", evidence_enabled=True
    )
    visible = (receipt.evidence_id,) if offer else ()
    for _ in range(2):
        entries = core.catalog(f["session"], visible, request=request)
        assert tuple(entry.evidence_id for entry in entries) == visible
    with pytest.raises(c.NativeError):
        core.catalog(f["session"], () if offer else (receipt.evidence_id,), request=request)
    key = c.CallKey(binding, "second-response", "second-call")
    core.capture(
        dataclasses.replace(
            f["capture"],
            key=key,
            request=request,
            native_call_alias="second-call",
            intent={**INTENT, "turn": request.turn_token, "evidence": [receipt.evidence_id]},
        )
    )
    call = dataclasses.replace(
        f["invocation"],
        call=key,
        native=dataclasses.replace(
            f["invocation"].native, native_call_id="second-call", invocation_attempt_id="next"
        ),
    )
    if stage == "before_review":
        f["now"][0] += 600
    if stage in ("during_review", "before_claim"):
        f["now"][0] += 599
        f["council"].reply = Council(now=f["now"][0]).reply
    if stage == "during_review":
        f["council"].pause = asyncio.Event()
        pending = asyncio.create_task(core.authorize(call, prompt_id="submitted"))
        await asyncio.sleep(0)
        assert len(f["council"].calls) == 2
        f["now"][0] += 1
        f["council"].pause.set()
        decision = await pending
    else:
        decision = await core.authorize(call, prompt_id="submitted")
    if stage in ("before_review", "during_review"):
        assert decision.feedback["code"] == "evidence_expired"
        assert decision.feedback["execution_status"] == "not_executed"
        assert len(f["council"].calls) == (1 if stage == "before_review" else 2)
        assert core._session(f["session"])["value"]["busy"] is None
    elif stage == "before_claim":
        assert decision.status == "authorized"
        f["now"][0] += 1
        with pytest.raises(c.NativeError) as exc:
            core.claim(decision.permit_id, call)
        assert exc.value.code == "evidence_expired"
        assert core._session(f["session"])["value"]["busy"] is None
    elif not offer:
        assert decision.feedback["code"] == "evidence_not_offered"
        assert len(f["council"].calls) == 1
    else:
        assert len(f["council"].calls) == 2
        first, second = f["council"].calls
        assert first["certified_evidence"] == [submission.certificate]
        assert second["certified_evidence"] == [
            submission.certificate,
            *core._certificates(f["session"], visible),
        ]


@pytest.mark.parametrize("fixture", ["observed-claude"], indirect=True)
@pytest.mark.parametrize(
    "change", ["prompt", "session", "text", "signature", "missing signer", "expired", "budget"]
)
async def test_misbound_or_untrusted_prompt_never_reaches_council(fixture, change):
    core = fixture["core"]
    submission = signed_prompt(
        fixture,
        "Original",
        "other" if change == "prompt" else "submitted",
        "other" if change == "session" else "native-session-test",
    )
    if change == "text":
        submission = dataclasses.replace(submission, text="Changed")
    elif change == "signature":
        submission.certificate["evidence"]["signature"] = "00" * 64
    elif change == "missing signer":
        core.signer = None
    elif change == "expired":
        core._s = dataclasses.replace(
            core._s, observer_trust=dataclasses.replace(core._s.observer_trust, valid_until=fixture["now"][0])
        )
    elif change == "budget":
        core._s = dataclasses.replace(
            core._s, store_limits=dataclasses.replace(core._s.store_limits, max_citation_bytes=1024)
        )
    core._prompts = lambda session, key: submission
    core.capture(fixture["capture"])
    denial = await core.authorize(fixture["invocation"], prompt_id="submitted")
    expected = (
        "operator_prompt_untrusted" if change in ("missing signer", "expired") else "operator_prompt_invalid"
    )
    assert denial.feedback["code"] == ("evidence_unavailable" if change == "budget" else expected)
    assert not fixture["council"].calls
    assert core._session(fixture["session"])["value"]["busy"] is None


@pytest.fixture
def observed_bash(monkeypatch):
    # Use the stock native name, a real signed writ and a non-demo working directory.
    monkeypatch.setitem(globals(), "TOOL_NAME", "Bash")
    monkeypatch.setitem(globals(), "ARGUMENTS", {"command": "pwd", "description": "Show location"})
    schema = {
        "name": "Bash",
        "input_schema": {
            "type": "object",
            "properties": {"command": {"type": "string"}, "description": {"type": "string"}},
        },
    }
    yield from native_case(schema=schema, observed_inventory=True)


async def test_bash_removed_cwd_authorizes_and_certifies_only_final_arguments(observed_bash):
    f = observed_bash
    core = f["core"]
    original = {**ARGUMENTS, "command": "cd /fixture/work && pwd"}
    core.capture(dataclasses.replace(f["capture"], business_arguments=original))
    inv = f["invocation"]
    allowed = await core.authorize(inv)
    assert allowed.status == "authorized"
    assert f["council"].calls[0]["tool_call"]["arguments"] == {**ARGUMENTS, "nomos": {"cwd": "/fixture/work"}}
    with pytest.raises(c.NativeError) as wrong_claim:
        core.claim(allowed.permit_id, dataclasses.replace(inv, arguments=original))
    assert wrong_claim.value.code == "native_binding_mismatch"
    claim = core.claim(allowed.permit_id, inv)
    final = dataclasses.replace(
        observed(f, claim), executed_arguments_sha256=sha256_hex(canonical(ARGUMENTS))
    )
    with pytest.raises(c.NativeError) as wrong_result:
        core.observe(dataclasses.replace(final, executed_arguments_sha256=sha256_hex(canonical(original))))
    assert wrong_result.value.code == "observation_binding_mismatch"
    receipt = core.observe(final)
    assert receipt.citable
    result = core._certificates(f["session"], [receipt.evidence_id])[0]
    assert json.loads(result["stdout"])["nomos.claude_review"]["arguments"]["command"] == "pwd"
    assert core._get("call", core._key(inv.call))["value"]["capture"]["business_arguments"] == original


@pytest.mark.parametrize(
    "command",
    [
        "cd /other && pwd",
        "cd /fixture/work; pwd",
        "cd /fixture/work && pwd && date",
        "cd /fixture/work &&  pwd",
        "cd /fixture/work/.. && pwd",
        "cd /fixture/work || pwd",
    ],
)
async def test_bash_other_command_changes_fail_before_council(observed_bash, command):
    f = observed_bash
    core = f["core"]
    core.capture(dataclasses.replace(f["capture"], business_arguments={**ARGUMENTS, "command": command}))
    denied = await core.authorize(f["invocation"])
    assert denied.feedback["code"] == "native_binding_mismatch"
    assert not f["council"].calls


@pytest.mark.parametrize("fixture", ["observed-claude"], indirect=True)
async def test_unrelated_tool_cannot_remove_bash_prefix(fixture):
    f = fixture
    core = f["core"]
    core.capture(dataclasses.replace(f["capture"], business_arguments={"command": "cd /fixture/work && pwd"}))
    denied = await core.authorize(dataclasses.replace(f["invocation"], arguments={"command": "pwd"}))
    assert denied.feedback["code"] == "native_binding_mismatch"
    assert not f["council"].calls


@pytest.mark.parametrize(
    "retry_prompt,expected", [("first", "council_retry_blocked"), ("second", "council_denied")]
)
async def test_incomplete_review_does_not_repeat_under_same_prompt(fixture, retry_prompt, expected):
    from nemo_relay_nomos.native_claude import _denial_stdout

    f = fixture
    core = f["core"]
    core._prompts = lambda session, key: signed_prompt(f, "Review this request.", key)
    f["council"].reply = {"status": "error", "error_code": "review_failed", "guidance": []}
    core.capture(f["capture"])
    denied = await core.authorize(f["invocation"], prompt_id="first")
    assert denied.feedback["code"] == "council_review_failed"
    assert denied.feedback["execution_status"] == "not_executed"
    assert "received your oversight fields" in denied.feedback["action"]
    f["council"].reply = {"status": "denied", "guidance": ["Check source"]}
    result = await core.authorize(another_call(f), prompt_id=retry_prompt)
    assert result.feedback["code"] == expected
    assert result.permit_id is None
    reply = json.loads(_denial_stdout(result.feedback))
    assert reply["hookSpecificOutput"]["permissionDecision"] == "deny"
    if retry_prompt == "first":
        assert len(f["council"].calls) == 1
        assert reply["continue"] is False and reply["stopReason"]
    else:
        assert len(f["council"].calls) == 2
        assert result.feedback["council"]["guidance"] == ["Check source"]
        assert "continue" not in reply


@pytest.mark.parametrize("fixture", ["observed-claude"], indirect=True)
@pytest.mark.parametrize("mixed_age", [False, True])
async def test_five_supporting_results_plus_prompt_from_larger_catalog(fixture, mixed_age):
    f = fixture
    core = f["core"]
    submission = signed_prompt(f, "Check the markers")
    core._prompts = lambda session, key: submission
    schema = {"name": TOOL_NAME, "input_schema": TOOL_SCHEMA["function"]["parameters"]}
    ids = []
    for i in range(7):
        binding = dataclasses.replace(f["request"].binding, request_id=f"req-{i}", attempt_id=f"attempt-{i}")
        handle = core.open_request(
            binding, (c.ToolSchema(TOOL_NAME, schema, True),), "", evidence_enabled=True
        )
        alias = f"call-{i}"
        key = c.CallKey(binding, f"response-{i}", alias)
        capture = dataclasses.replace(
            f["capture"],
            key=key,
            request=handle,
            native_call_alias=alias,
            intent={**INTENT, "turn": handle.turn_token},
        )
        invocation = dataclasses.replace(
            f["invocation"],
            call=key,
            native=dataclasses.replace(
                f["invocation"].native, native_call_id=alias, invocation_attempt_id=f"exec-{i}"
            ),
        )
        if mixed_age and i == 1:
            f["now"][0] += 10
        if i == 6:
            # Keep all six visible. The model can choose the last five, never all six.
            catalog = core.catalog(f["session"], tuple(ids), request=handle)
            assert [item.evidence_id for item in catalog] == ids
            with pytest.raises(c.NativeError) as error:
                core.capture(dataclasses.replace(capture, intent={**capture.intent, "evidence": ids}))
            assert error.value.code == "invalid_native_intent"
            assert len(f["council"].calls) == 6
            if mixed_age:
                f["now"][0] += 590
                survivors = core.catalog(f["session"], tuple(ids), request=handle)
                assert [item.evidence_id for item in survivors] == ids[1:]
            capture = dataclasses.replace(capture, intent={**capture.intent, "evidence": ids[1:]})
        f["council"].reply = Council(now=f["now"][0]).reply
        core.capture(capture)
        decision = await core.authorize(invocation, prompt_id="submitted")
        assert decision.status == "authorized"
        if i < 6:
            claim = core.claim(decision.permit_id, invocation)
            result = core.observe(
                dataclasses.replace(
                    observed(f, claim),
                    call=key,
                    native=invocation.native,
                    event_id=f"event-{i}",
                    executed_arguments_sha256=sha256_hex(canonical(ARGUMENTS)),
                )
            )
            assert result.citable
            ids.append(result.evidence_id)
    assert len(set(ids)) == 6
    assert f["council"].calls[-1]["certified_evidence"] == [
        submission.certificate,
        *core._certificates(f["session"], tuple(ids[1:])),
    ]


@pytest.mark.parametrize("fixture", ["scoped-claude"], indirect=True)
async def test_claude_children_same_ids_isolate_permits_observations_and_evidence(fixture):
    from nemo_relay_nomos.tool_call import canonical_tool_arguments

    f = fixture
    core = f["core"]
    schema = {"name": TOOL_NAME, "input_schema": TOOL_SCHEMA["function"]["parameters"]}
    tools = (c.ToolSchema(TOOL_NAME, schema, True),)
    submission = signed_prompt(f, "Check both copies.")
    core._prompts = lambda session, key: submission if key == "submitted" else None

    async def approve(**fields):
        f["council"].calls.append(fields)
        writ = make_tool_call_writ(fields, now=1000.0)
        return {
            "status": "approved",
            "writ_id": json.loads(base64.b64decode(writ["payload_base64"]))["writ_id"],
            "writ": base64.b64encode(canonical(writ)).decode(),
        }

    f["council"].authorize = approve
    children = []
    for actor in ("a1234", "a5678"):
        session = dataclasses.replace(f["session"], native_agent_id=actor)
        binding = dataclasses.replace(f["request"].binding, session=session)
        # An untrusted hook, a different session or a rejected admission cannot enroll an actor.
        with pytest.raises(c.NativeError):
            core.open_request(
                dataclasses.replace(
                    binding, session=dataclasses.replace(session, native_session_id="foreign")
                ),
                tools,
                "",
            )
        with pytest.raises(c.NativeError):
            core.open_request(dataclasses.replace(binding, route_id="wrong"), tools, "")
        with pytest.raises(c.NativeError):
            core.catalog(session, ())
        request = core.open_request(binding, tools, "", evidence_enabled=True, previous_tool_errors=[])
        assert core.catalog(session, (), request=request) == ()
        key = dataclasses.replace(f["capture"].key, request=binding)
        capture = dataclasses.replace(
            f["capture"], key=key, request=request, intent={**INTENT, "turn": request.turn_token}
        )
        invocation = dataclasses.replace(
            f["invocation"], call=key, native=dataclasses.replace(f["invocation"].native, session=session)
        )
        core.capture(capture)
        assert core.resolve_native(session, "call-test-1").call == key
        children.append(
            {**f, "session": session, "request": request, "capture": capture, "invocation": invocation}
        )

    first, second = children
    with pytest.raises(c.NativeError):
        core.resolve_native(f["session"], "call-test-1")
    mixed = dataclasses.replace(first["invocation"], native=second["invocation"].native)
    assert (await core.authorize(mixed, prompt_id="submitted")).status == "denied"
    assert not f["council"].calls
    for child, other in ((second, first), (first, second)):
        decision = await core.authorize(child["invocation"], prompt_id="submitted")
        assert decision.status == "authorized"
        fields = f["council"].calls[-1]
        assert (
            fields["tool_call"]["arguments"]["nomos"]["claude_agent_id"] == child["session"].native_agent_id
        )
        assert json.loads(fields["certified_evidence"][0]["stdout"])["prompt_id"] == "submitted"
        with pytest.raises(c.NativeError):
            core.claim(decision.permit_id, other["invocation"])
        child["claim"] = core.claim(decision.permit_id, child["invocation"])

    for child, other in ((first, second), (second, first)):
        event = dataclasses.replace(
            observed(child, child["claim"]),
            executed_arguments_sha256=sha256_hex(canonical_tool_arguments(ARGUMENTS)),
        )
        with pytest.raises(c.NativeError):
            core.observe(dataclasses.replace(event, native=other["invocation"].native))
        receipt = core.observe(event)
        assert receipt.citable
        child["receipt"] = receipt

    for child, other in ((first, second), (second, first)):
        ids = (child["receipt"].evidence_id,)
        assert len(core.catalog(child["session"], ids)) == 1
        for outsider in (other, f):
            assert core.catalog(outsider["session"], ids) == ()
            with pytest.raises(c.NativeError) as refused:
                core._certificates(outsider["session"], ids)
            assert refused.value.code == "evidence_scope_mismatch"
        core.open_request(dataclasses.replace(child["request"].binding, request_id="next"), tools, "")
    core.close_activation(f["session"].activation_id, "finished")
    for actor in (f, first, second):
        assert core._get("request", core._key(actor["request"].binding))["state"] == "CANCELLED"
