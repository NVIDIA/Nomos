# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Host assertions are accepted only under explicit operator trust."""

import asyncio
import base64
import json
from copy import deepcopy
from dataclasses import dataclass

import pytest
from support import Next, base_config, call, turn

from nemo_relay_nomos import NomosPlugin
from nemo_relay_nomos.host_approval import same_json
from nemo_relay_nomos.settings import Settings, SettingsError, diagnostics

TOOL = "write_file"
SOURCE = "example.application"
ARGS = {"path": "/workspace/project/note.txt", "content": "hello", "workspace_root": "/workspace/project"}


@dataclass
class ContextWithExecutionContext:
    """Unit-test SDK double; real transport is exercised in the opt-in runtime tier."""

    tool_name: str
    args: dict
    tool_call_id: str | None = None
    execution_context: dict | None = None


@pytest.fixture(autouse=True)
def sdk_with_execution_context(monkeypatch):
    # Keep unit contexts small and deterministic. These tests do not establish
    # remote transport; the managed-worker acceptance tier exercises the real SDK.
    monkeypatch.setattr("nemo_relay_nomos.plugin.ToolExecutionContext", ContextWithExecutionContext)


def config(**overrides):
    result = base_config(
        guard={"include": [TOOL]},
        tools={TOOL: {"executor": "local"}},
        host_approval={"source": SOURCE, "tools": [TOOL]},
        **overrides,
    )
    if "connection" not in overrides:
        result["connection"]["mcp_url"] = "https://council.example/mcp"
    return result


def proof(arguments=None, **overrides):
    return {
        "data": {
            "host_approval": {
                "version": 1,
                "source": SOURCE,
                "approval_id": "approval-test",
                "tool_name": TOOL,
                "approved_arguments": deepcopy(ARGS if arguments is None else arguments),
                **overrides,
            }
        }
    }


def context(arguments=None, assertion=None, *, call_id="provider-call"):
    return ContextWithExecutionContext(
        TOOL,
        deepcopy(ARGS if arguments is None else arguments),
        call_id,
        execution_context=proof() if assertion is None else assertion,
    )


@pytest.mark.parametrize(
    "reply,status",
    [
        ({"status": "denied", "policy_decision": "forbidden", "error": "Forbidden command"}, "denied"),
        ({"status": "error", "policy_decision": "requires_human_approval"}, "policy_unavailable"),
        ({"status": "approved", "policy_decision": "allow"}, "policy_unavailable"),
        ({"status": "policy_allowed", "policy_decision": "allow"}, "policy_unavailable"),
        (
            {"status": "policy_allowed", "policy_decision": "allow", "writ": "not-policy"},
            "policy_unavailable",
        ),
        ({"status": "denied"}, "denied"),
        (
            {"status": "denied", "policy_decision": "requires_human_approval", "writ_id": "unexpected"},
            "denied",
        ),
        ({"status": "requires_human_approval", "writ": "not-inspection"}, "policy_unavailable"),
        ({"status": "requires_human_approval", "execution_status": "executed"}, "policy_unavailable"),
        (
            {"status": "requires_human_approval", "policy_decision": "requires_human_approval"},
            "policy_unavailable",
        ),
        (None, "policy_unavailable"),
        ("raise", "policy_unavailable"),
    ],
)
async def test_host_approval_cannot_override_policy_or_an_unavailable_policy_service(setup, reply, status):
    plugin, council, executor, _ = setup(config=config())
    council.host_approval_reply = reply
    nxt = Next()
    result = await plugin.h3(context(), nxt)
    assert result.result["status"] == status
    assert result.result["execution_status"] == "not_executed"
    assert not nxt.calls and not council.calls and not executor.calls


async def test_verified_host_approval_satisfies_explicit_human_requirement_without_council_votes(setup):
    plugin, council, _, _ = setup(config=config())
    council.host_approval_reply = "approved"
    nxt = Next()
    result = await plugin.h3(context(), nxt)
    assert result.result["status"] == "continuation_returned"
    assert nxt.calls == [ARGS] and len(council.host_approval_calls) == 1 and not council.calls


