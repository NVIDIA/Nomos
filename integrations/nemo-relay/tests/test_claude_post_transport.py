# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Claude terminal events through the production reader, authenticated socket and evidence signer."""

import base64
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
import test_native_core as shared
from test_native_broker import broker as broker

from nemo_relay_nomos import native_contracts as c
from nemo_relay_nomos.claude_artifact import ArtifactPolicy
from nemo_relay_nomos.native_claude import _strict_json, claude_failure, claude_post, claude_pre
from nemo_relay_nomos.native_rpc import BrokerClient, _marshal
from nemo_relay_nomos.tool_call import StructuredToolCall
from nemo_relay_nomos.verify import verify_plugin_certified


@pytest.fixture
def fixture(monkeypatch, request):
    # The common Council fixture signs the exact tool name and arguments.
    monkeypatch.setattr(shared, "TOOL_NAME", "Bash")
    monkeypatch.setattr(shared, "ARGUMENTS", {"command": getattr(request, "param", "cat queue.txt")})
    schema = {
        "name": "Bash",
        "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}},
    }
    yield from shared.native_case(schema=schema)


@pytest.fixture
async def claimed_hook(broker):
    case, config = broker
    # The authenticated client enforces the complete frame budget, including the
    # credential, routing fields, claim, observation fields and base64 overhead.
    limits = replace(config.limits, rpc_bytes=12 * 1024, observation_bytes=48 * 1024)
    settings, report = case["settings"], case["report"]
    hook = c.HookBinding(
        settings.tool_bindings,
        case["session"],
        report.runtime,
        settings.profile,
        report.effective_config_sha256,
        settings.supported_tools,
        limits,
    )

    def client(role):
        return BrokerClient(
            config.socket_path, role, config.role_credentials[role], case["activation"], limits
        )

    capture = case["capture"]
    committed = await client("relay").call("intent.capture_batch", {"captures": [_marshal(capture)]})
    assert committed["receipts"][0]["committed"]
    event = {
        "session_id": hook.session.native_session_id,
        "cwd": case["invocation"].context.cwd,
        "tool_name": capture.tool_name,
        "tool_input": capture.business_arguments,
        "tool_use_id": capture.key.provider_call_id,
    }
    native = client("native")
    assert (await claude_pre({**event, "hook_event_name": "PreToolUse"}, hook, native)).decision == "allow"
    resolved = await native.call(
        "native.resolve", {"binding": _marshal(hook.session), "native_call_id": event["tool_use_id"]}
    )
    return case, hook, native, event, resolved["binding"]


async def test_opa_still_analyzes_native_bash_command_after_cwd_binding(claimed_hook, monkeypatch):
    case, hook, _, event, _ = claimed_hook
    # Use the enclosing Nomos checkout or the integration's optional vendor checkout.
    nomos = next(
        (
            root
            for parent in Path(__file__).resolve().parents
            for root in (parent, parent / "vendor" / "nomos")
            if (root / "nomos/opa/client.py").is_file()
        ),
        None,
    )
    if nomos is None:
        pytest.skip("requires Nomos source for the actual OPA input projection")
    monkeypatch.syspath_prepend(str(nomos))
    from nomos.config.settings import OPAConfig
    from nomos.level_0.types import Intent, ToolCallRequest
    from nomos.opa import build_intent_filter_input

    tool = ToolCallRequest.model_validate(case["council"].calls[0]["tool_call"])
    intent = Intent.create(
        agent_id=case["settings"].agent_id,
        description="Read queue",
        target_resource="queue.txt",
        command_type="api",
        operation=tool.to_operation(),
    )
    intent._tool_review_material = tool
    config = OPAConfig(
        url="https://opa.example",
        forward_tool_arguments=True,
        policy_id="local-bash",
        shell_command_arguments={"Bash": "command"},
    )
    inputs = build_intent_filter_input(
        intent, request_type="authorize", authenticated=True, opa_config=config
    )["intent"]
    assert inputs["tool_arguments"] == {"command": "cat queue.txt", "nomos": {"cwd": event["cwd"]}}
    assert [(cmd["name"], cmd["argv"]) for cmd in inputs["shell_analysis"]["commands"]] == [
        ("cat", ["queue.txt"])
    ]
    assert tool.subject == hook.session.subject