@pytest.mark.parametrize(
    "extensions,expected",
    [
        ({}, {"version": 1}),
        ({"origin": "host_policy"}, {"version": 2, "origin": "host_policy"}),
        (
            {"origin": "nomos_review", "approval_request_id": "intent-original-review"},
            {"version": 2, "origin": "nomos_review", "approval_request_id": "intent-original-review"},
        ),
    ],
)
async def test_approval_origin_selects_council_wire_version(setup, extensions, expected):
    plugin, council, _, _ = setup(config=config())
    nxt = Next()
    result = await plugin.h3(context(assertion=proof(version=expected["version"], **extensions)), nxt)
    assert result.result["status"] == "continuation_returned"
    assert nxt.calls == [ARGS] and len(council.host_approval_calls) == 1
    assertion = council.host_approval_calls[0]["host_approval"]
    keys = {"version", "origin", "approval_request_id"}
    assert {key: assertion[key] for key in keys & assertion.keys()} == expected


@pytest.mark.parametrize(
    "extensions",
    [
        {"version": 2},
        {"version": 2, "origin": "nomos_review"},
        {"version": 2, "approval_request_id": "intent-1"},
        {"origin": "host_policy"},
        {"origin": "nomos_review", "approval_request_id": "intent-1"},
        {"approval_request_id": "intent-1"},
        {"version": 2, "origin": "host_policy", "approval_request_id": "intent-1"},
        {"version": 2, "origin": "unknown"},
        {"version": 2, "origin": None},
        {"version": 2, "origin": "nomos_review", "approval_request_id": None},
        {"version": 2, "origin": "nomos_review", "approval_request_id": ""},
        {"version": 2, "origin": "nomos_review", "approval_request_id": "intent with space"},
        {"version": 2, "origin": "nomos_review", "approval_request_id": "intent-with-newline\n"},
        {"version": 2, "origin": "nomos_review", "approval_request_id": "x" * 257},
    ],
)
async def test_malformed_origin_never_reaches_council_or_continuation(setup, extensions):
    plugin, council, _, _ = setup(config=config())
    nxt = Next()
    result = await plugin.h3(context(assertion=proof(**extensions)), nxt)
    assert result.result["status"] == "host_approval_invalid"
    assert not nxt.calls and not council.calls and not council.host_approval_calls


@pytest.mark.parametrize(
    "changed",
    [
        {},
        {"origin": "host_policy"},
        {"origin": "nomos_review", "approval_request_id": "intent-other"},
    ],
)
async def test_reusing_host_approval_with_different_provenance_is_a_conflict(setup, changed):
    plugin, council, _, _ = setup(config=config())
    first, second = Next(), Next()
    original = proof(version=2, origin="nomos_review", approval_request_id="intent-original")
    assert (await plugin.h3(context(assertion=original), first)).result["status"] == "continuation_returned"
    replay = await plugin.h3(context(assertion=proof(version=2 if changed else 1, **changed)), second)
    assert replay.result["status"] == "tool_call_id_conflict"
    assert first.calls == [ARGS] and not second.calls and len(council.host_approval_calls) == 1


@pytest.mark.parametrize("variant", ["legacy_basis", "host_origin", "different_request"])
async def test_worker_rejects_signed_grant_with_different_approval_provenance(setup, variant):
    plugin, council, _, _ = setup(config=config())
    authorize = council.authorize

    async def mismatched_writ(**fields):
        fields = deepcopy(fields)
        assertion = fields["host_approval"]
        if variant in {"legacy_basis", "host_origin"}:
            assertion.pop("approval_request_id", None)
            if variant == "legacy_basis":
                assertion["version"] = 1
                assertion.pop("origin", None)
            else:
                assertion["origin"] = "host_policy"
        else:
            assertion["approval_request_id"] = "intent-other"
        return await authorize(**fields)

    council.authorize = mismatched_writ
    nxt = Next()
    original = proof(version=2, origin="nomos_review", approval_request_id="intent-original")
    result = await plugin.h3(context(assertion=original), nxt)
    assert result.result["status"] == "writ_host_approval_mismatch"
    assert result.result["execution_status"] == "not_executed"
    assert not nxt.calls


@pytest.mark.parametrize("status,denial_count", [("denied", 1), ("requires_human_approval", 0)])
async def test_explicit_status_selects_refusal_without_execution(setup, status, denial_count):
    plugin, council, _, _ = setup(config=config())
    origin = turn(plugin)

    async def policy_response(**fields):
        council.calls.append(fields)
        return {
            "status": status,
            "decision_id": "policy-1",
            "error": "Requires host review",
            "guidance": ["Inspect the exact command"],
        }

    council.authorize = policy_response
    nxt = Next()
    result = await plugin.h3(call(name=TOOL, turn=origin, **ARGS), nxt)
    assert result.result["status"] == status
    assert result.result["execution_status"] == "not_executed"
    if status == "requires_human_approval":
        assert result.result["policy"]["reason"] == "Requires host review"
        assert "decision" not in result.result["policy"]
    else:
        assert result.result["council"]["status"] == "denied"
    assert not nxt.calls and plugin.store.denials(origin.snapshot.conversation) == denial_count


async def test_policy_inspection_failure_consumes_no_effect_and_cannot_auto_retry_same_approval(setup):
    plugin, council, _, _ = setup(config=config())
    council.host_approval_reply = "raise"
    first = await plugin.h3(context(), Next())
    assert first.result["status"] == "policy_unavailable"
    council.host_approval_reply = {"status": "policy_allowed"}
    nxt = Next()
    replay = await plugin.h3(context(), nxt)
    assert replay.result["status"] == "host_approval_replayed"
    assert not nxt.calls and len(council.host_approval_calls) == 1


@pytest.mark.parametrize("reference", ["intent-prior", "", "   ", None, "x" * 257, "intent-\nother"])
async def test_consumed_approval_preserves_unresolved_outcome_across_local_replay(setup, reference):
    plugin, council, _, _ = setup(config=config())
    council.host_approval_reply = {
        "status": "error",
        "error_code": "host_approval_already_consumed",
        "decision_id": reference,
    }
    nxt = Next()
    first = await plugin.h3(context(), nxt)
    replay = await plugin.h3(context(), nxt)

    assert first.result["status"] == "host_approval_replayed"
    assert first.result["execution_status"] == "not_executed"
    assert first.result["prior_execution_status"] == "unknown"
    assert first.result.get("prior_decision_id") == ("intent-prior" if reference == "intent-prior" else None)
    assert "Reconcile the original attempt" in first.result["message"]
    assert replay.result == first.result
    assert not nxt.calls and len(council.host_approval_calls) == 1


async def test_operator_trust_must_still_be_current_after_remote_policy_inspection(setup, monkeypatch):
    import time

    plugin, council, _, _ = setup(config=config())
    now = time.time()

    original = council.authorize

    async def slow_policy(**fields):
        result = await original(**fields)
        monkeypatch.setattr("time.time", lambda: now + 7200)
        return result

    council.authorize = slow_policy
    nxt = Next()
    result = await plugin.h3(context(), nxt)
    assert result.result["execution_status"] == "not_executed"
    assert result.result["status"] == "trust_policy_expired"
    assert not nxt.calls


async def test_host_approval_is_disabled_by_default(setup):
    raw = config()
    del raw["host_approval"]
    plugin, council, _, _ = setup(config=raw)
    nxt = Next()
    result = await plugin.h3(context(), nxt)
    assert result.result["status"] == "host_approval_untrusted"
    assert not nxt.calls and not council.calls


@pytest.mark.parametrize(
    "changes",
    [
        {"source": "untrusted.application"},
        {"decision": "denied"},
        {"version": True},
        {"version": 2},
        {"tool_name": "read_file"},
        {"approval_id": ""},
        {"approval_id": "x" * 257},
        {"approved_arguments": {"command": "different"}},
        {"approved_arguments": {**ARGS, "workspace_root": "/different"}},
        {"approved_arguments": {**ARGS, "command": True}},
    ],
)
async def test_invalid_host_approval_never_calls_council_or_tool(setup, changes):
    plugin, council, _, _ = setup(config=config())
    nxt = Next()
    result = await plugin.h3(context(assertion=proof(**changes)), nxt)
    assert result.result["execution_status"] == "not_executed"
    assert not nxt.calls and not council.calls


@pytest.mark.parametrize(
    "assertion",
    [
        {"data": {"host_approval": None}},
        {"data": {"host_approval": []}},
        {"data": {"host_approval": {}}},
        proof(approved_arguments={**ARGS, "nonfinite": float("nan")}),
        proof(approved_arguments={"command": "x" * 16_384}),
    ],
)
async def test_malformed_or_oversized_context_fails_closed(setup, assertion):
    plugin, council, _, _ = setup(config=config())
    nxt = Next()
    result = await plugin.h3(context(assertion=assertion), nxt)
    assert result.result["execution_status"] == "not_executed"
    assert not nxt.calls and not council.calls