@pytest.mark.parametrize("fixture", ["cd /"], indirect=True)
async def test_directory_change_then_relative_command_in_one_session(claimed_hook, monkeypatch):
    case, hook, native, first_event, _ = claimed_hook
    core = case["core"]
    initial = case["capture"]
    second_input = {"command": "cat queue.txt"}

    async def complete(event, starting_cwd, ending_cwd, stdout):
        reply = await claude_post(
            {
                **event,
                "cwd": ending_cwd,
                "hook_event_name": "PostToolUse",
                "tool_response": {"stdout": stdout},
            },
            hook,
            native,
        )
        assert reply.decision == "observed"
        resolved = core.resolve_native(hook.session, event["tool_use_id"])
        row = core._get("call", core._key(resolved.call))
        assert row["state"] == "CERTIFIED"
        value = row["value"]
        metadata = signed_receipt(case, value, reply)
        assert metadata["claim_id"] == resolved.claim_id
        assert metadata["tool_binding"]["context"]["cwd"] == starting_cwd
        assert metadata["authorization_scope"] == value["authorization_scope"] == c.CLAUDE_CWD_SCOPE
        expected = StructuredToolCall.build(
            "Bash", {**event["tool_input"], "nomos": {"cwd": starting_cwd}}, hook.session.subject
        )
        assert case["council"].calls[-1]["tool_call"] == expected.authorization()
        assert metadata["operation"] == value["operation"] == expected.operation
        return value["receipt"]["evidence_id"]

    first_id = await complete(first_event, first_event["cwd"], "/", "")
    next_request = core.open_request(
        replace(initial.request.binding, request_id="request-relative", attempt_id="attempt-relative"),
        (
            c.ToolSchema(
                "Bash",
                {
                    "name": "Bash",
                    "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}},
                },
                True,
            ),
        ),
        "Read queue.txt from the current directory.",
        evidence_enabled=True,
    )
    second_key = c.CallKey(next_request.binding, "response-relative", "call-relative")
    second = replace(
        initial,
        key=second_key,
        request=next_request,
        business_arguments=second_input,
        intent={**shared.INTENT, "turn": next_request.turn_token, "evidence": [first_id]},
        native_call_alias=second_key.provider_call_id,
    )
    core.capture(second)
    monkeypatch.setattr(shared, "ARGUMENTS", second_input)
    case["council"].reply = shared.Council(cwd="/").reply
    second_event = {
        **first_event,
        "tool_input": second_input,
        "cwd": "/",
        "tool_use_id": second.native_call_alias,
    }
    assert (
        await claude_pre({**second_event, "hook_event_name": "PreToolUse"}, hook, native)
    ).decision == "allow"
    assert len(case["council"].calls[-1]["certified_evidence"]) == 1
    second_id = await complete(second_event, "/", "/", "here")
    assert first_id != second_id


@pytest.mark.parametrize(
    ("unicode_text", "size", "kind", "flag", "outcome"),
    [
        pytest.param(False, 32, "PostToolUse", None, "success", id="small"),
        pytest.param(True, 15_000, "PostToolUse", None, "success", id="unicode-preview"),
        pytest.param(False, 320 * 1024, "PostToolUse", None, "success", id="large"),
        pytest.param(False, 72 * 1024, "PostToolUse", "backgroundTaskId", "unknown", id="background"),
        pytest.param(False, 72 * 1024, "PostToolUse", "interrupted", "cancelled", id="interrupted"),
        pytest.param(False, 72 * 1024, "PostToolUseFailure", None, "failure", id="large-failure"),
    ],
)
async def test_authenticated_terminal_capture(claimed_hook, unicode_text, size, kind, flag, outcome):
    case, hook, native, event, resolved = claimed_hook
    text = ("Ω" if unicode_text else "A") * size
    if kind == "PostToolUseFailure":
        value = {"error": text, "is_interrupt": False}
        body = {**event, "hook_event_name": kind, **value}
        post = claude_failure
    else:
        value = {"stdout": text}
        if flag is not None:
            value[flag] = "task-1" if flag == "backgroundTaskId" else True
        body = {**event, "hook_event_name": kind, "tool_response": value}
        post = claude_post
    raw = json.dumps(body, ensure_ascii=False).encode()
    if unicode_text:
        assert len(raw) < 65536 < len(json.dumps(body).encode())
    reply = await post(_strict_json(raw, post_event=True), hook, native)
    assert reply.decision == "observed"
    stored = case["store"].db.execute("SELECT state,payload FROM native_state WHERE kind='call'").fetchone()
    row = json.loads(stored["payload"])
    observation = row["observation"]
    assert observation["claim_id"] == resolved["claim_id"]
    assert observation["call"] == resolved["call"]
    assert observation["native"] == resolved["native"]
    assert observation["outcome"] == outcome
    assert observation["truncated"] is (size > 32)
    assert observation["complete"] is False
    if outcome in ("unknown", "cancelled"):
        assert stored["state"] == "OUTCOME_UNKNOWN"
        assert json.loads(reply.stdout) == {}
        assert row["receipt"]["citable"] is False
        with pytest.raises(c.NativeError) as denied:
            case["core"].catalog(hook.session, (row["receipt"]["evidence_id"],))
        assert denied.value.code == "session_requires_reconciliation"
        return
    assert stored["state"] == "CERTIFIED"
    metadata = signed_receipt(case, row, reply)
    assert metadata["call"] == resolved["call"] and metadata["claim_id"] == resolved["claim_id"]
    assert "claude_capture" not in metadata["observation"]
    retained = base64.b64decode(metadata["observation"]["captured"], validate=True)
    assert metadata["captured_sha256"] == hashlib.sha256(retained).hexdigest()
    expected = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    assert retained and retained == expected[: len(retained)]
    if size > 32:
        assert len(retained) < min(hook.limits.rpc_bytes, hook.limits.observation_bytes, len(expected))
    else:
        assert retained == expected