@pytest.mark.parametrize(
    "assertion",
    [
        [],
        {"host_approval": proof()["data"]["host_approval"]},
        {"host_approval": proof()["data"]["host_approval"], **proof()},
        {"data": None},
        {"data": []},
        {"data": {"host_approval": None}},
        {"data": {"host_approval": []}},
        {"data": {"host_approval": {}}},
        {"data": {}, "unknown": True},
        proof(approval_id="   "),
    ],
)
async def test_invalid_supplied_context_cannot_fall_back_to_normal_authorization(setup, assertion):
    plugin, council, executor, _ = setup(config=config())
    # This is otherwise a valid ordinary proposal. Falling back would contact
    # Council, so a missing-intent refusal cannot accidentally satisfy the test.
    ctx = call(name=TOOL, turn=turn(plugin), **deepcopy(ARGS))
    ctx.execution_context = assertion
    nxt = Next()
    result = await plugin.h3(ctx, nxt)
    assert result.result["status"] == "host_approval_invalid"
    assert result.result["execution_status"] == "not_executed"
    assert not council.calls and not council.host_approval_calls and not nxt.calls and not executor.calls


@pytest.mark.parametrize("assertion", [None, {}, {"data": {}}, {"data": {"example.other": None}}])
async def test_context_without_a_claim_preserves_ordinary_council_authorization(setup, assertion):
    plugin, council, _, _ = setup("denied", config=config())
    ctx = call(name=TOOL, turn=turn(plugin), **deepcopy(ARGS))
    ctx.execution_context = assertion
    nxt = Next()
    result = await plugin.h3(ctx, nxt)
    assert result.result["status"] == "denied"
    assert len(council.calls) == 1 and not council.host_approval_calls and not nxt.calls