def signed_receipt(case, row, reply):
    evidence_id = row["receipt"]["evidence_id"]
    assert evidence_id in json.loads(reply.stdout)["hookSpecificOutput"]["additionalContext"]
    evidence = case["store"].native_get("evidence", evidence_id, now=case["now"][0])["value"]
    signed = evidence["result"]
    verify_plugin_certified(
        signed,
        case["signer"].public_key_hex,
        executor_id=case["signer"].executor_id,
        agent_id=case["settings"].agent_id,
        council_id=case["settings"].council_id,
        writ_id=evidence["writ_id"],
    )
    metadata = json.loads(signed["stdout"])["nomos.native_observation"]
    return metadata


@pytest.mark.parametrize("hash_artifact", [False, True], ids=["preview-only", "digest"])
async def test_signed_capture_distinguishes_cli_preview_from_nomos_truncation(
    claimed_hook, tmp_path, hash_artifact
):
    case, hook, native, event, _ = claimed_hook
    artifact = tmp_path / "output.txt"
    full = b"complete saved result" * 4096
    artifact.write_bytes(full)
    response = {
        "stdout": full[:128].decode(),
        "persistedOutputPath": str(artifact),
        "persistedOutputSize": len(full),
    }
    policy = ArtifactPolicy.from_config({"root": str(tmp_path)}) if hash_artifact else None
    raw = json.dumps({**event, "hook_event_name": "PostToolUse", "tool_response": response}).encode()
    reply = await claude_post(_strict_json(raw, post_event=True), hook, native, artifact_policy=policy)
    assert reply.decision == "observed"
    stored = case["store"].db.execute("SELECT payload FROM native_state WHERE kind='call'").fetchone()
    metadata = signed_receipt(case, json.loads(stored["payload"]), reply)
    observation = metadata["observation"]
    assert observation["truncated"] is False and observation["complete"] is False
    assert observation["claude_capture"] == {
        "cli_preview": True,
        "artifact_digest": {"bytes": len(full), "sha256": hashlib.sha256(full).hexdigest()}
        if hash_artifact
        else None,
    }


async def test_oversize_or_ambiguous_envelope_leaves_claim_unresolved(claimed_hook):
    case, hook, native, event, resolved = claimed_hook
    body = {**event, "hook_event_name": "PostToolUse", "tool_response": {"stdout": "x" * (1 << 20)}}
    for raw in (json.dumps(body).encode(), b'{"tool_response":{},"tool_response":{"isError":true}}'):
        with pytest.raises(c.NativeError):
            _strict_json(raw, post_event=True)
    # In-process hook callers enforce the same ceiling.
    denied = await claude_post(body, hook, native)
    assert denied.exit_code == 2 and not denied.stdout
    stored = case["store"].db.execute("SELECT state,payload FROM native_state WHERE kind='call'").fetchone()
    row = json.loads(stored["payload"])
    assert row["claim"]["claim_id"] == resolved["claim_id"]
    assert stored["state"] == "CLAIMED" and row["observation"] is None and row["receipt"] is None