def test_packaged_approval_schema_is_valid_and_is_the_claim_contract():
    import json
    from importlib.resources import files

    from jsonschema import Draft202012Validator

    schema = json.loads((files("nemo_relay_nomos") / "host-approval.schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    claim = proof()["data"]["host_approval"]
    assert validator.is_valid(claim)
    for field in schema["required"]:
        missing = {key: value for key, value in claim.items() if key != field}
        assert not validator.is_valid(missing)
    for decision in (None, True, False, "approved", "denied", {}, []):
        assert not validator.is_valid({**claim, "decision": decision})


async def test_putting_approval_in_model_arguments_does_not_grant_it(setup):
    plugin, council, _, _ = setup(config=config())
    nxt = Next()
    result = await plugin.h3(ContextWithExecutionContext(TOOL, {**ARGS, **proof()}, "call"), nxt)
    assert result.result["status"] == "missing_intent"
    assert not nxt.calls and not council.calls


async def test_approval_id_consumed_once_even_with_a_different_provider_id(setup):
    plugin, _, _, _ = setup(config=config())
    first, second = Next(), Next()
    assert (await plugin.h3(context(), first)).result["status"] == "continuation_returned"
    replay = await plugin.h3(context(call_id="different-provider-call"), second)
    assert first.calls == [ARGS] and not second.calls
    assert replay.result["status"] == "host_approval_replayed"
    assert replay.result["execution_status"] == "not_executed"
    assert replay.result["prior_execution_status"] == "unverified"


async def test_reusing_an_approval_for_a_different_payload_is_a_conflict(setup):
    plugin, _, _, _ = setup(config=config())
    await plugin.h3(context(), Next())
    changed = {**ARGS, "command": "ls"}
    nxt = Next()
    result = await plugin.h3(context(changed, proof(changed)), nxt)
    assert result.result["status"] == "tool_call_id_conflict" and not nxt.calls


async def test_ordinary_denied_call_still_reaches_council(setup):
    plugin, council, _, _ = setup("denied", config=config())
    origin = turn(plugin)
    nxt = Next()
    result = await plugin.h3(call(name=TOOL, turn=origin, **ARGS), nxt)
    assert result.result["status"] == "denied"
    assert len(council.calls) == 1 and not nxt.calls


@pytest.mark.parametrize(
    "left,right,equal",
    [
        ({"value": True}, {"value": 1}, False),
        ({"value": False}, {"value": 0}, False),
        ({"value": 1}, {"value": 1.0}, True),
        ({"value": [1, None]}, {"value": [1, None]}, True),
        ({"value": [1]}, {"value": [1, 2]}, False),
        ({"value": "1"}, {"value": 1}, False),
    ],
)
def test_json_comparison_keeps_primitive_types_distinct(left, right, equal):
    assert same_json(left, right) is equal


def test_host_approval_configuration_requires_guarded_local_tools_and_subject():
    for mutation in ("remote", "excluded", "subject", "glob"):
        raw = config()
        if mutation == "remote":
            raw["tools"][TOOL] = {"executor": "nomos_http", "command_argument": "command"}
        elif mutation == "excluded":
            raw["guard"]["exclude"] = [TOOL]
        elif mutation == "subject":
            del raw["tool_call"]
        else:
            raw["host_approval"]["tools"] = ["write_*"]
        assert diagnostics(raw)
        with pytest.raises(SettingsError):
            Settings.from_config(raw)


@pytest.mark.parametrize("url", ["http://127.0.0.1:9900/mcp", "http://council.example/mcp"])
def test_host_approval_requires_authenticated_council_transport(url):
    raw = config()
    raw["connection"].update(mcp_url=url, allow_insecure_http=True)
    with pytest.raises(SettingsError, match="host approval requires HTTPS"):
        Settings.from_config(raw)

    del raw["host_approval"]
    assert Settings.from_config(raw).connection.mcp_url == url


def test_feature_activation_rejects_an_sdk_without_context_support(monkeypatch):
    from support import Context

    monkeypatch.setattr("nemo_relay_nomos.plugin.ToolExecutionContext", type("LegacyContext", (), {}))
    with pytest.raises(ValueError, match="requires the Relay 1.0 SDK"):
        NomosPlugin().register(Context(), config())


async def test_cancelled_dispatch_cannot_be_retried(setup):
    plugin, _, _, _ = setup(config=config())

    class Cancel:
        async def call(self, arguments):
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await plugin.h3(context(), Cancel())
    nxt = Next()
    result = await plugin.h3(context(), nxt)
    assert result.result["execution_status"] == "unknown" and not nxt.calls


@pytest.mark.parametrize("failure", ["exception", "oversized", "non_json"])
async def test_uncertain_host_dispatch_blocks_replay_and_further_approvals(setup, failure):
    plugin, council, _, _ = setup(config=config())
    dispatched = []

    class FailingContinuation:
        async def call(self, arguments):
            dispatched.append(arguments)
            if failure == "exception":
                raise RuntimeError("private callback detail")
            value = "x" * plugin.settings.limits.max_result_bytes if failure == "oversized" else object()
            return type("Result", (), {"result": value, "annotation": None})()

    result = await plugin.h3(context(), FailingContinuation())
    assert result.result["status"] == "execution_unknown"
    assert result.result["execution_status"] == "unknown"
    assert (
        result.result["writ_id"]
        == json.loads(base64.b64decode(council.last_writ["payload_base64"]))["writ_id"]
    )
    assert result.result["evidence_status"] == "unavailable"
    assert "private callback detail" not in str(result.result)
    later = Next()
    repeated = await plugin.h3(context(), later)
    different = await plugin.h3(context(assertion=proof(approval_id="another-approval")), later)
    assert repeated.result["status"] == "host_approval_replayed"
    assert repeated.result["execution_status"] == "not_executed"
    assert repeated.result["prior_execution_status"] == "unknown"
    assert different.result["status"] == "session_requires_reconciliation"
    assert different.result["execution_status"] == "unknown"
    assert dispatched == [ARGS] and not later.calls and not council.calls


async def test_expired_operator_trust_rejects_host_approval(setup):
    from dataclasses import replace

    plugin, council, _, _ = setup(config=config())
    plugin.settings = replace(plugin.settings, trust=replace(plugin.settings.trust, valid_until=0))
    nxt = Next()
    result = await plugin.h3(context(), nxt)
    assert result.result["status"] == "trust_policy_expired"
    assert not nxt.calls and not council.calls


async def test_opening_an_ordinary_turn_preserves_host_replay_protection(setup):
    plugin, _, _, _ = setup(config=config())
    first = Next()
    await plugin.h3(context(), first)
    turn(plugin)
    later = Next()
    result = await plugin.h3(context(), later)
    assert result.result["status"] == "host_approval_replayed"
    assert first.calls == [ARGS] and not later.calls


@pytest.mark.parametrize("version", [1, 1.0])
async def test_additional_context_properties_do_not_replace_exact_approval_checks(setup, version):
    plugin, council, _, _ = setup(config=config())
    assertion = proof(version=version, **{"example.receipt": {"id": "receipt-1"}})
    assertion["data"]["example.audit"] = {"request_id": "request-1"}
    nxt = Next()
    result = await plugin.h3(context(assertion=assertion), nxt)
    assert result.result["status"] == "continuation_returned"
    assert nxt.calls == [ARGS] and not council.calls
    assert len(council.host_approval_calls) == 1
    # Extension data neither authorizes different arguments nor reaches the tool.
    changed = {**ARGS, "content": "different"}
    mismatch = await plugin.h3(context(arguments=changed, assertion=assertion), Next())
    assert mismatch.result["status"] == "host_approval_operation_mismatch"


@pytest.mark.parametrize(
    "extension", [{"decision": "approved"}, {"host_approval": proof()["data"]["host_approval"]}]
)
async def test_extensions_cannot_restore_an_obsolete_decision_assertion(setup, extension):
    plugin, council, _, _ = setup(config=config())
    assertion = proof(decision="denied", **{"example.override": extension})
    nxt = Next()
    result = await plugin.h3(context(assertion=assertion), nxt)
    assert result.result["execution_status"] == "not_executed"
    assert not nxt.calls and not council.calls and not council.host_approval_calls


async def test_overdeep_extension_is_rejected_before_policy_or_tool(setup):
    plugin, council, _, _ = setup(config=config())
    assertion = proof()
    nested = None
    for _ in range(65):
        nested = [nested]
    assertion["data"]["example.extension"] = nested
    nxt = Next()
    result = await plugin.h3(context(assertion=assertion), nxt)
    assert result.result["status"] == "host_approval_invalid"
    assert not nxt.calls and not council.calls and not council.host_approval_calls


@pytest.mark.parametrize("decision", ["approved", "denied", "pending", None, False, 1])
async def test_obsolete_decision_is_rejected_regardless_of_value(setup, decision):
    plugin, council, _, _ = setup(config=config())
    nxt = Next()
    result = await plugin.h3(context(assertion=proof(decision=decision)), nxt)
    assert result.result["status"] == "host_approval_invalid"
    assert not nxt.calls and not council.calls and not council.host_approval_calls


@pytest.mark.parametrize(
    "change",
    [
        "signature",
        "approval_id",
        "operation",
        "worker",
        "unexpected_basis_field",
        "missing_basis",
        "expired",
    ],
)
async def test_invalid_host_approved_grant_never_dispatches(setup, change):
    import base64
    import json
    import time

    from support import COUNCIL_KEY

    from nemo_relay_nomos.wire import canonical

    plugin, council, _, _ = setup(config=config())
    original = council.authorize

    async def altered(**fields):
        decision = await original(**fields)
        envelope = json.loads(base64.b64decode(decision["writ"]))
        payload = json.loads(base64.b64decode(envelope["payload_base64"]))
        basis = payload["authorization_basis"]
        if change == "signature":
            envelope["signature"] = "00" * 64
        else:
            if change == "approval_id":
                basis["approval_id"] = "other-approval"
            elif change == "operation":
                payload["operation"]["arguments_sha256"] = "f" * 64
            elif change == "worker":
                basis["authenticated_agent_id"] = "other-worker"
            elif change == "unexpected_basis_field":
                basis["unexpected_field"] = True
            elif change == "missing_basis":
                payload.pop("authorization_basis")
            else:
                payload["expires_at"] = time.time() - 1
            encoded = canonical(payload)
            envelope["payload_base64"] = base64.b64encode(encoded).decode()
            envelope["signature"] = COUNCIL_KEY.sign(encoded).hex()
        decision["writ"] = base64.b64encode(canonical(envelope)).decode()
        return decision

    council.authorize = altered
    nxt = Next()
    outcome = await plugin.h3(context(), nxt)
    assert outcome.result["execution_status"] == "not_executed"
    assert not nxt.calls


async def test_host_approval_rejects_oversized_integer_before_journaling_or_authorization(setup):
    plugin, council, _, _ = setup(config=config())
    arguments = {**ARGS, "count": 10**640}
    nxt = Next()
    result = await plugin.h3(context(arguments, proof(arguments)), nxt)
    assert result.result["status"] == "tool_integer_too_large"
    assert result.result["execution_status"] == "not_executed"
    assert not nxt.calls and not council.host_approval_calls
    # Rejection must not consume the approval or poison the host scope.
    accepted = await plugin.h3(context(), nxt)
    assert accepted.result["status"] == "continuation_returned" and nxt.calls == [ARGS]


@pytest.mark.parametrize("fetch_fails", [False, True])
async def test_first_host_approval_loads_council_key_before_consuming_approval(setup, fetch_fails):
    from support import council_key_reply

    cfg = config()
    cfg["trust"].pop("council_public_key_hex")
    cfg["trust"]["council_public_key_source"] = "council"
    plugin, council, _, _ = setup(config=cfg)
    if fetch_fails:
        council.key_reply = "raise"
    nxt = Next()
    result = await plugin.h3(context(), nxt)
    assert council.key_calls == ["council"]
    if fetch_fails:
        assert result.result["status"] == "council_key_unavailable"
        assert result.result["execution_status"] == "not_executed"
        assert not council.host_approval_calls and not nxt.calls
        council.key_reply = council_key_reply()
        result = await plugin.h3(context(), nxt)
    assert result.result["status"] == "continuation_returned" and nxt.calls == [ARGS]
    assert len(council.host_approval_calls) == 1
    # Once initialized, subsequent distinct approvals use the pinned activation key.
    calls = len(council.key_calls)
    await plugin.h3(context(assertion=proof(approval_id="another-approval")), Next())
    assert len(council.key_calls) == calls


@pytest.mark.parametrize(
    "change", ["missing", "unexpected", "cwd", "logical_root", "execution_root", "source"]
)
async def test_host_approved_grant_runtime_must_match_held_context(setup, monkeypatch, change):
    """Even a valid Council signature cannot authorize different runtime facts."""
    from support import COUNCIL_KEY

    from nemo_relay_nomos.wire import canonical

    runtime = {
        "working_directory": "/Users/example/project",
        "workspace_mappings": [
            {"logical_root": "/workspace/project", "execution_root": "/Users/example/project"}
        ],
    }
    plugin, council, _, _ = setup(config=config(runtime_context={"source": SOURCE, "tools": [TOOL]}))
    ctx = context()
    if change != "unexpected":
        ctx.execution_context["data"]["runtime_context"] = {
            "version": 1,
            "source": SOURCE,
            "tool_name": TOOL,
            "tool_call_id": ctx.tool_call_id,
            "arguments": deepcopy(ARGS),
            "runtime": deepcopy(runtime),
        }
    original = council.authorize

    async def altered(**fields):
        assert "runtime_context_sha256" not in fields["host_approval"]
        decision = await original(**fields)
        envelope = json.loads(base64.b64decode(decision["writ"]))
        payload = json.loads(base64.b64decode(envelope["payload_base64"]))
        if change == "missing":
            payload.pop("runtime_context")
        elif change == "unexpected":
            payload["runtime_context"] = {"version": 1, "source": SOURCE, "runtime": runtime}
        elif change == "cwd":
            payload["runtime_context"]["runtime"]["working_directory"] = "/another-project"
        elif change == "source":
            payload["runtime_context"]["source"] = "another.application"
        else:
            payload["runtime_context"]["runtime"]["workspace_mappings"][0][change] = "/another-project"
        encoded = canonical(payload)
        envelope["payload_base64"] = base64.b64encode(encoded).decode()
        envelope["signature"] = COUNCIL_KEY.sign(encoded).hex()
        decision["writ"] = base64.b64encode(canonical(envelope)).decode()
        return decision

    def unexpected_claim(*args, **kwargs):
        pytest.fail("a mismatched runtime must be rejected before claiming the Writ nonce")

    council.authorize = altered
    monkeypatch.setattr(plugin.store, "claim_writ", unexpected_claim)
    nxt = Next()
    outcome = await plugin.h3(ctx, nxt)
    assert outcome.result["status"] == "writ_runtime_context_mismatch"
    assert outcome.result["execution_status"] == "not_executed"
    assert not nxt.calls
