# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Permission-gated delegated approval produces verifiable execution authority."""

import asyncio
import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from nomos.auth.authenticator import AgentIdentity
from nomos.auth.permissions import PermissionScope, permissions_for_role
from nomos.auth.writ_factory import WritFactory
from nomos.config import settings
from nomos.config.settings import OPAConfig, StorageConfig
from nomos.level_0.types import CouncilMember
from nomos.level_0.types.host_approval import HostApprovalAttestation
from nomos.level_0.types.runtime_context import ToolRuntimeContext
from nomos.level_1.ledger import LedgerEntryType
from nomos.llm.council_agent import ChairmanPreAuthDecision, IntentEvaluation, ReviewFailure
from nomos.opa import OPAEvaluationError, OPAPolicyDecision
from nomos.opa.client import parse_opa_decision
from nomos.opa.shell_parser import ShellParser, ShellParserResult
from nomos.service.audit import _ReviewRecordedDifferentlyError
from nomos.service.council_service import request_agent_token
from nomos.service.errors import DependencyUnavailableError
from nomos.service.schemas import AuthorizeInput, IntentStatusInput
from tests.opa_test_support import RecordingOPAClient, make_opa_service
from tests.postgres_test_support import ReviewConflictError


class ClaimStore:
    """Deterministic store double; backend durability is tested separately."""

    def __init__(self):
        self.claims = {}
        self.close = AsyncMock()
        self.writs = {}

    async def claim_host_approval(self, key, intent_id):
        if key in self.claims:
            return False
        self.claims[key] = intent_id
        return True

    async def get_host_approval_intent_id(self, key):
        return self.claims.get(key)

    async def store_writ(self, key, value):
        self.writs[key] = value

    async def store_intent(self, *args):
        pass

    async def close(self):
        pass


def request(*, approval_id="approval-1", runtime=False, command="rm note.txt", **updates):
    context = (
        ToolRuntimeContext.model_validate(
            {
                "version": 1,
                "source": "example.application",
                "runtime": {"working_directory": "/Users/example/project"},
            }
        )
        if runtime
        else None
    )
    call = {"tool_name": "shell.run", "arguments": {"command": command}, "subject": "user"}
    if context is not None:
        call["runtime_context"] = context
    ordinary = AuthorizeInput(
        agent_id="caller-supplied-name",
        council_id="opa-test-council",
        tool_call=call,
        description="Remove one requested file",
        justification="The host verified saved approval",
    )
    approval = HostApprovalAttestation(
        version=1,
        source="example.application",
        approval_id=approval_id,
        operation=ordinary.tool_call.to_operation(),
        attested_at=time.time(),
        expires_at=time.time() + 60,
    )
    return ordinary.model_copy(update={"host_approval": approval, **updates})


def service(
    tmp_path,
    monkeypatch,
    *,
    verdict="requires_human_approval",
    permission=True,
    runtime_permission=True,
    store=None,
):
    svc = make_opa_service(tmp_path)
    svc._durable_store = store or ClaimStore()
    svc._opa_client = RecordingOPAClient(
        OPAPolicyDecision(
            allow=verdict == "allow",
            decision=verdict,
        )
    )
    identity = AgentIdentity(
        agent_id="authenticated-worker",
        display_name="Test worker",
        permissions=(
            {"tool:write"}
            | ({"host_approval:attest"} if permission else set())
            | ({"runtime_context:attest"} if runtime_permission else set())
        ),
        councils={svc.council_id},
    )
    monkeypatch.setattr(svc, "_resolve_pre_intent_agent", AsyncMock(return_value=(identity, None)))
    return svc


def configure_signed_handoff(svc):
    svc._settings.storage = StorageConfig(
        mode="postgres",
        dsn="postgresql://localhost/nomos_test",
        host_approval_claims="enabled",
    )


def add_reviewer(svc, member_id, decision):
    evaluation = (
        IntentEvaluation(decision=decision, reasoning=f"Reviewer chose {decision}.")
        if decision is not None
        else ReviewFailure("timeout", {}, None)
    )
    evaluate = AsyncMock(return_value=evaluation)
    svc._agents.append(
        SimpleNamespace(
            member_id=member_id,
            display_name=member_id,
            provider_name="fixture",
            evaluate_intent=evaluate,
        )
    )
    svc.council.register_council_member(
        CouncilMember(member_id=member_id, public_key_hex="", display_name=member_id, weight=1)
    )
    return evaluate


def test_approval_rejects_an_obsolete_runtime_digest_field():
    fields = request(runtime=True).host_approval.model_dump()
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        HostApprovalAttestation.model_validate({**fields, "runtime_context_sha256": None})


def test_permission_is_separate_from_operation_permissions():
    assert PermissionScope.HOST_APPROVAL_ATTEST.value == "host_approval:attest"
    for role in ["readonly", "developer", "operator", "demo", "admin"]:
        assert {"host_approval:attest", "runtime_context:attest"}.isdisjoint(
            permissions_for_role(role)
        )
    assert {"infra:destroy", "tool:write"}.issubset(permissions_for_role("admin"))


@pytest.mark.asyncio
async def test_admin_needs_explicit_host_approval_grant(tmp_path, monkeypatch):
    svc = service(tmp_path, monkeypatch)
    identity = AgentIdentity("authenticated-worker", "Worker", set(permissions_for_role("admin")))
    monkeypatch.setattr(svc, "_resolve_pre_intent_agent", AsyncMock(return_value=(identity, None)))
    req = request()

    result = await svc.authorize(req)
    assert result.status == "denied"
    assert result.missing_permissions == ["host_approval:attest"]
    assert not svc._opa_client.calls
    assert not svc._durable_store.claims

    identity.permissions.add("host_approval:attest")
    result = await svc.authorize(req)
    assert result.status == "approved", result.error
    assert result.writ


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["allow", "requires_human_approval"])
@pytest.mark.parametrize("runtime", [False, True])
async def test_valid_assertion_yields_signed_bound_grant(tmp_path, monkeypatch, verdict, runtime):
    svc = service(tmp_path, monkeypatch, verdict=verdict)
    req = request(runtime=runtime)
    result = await svc.authorize(req)
    assert result.status == "approved", result.error
    writ = WritFactory.deserialize_writ(result.writ)
    assert writ.verify(svc._key_manager.key_pair.public_key)
    payload = writ.payload()
    assert payload.operation == req.tool_call.to_operation()
    assert payload.target_agent_id == "authenticated-worker"
    assert payload.authorization_basis.authenticated_agent_id == "authenticated-worker"
    assert payload.authorization_basis.approval_id == "approval-1"
    assert payload.threshold_used == "host_human_approval"
    assert payload.runtime_context == req.tool_call.runtime_context
    assert "runtime_context_sha256" not in req.host_approval.model_dump()
    assert "runtime_context_sha256" not in payload.authorization_basis.model_dump()
    assert payload.expires_at <= req.host_approval.expires_at
    assert payload.expires_at - payload.issued_at <= 30
    assert writ.member_votes == []
    assert result.chairman is None
    assert len(svc._durable_store.claims) == 1
    assert len(svc._durable_store.writs) == 1
    ledger = svc.council.ledger
    reviews = [
        ledger.get(i).payload
        for i in range(ledger.length())
        if ledger.get(i).entry_type.value == "intent_review_recorded"
    ]
    assert {r["request_type"] for r in reviews} == {"policy_only", "host_approved"}
    grant = next(r for r in reviews if r["request_type"] == "host_approved")
    assert (
        grant["intent"]["metadata"]["authorization_basis"]["policy_check_id"]
        == payload.authorization_basis.policy_check_id
    )
    assert grant["quorum"] == {}
    attempts = [
        entry.payload
        for entry in ledger.query_by_intent(result.decision_id)
        if entry.entry_type == LedgerEntryType.WRIT_ISSUANCE_RECORDED
    ]
    assert [entry["outcome"] for entry in attempts] == ["started", "completed"]
    assert attempts[-1]["writ_id"] == result.writ_id
    assert attempts[-1]["writ_storage"] == attempts[-1]["intent_link"] == "acknowledged"


@pytest.mark.asyncio
@pytest.mark.parametrize("replay_verdict", ["allow", "deny"])
async def test_council_human_approval_waits_for_verified_host_and_current_policy(
    tmp_path, monkeypatch, replay_verdict
):
    svc = service(tmp_path, monkeypatch, verdict="allow")
    configure_signed_handoff(svc)
    replay = request()
    review = replay.model_copy(update={"host_approval": None})
    evaluate = add_reviewer(svc, "reviewer", "requires_human_approval")

    result = await svc.authorize(review)

    assert result.status == "requires_human_approval", result.error
    assert result.writ is None
    assert not svc._durable_store.claims
    assert not svc._durable_store.writs
    assert svc.council.mint_token(result.decision_id) is None
    workflow = svc.council.get_workflow(result.decision_id)
    assert workflow.is_terminal and workflow.approved_at is None
    restored = type(workflow).from_durable_dict(workflow.to_durable_dict())
    assert restored.state == workflow.state and restored.is_terminal
    assert restored.completed_at == workflow.completed_at
    audit = svc.council.ledger.get_review_by_intent(result.decision_id)
    assert audit.payload["final"]["decision"] == "requires_human_approval"
    assert audit.payload["quorum"]["human_approval_weight"] == 1

    svc._opa_client = RecordingOPAClient(
        OPAPolicyDecision(allow=replay_verdict == "allow", decision=replay_verdict)
    )
    replay_result = await svc.authorize(replay)

    assert replay_result.status == ("approved" if replay_verdict == "allow" else "denied")
    assert bool(replay_result.writ) == (replay_verdict == "allow")
    evaluate.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("review_first", [True, False], ids=["council-first", "host-first"])
async def test_explicit_single_approver_rule_accepts_verified_host_approval(
    tmp_path, monkeypatch, review_first
):
    from nomos.level_1.policy.rules import DecisionType, PolicyRule

    svc = service(tmp_path, monkeypatch, verdict="allow")
    configure_signed_handoff(svc)
    svc.council._policy_engine.rules.add(
        PolicyRule(
            rule_id="test-single-approver",
            name="Require one approval",
            priority=0,
            decision=DecisionType.REQUIRE_APPROVAL,
            required_approvers=1,
        )
    )
    evaluate = add_reviewer(svc, "reviewer", "requires_human_approval")
    replay = request()

    if review_first:
        review = await svc.authorize(replay.model_copy(update={"host_approval": None}))
        assert review.status == "requires_human_approval", review.error
        assert review.writ is None
        assert not svc._durable_store.claims
        workflow = svc.council.get_workflow(review.decision_id)
        assert workflow.evaluation_result.decision.rule_id == "test-single-approver"

    result = await svc.authorize(replay)

    assert result.status == "approved", result.error
    writ = WritFactory.deserialize_writ(result.writ)
    assert writ.verify(svc._key_manager.key_pair.public_key)
    assert writ.payload().threshold_used == "host_human_approval"
    assert writ.member_votes == []
    assert len(svc._durable_store.claims) == 1
    if review_first:
        evaluate.assert_awaited_once()
    else:
        evaluate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unavailable", "reason"),
    [
        ("redis", "PostgreSQL"),
        ("claims_disabled", "PostgreSQL"),
        ("store_unavailable", "PostgreSQL"),
        ("unauthenticated", "host_approval:attest"),
        ("missing_scope", "host_approval:attest"),
        ("opa_disabled", "OPA allow verdict"),
        ("opa_fail_open", "OPA allow verdict"),
        ("opa_undefined", "OPA allow verdict"),
        ("signer_missing", "Council signer"),
    ],
)
async def test_conditional_vote_denied_when_signed_handoff_is_unavailable(
    tmp_path, monkeypatch, unavailable, reason
):
    svc = service(tmp_path, monkeypatch, verdict="allow", permission=unavailable != "missing_scope")
    if unavailable != "redis":
        configure_signed_handoff(svc)
    if unavailable == "claims_disabled":
        svc._settings.storage.host_approval_claims = "disabled"
    elif unavailable == "store_unavailable":
        svc._durable_store = None
    elif unavailable == "unauthenticated":
        svc._resolve_pre_intent_agent.return_value = (None, None)
    elif unavailable == "opa_disabled":
        svc._opa_client = None
    elif unavailable in {"opa_fail_open", "opa_undefined"}:
        svc._opa_client = RecordingOPAClient(
            OPAPolicyDecision(
                allow=True,
                evaluation_state="error" if unavailable == "opa_fail_open" else "undefined",
            )
        )
    elif unavailable == "signer_missing":
        svc._key_manager = None
    add_reviewer(svc, "reviewer", "requires_human_approval")

    result = await svc.authorize(request().model_copy(update={"host_approval": None}))

    assert result.status == "denied"
    assert result.writ is None
    assert reason in result.error
    workflow = svc.council.get_workflow(result.decision_id)
    assert workflow.state.value == "denied"
    audit = svc.council.ledger.get_review_by_intent(result.decision_id).payload
    assert audit["final"]["decision"] == "deny"
    assert audit["final"]["denial_reason"] == result.error
    assert audit["quorum"]["outcome"] == "requires_human_approval"
    assert workflow.to_durable_dict()["state"] == "denied"
    if svc._durable_store is not None:
        assert not svc._durable_store.claims and not svc._durable_store.writs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("parser_outcome", "status", "reason"),
    [
        ("parsed", "requires_human_approval", ""),
        ("limit_exceeded", "denied", "Submit a simpler operation"),
        ("unavailable", "denied", "Retry when the parser is available"),
    ],
)
async def test_council_approval_handoff_requires_usable_parser_facts(
    tmp_path, monkeypatch, parser_outcome, status, reason
):
    monkeypatch.setattr(settings, "sys", SimpleNamespace(platform="linux"))
    svc = service(tmp_path, monkeypatch, verdict="allow")
    configure_signed_handoff(svc)
    svc._settings.opa = OPAConfig(
        url="https://opa.example",
        policy_id="local-bash",
        forward_tool_arguments=True,
        shell_command_arguments={"shell.run": "command"},
    )
    svc._shell_parser = AsyncMock(spec=ShellParser)
    facts = [{"executable": "printf", "name": "printf", "argv": ["hello"]}]
    svc._shell_parser.analyze.return_value = ShellParserResult(
        parser_outcome, facts if parser_outcome != "unavailable" else []
    )
    add_reviewer(svc, "reviewer", "requires_human_approval")
    command = "if true; then printf hello; fi"
    try:
        result = await svc.authorize(
            request(command=command).model_copy(update={"host_approval": None})
        )

        svc._shell_parser.analyze.assert_awaited_once_with(command)
        assert result.opa_evaluation.decision == "allow"
        assert result.status == status
        if reason:
            assert reason in result.error
        assert not result.writ
        audit = svc.council.ledger.get_review_by_intent(result.decision_id).payload
        assert audit["quorum"]["outcome"] == "requires_human_approval"
        assert audit["final"]["state"] == status
        assert not svc._durable_store.claims and not svc._durable_store.writs
    finally:
        await svc.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("signed_ready", [True, False])
@pytest.mark.parametrize(
    "audit_outcome", ["stored_on_retry", "first_append_conflict", "retry_conflict"]
)
async def test_conditional_audit_status_after_append_failure(
    tmp_path, monkeypatch, signed_ready, audit_outcome
):
    svc = service(tmp_path, monkeypatch, verdict="allow")
    if signed_ready:
        configure_signed_handoff(svc)
    add_reviewer(svc, "approver", "approve")
    add_reviewer(svc, "conditional", "requires_human_approval")
    add_reviewer(svc, "unavailable", None)
    svc._chairman = SimpleNamespace(
        provider_name="fixture",
        pre_authorize=AsyncMock(
            return_value=ChairmanPreAuthDecision(
                authorized=True, threshold="quorum", risk_level="low"
            )
        ),
    )
    monkeypatch.setattr(svc, "start_workflow_maintenance", lambda: None)
    snapshots = {}

    def store_snapshot(snapshot):
        snapshots[snapshot.intent_id] = snapshot.data()
        return True

    svc._workflow_runtime.store = SimpleNamespace(upsert_snapshot=store_snapshot)
    ledger = svc.council.ledger
    original_append = ledger.append
    attempts = []
    first_append_conflicts = audit_outcome == "first_append_conflict"
    has_conflict = audit_outcome != "stored_on_retry"

    def append(entry_type, payload, **kwargs):
        if entry_type is not LedgerEntryType.INTENT_REVIEW_RECORDED:
            return original_append(entry_type, payload, **kwargs)
        attempts.append(payload)
        if len(attempts) == 1 and not first_append_conflicts:
            raise RuntimeError("test audit append failed")
        if has_conflict:
            competing_review = {
                **payload,
                "final": {
                    **payload["final"],
                    "decision": "deny",
                    "state": "denied",
                    "denial_reason": "Competing review denied the operation",
                },
            }
            original_append(entry_type, competing_review, **kwargs)
            raise ReviewConflictError()
        return original_append(entry_type, payload, **kwargs)

    monkeypatch.setattr(ledger, "append", append)
    readers = {
        "owner": AgentIdentity(
            agent_id="authenticated-worker",
            display_name="Owner",
            permissions=set(),
            councils={svc.council_id},
        ),
        "other": AgentIdentity(
            agent_id="another-worker",
            display_name="Other Council member",
            permissions=set(),
            councils={svc.council_id},
        ),
    }
    monkeypatch.setattr(svc, "authenticate_agent", AsyncMock(side_effect=readers.get))

    async def read_status(reader, intent_id):
        token = request_agent_token.set(reader)
        try:
            return await svc.read_intent_status(IntentStatusInput(intent_id=intent_id))
        finally:
            request_agent_token.reset(token)

    async def assert_status_is_hidden(intent_id):
        hidden = await read_status("other", intent_id)
        absent = await read_status("other", "unknown-intent")
        assert not hidden.found
        assert hidden.model_dump(exclude={"intent_id"}) == absent.model_dump(exclude={"intent_id"})

    try:
        initial_error = _ReviewRecordedDifferentlyError if first_append_conflicts else RuntimeError
        initial_reason = (
            "no matching committed audit record"
            if first_append_conflicts
            else "test audit append failed"
        )
        with pytest.raises(initial_error, match=initial_reason):
            await svc.authorize(request().model_copy(update={"host_approval": None}))

        [original_payload] = attempts
        intent_id = original_payload["intent_id"]
        assert (intent_id in svc.council._record_owed) == (not first_append_conflicts)
        workflow = svc.council.get_workflow(intent_id)
        assert workflow.state.value == ("requires_human_approval" if signed_ready else "denied")
        # This is the last snapshot a replacement could read after a crash.
        assert snapshots[intent_id]["state"] == "awaiting_approval"
        status_input = IntentStatusInput(intent_id=intent_id)
        expected_error = (
            "Review audit conflicts with the ledger record"
            if first_append_conflicts
            else "Review audit is pending"
        )
        for status in (
            svc.check_intent_status(status_input),
            await svc.check_intent_status_async(status_input),
            await read_status("owner", intent_id),
        ):
            assert status.found and not status.state and not status.decision
            assert status.error == expected_error
        await assert_status_is_hidden(intent_id)

        await svc._record_expired_reviews()
        await svc._record_expired_reviews()
        assert await svc._workflow_runtime.flush(intent_id, workflow.logical_version)

        assert len(attempts) == (1 if first_append_conflicts else 2)
        assert all(payload is original_payload for payload in attempts)
        assert intent_id not in svc.council._record_owed
        assert intent_id not in svc._undecided_reviews
        [recorded] = ledger.query_by_intent(intent_id)
        assert recorded.entry_type is LedgerEntryType.INTENT_REVIEW_RECORDED
        assert not svc._durable_store.claims and not svc._durable_store.writs
        if has_conflict:
            assert (
                recorded.payload["final"]["denial_reason"]
                == "Competing review denied the operation"
            )
            assert not workflow.metadata.get("audit_committed")
            assert snapshots[intent_id]["state"] == "awaiting_approval"
            owner_status = await read_status("owner", intent_id)
            assert owner_status.found and not owner_status.state and not owner_status.decision
            assert owner_status.error == "Review audit conflicts with the ledger record"
            await assert_status_is_hidden(intent_id)
            return
        assert workflow.metadata["audit_committed"]
        assert snapshots[intent_id]["state"] == workflow.state.value
        assert snapshots[intent_id]["metadata"]["audit_committed"]
        assert (await svc.check_intent_status_async(status_input)).state == workflow.state.value
        owner_status = await read_status("owner", intent_id)
        assert owner_status.found and not owner_status.error
        assert owner_status.state == workflow.state.value
        await assert_status_is_hidden(intent_id)
        record = recorded.payload
        assert record == original_payload
        assert record["final"]["decision"] == (
            "requires_human_approval" if signed_ready else "deny"
        )
        assert record["quorum"]["outcome"] == "requires_human_approval"
        assert {vote["decision"] for vote in record["quorum"]["member_votes"]} == {
            "approve",
            "requires_human_approval",
        }
    finally:
        await svc.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("second_vote", ["requires_human_approval", "approve"])
async def test_native_quorum_preserves_outright_approval_and_blocks_host_handoff(
    tmp_path, monkeypatch, second_vote
):
    from nomos.level_1.policy.rules import DecisionType, PolicyRule

    svc = service(tmp_path, monkeypatch, verdict="allow")
    svc.council._policy_engine.rules.add(
        PolicyRule(
            rule_id="test-native-quorum",
            name="Require native quorum",
            priority=0,
            decision=DecisionType.REQUIRE_QUORUM,
            required_quorum_weight=2,
        )
    )
    for member_id, decision in (("first", "approve"), ("second", second_vote)):
        svc.council.register_council_member(
            CouncilMember(member_id=member_id, public_key_hex="", display_name=member_id, weight=1)
        )
        svc._agents.append(
            SimpleNamespace(
                member_id=member_id,
                display_name=member_id,
                provider_name="fixture",
                evaluate_intent=AsyncMock(
                    return_value=IntentEvaluation(
                        decision=decision,
                        reasoning=f"Reviewer chose {decision}.",
                        guidance="Ask the user for approval." if decision != "approve" else "",
                    )
                ),
            )
        )

    replay = request()
    result = await svc.authorize(replay.model_copy(update={"host_approval": None}))
    workflow = svc.council.get_workflow(result.decision_id)
    audit = svc.council.ledger.get_review_by_intent(result.decision_id).payload
    assert workflow.vote_record.required_weight == 2
    assert [vote.decision for vote in result.council_members] == ["approve", second_vote]

    if second_vote == "approve":
        assert result.status == "approved", result.error
        assert workflow.state.value == "approved"
        assert result.writ is not None
        assert WritFactory.deserialize_writ(result.writ).verify(
            svc._key_manager.key_pair.public_key
        )
        assert audit["final"]["decision"] == "approve"
    else:
        assert result.status == "denied"
        assert result.writ is None
        assert workflow.state.value == "denied"
        assert result.error == workflow.denial_reason
        assert "Council policy requires further authorization" in result.error
        assert result.error in result.guidance
        assert "Ask the user for approval." not in result.guidance
        assert audit["final"]["decision"] == "deny"
        assert audit["final"]["denial_reason"] == result.error
        assert audit["quorum"]["outcome"] == "requires_human_approval"
        assert audit["quorum"]["member_votes"][1]["decision"] == second_vote

        replay_result = await svc.authorize(replay)
        assert replay_result.status == "denied"
        assert replay_result.writ is None
        assert not svc._durable_store.writs
    assert not svc._durable_store.claims


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["missing", "working_directory"])
async def test_host_approved_runtime_cannot_be_changed_without_invalidating_signature(
    tmp_path, monkeypatch, change
):
    svc = service(tmp_path, monkeypatch)
    req = request(runtime=True)
    result = await svc.authorize(req)
    assert result.status == "approved", result.error
    writ = WritFactory.deserialize_writ(result.writ)
    payload = json.loads(writ.signed_bytes())
    assert payload["runtime_context"] == req.tool_call.runtime_context.model_dump(mode="json")
    if change == "missing":
        payload.pop("runtime_context")
    else:
        payload["runtime_context"]["runtime"]["working_directory"] = "/another-project"
    tampered = writ.model_copy(
        update={"payload_base64": base64.b64encode(json.dumps(payload).encode()).decode()}
    )
    assert not tampered.verify(svc._key_manager.key_pair.public_key)


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", [False, True])
async def test_ordinary_account_cannot_assert_human_approval(tmp_path, monkeypatch, runtime):
    svc = service(tmp_path, monkeypatch, permission=False)
    result = await svc.authorize(request(runtime=runtime))
    assert result.status == "denied"
    assert result.missing_permissions == ["host_approval:attest"]
    assert svc._opa_client.calls == []
    assert not svc._durable_store.claims


@pytest.mark.asyncio
async def test_unauthenticated_deployment_cannot_attest(tmp_path, monkeypatch):
    svc = service(tmp_path, monkeypatch)
    monkeypatch.setattr(svc, "_resolve_pre_intent_agent", AsyncMock(return_value=(None, None)))
    result = await svc.authorize(request())
    assert result.status == "denied"
    assert result.writ is None


@pytest.mark.asyncio
async def test_initial_host_approval_authentication_outage_is_retryable(tmp_path, monkeypatch):
    svc = service(tmp_path, monkeypatch)
    monkeypatch.setattr(
        svc,
        "_resolve_pre_intent_agent",
        AsyncMock(side_effect=DependencyUnavailableError("Authentication")),
    )
    result = await svc.authorize(request())

    assert result.status == "error"
    assert result.error_code == "dependency_unavailable"
    assert result.retryable
    assert result.writ is None
    assert not result.writ_id
    assert not svc._opa_client.calls
    assert not svc._durable_store.claims


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["redis", "postgres_disabled"])
async def test_unsupported_durability_stops_before_signing(tmp_path, monkeypatch, backend):
    from nomos.config.settings import RedisConfig
    from nomos.store.postgres_store import PostgresStore
    from nomos.store.redis_store import RedisStore

    svc = service(tmp_path, monkeypatch)
    svc._durable_store = (
        RedisStore(RedisConfig())
        if backend == "redis"
        else PostgresStore("postgresql://localhost/unused")
    )
    signing = AsyncMock()
    monkeypatch.setattr(svc._writ_signing, "sign", signing)
    result = await svc.authorize(request())
    assert result.status == "error"
    assert result.error_code == "host_approval_durability_unavailable"
    assert result.writ is None
    signing.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["deny", "disabled", "undefined", "fail_open"])
async def test_policy_never_bypassed_by_human_approval(tmp_path, monkeypatch, case):
    svc = service(tmp_path, monkeypatch, verdict="deny")
    if case == "disabled":
        svc._opa_client = None
    elif case == "undefined":
        svc._opa_client = RecordingOPAClient(parse_opa_decision({}))
    elif case == "fail_open":
        svc._settings.opa.fail_closed = False
        svc._opa_client = RecordingOPAClient(error=OPAEvaluationError("unavailable"))
    result = await svc.authorize(request())
    assert result.status in {"denied", "error"}
    assert result.writ is None
    assert not svc._durable_store.claims


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_verdict", ["allow", "deny", "requires_human_approval"])
async def test_host_grant_checks_execution_policy_while_standalone_inspection_stays_read_only(
    tmp_path, monkeypatch, execution_verdict
):
    """An inspection allowance must not override a custom execution prohibition."""

    class RequestScopedPolicy(RecordingOPAClient):
        async def evaluate(self, input_doc):
            self.calls.append(input_doc)
            # Model a policy that allows inspection but separately gates execution.
            verdict = execution_verdict if input_doc["request"]["type"] == "authorize" else "allow"
            return OPAPolicyDecision(allow=verdict == "allow", decision=verdict)

    svc = service(tmp_path, monkeypatch)
    policy = RequestScopedPolicy()
    svc._opa_client = policy
    req = request()
    inspection = await svc.authorize(
        req.model_copy(update={"host_approval": None, "policy_only": True})
    )
    assert inspection.status == "policy_allowed"
    assert inspection.writ is None
    assert not svc._durable_store.claims
    assert not svc._durable_store.writs

    result = await svc.authorize(req)

    assert [call["request"]["type"] for call in policy.calls] == ["policy_only", "authorize"]
    if execution_verdict == "deny":
        assert result.status == "denied"
        assert result.writ is None
        assert not svc._durable_store.claims
        assert not svc._durable_store.writs
    else:
        assert result.status == "approved", result.error
        writ = WritFactory.deserialize_writ(result.writ)
        assert writ.verify(svc._key_manager.key_pair.public_key)
        assert writ.payload().authorization_basis.policy_decision == execution_verdict


@pytest.mark.asyncio
@pytest.mark.parametrize("parser_outcome", ["limit_exceeded", "unavailable"])
@pytest.mark.parametrize("verdict", ["allow", "requires_human_approval", "deny"])
async def test_host_replay_cannot_mint_when_the_shell_fallback_loses_facts(
    tmp_path, monkeypatch, parser_outcome, verdict
):
    monkeypatch.setattr(settings, "sys", SimpleNamespace(platform="linux"))
    svc = service(tmp_path, monkeypatch, verdict=verdict)
    svc._settings.opa = OPAConfig(
        url="https://opa.example",
        policy_id="local-bash",
        forward_tool_arguments=True,
        shell_command_arguments={"shell.run": "command"},
    )
    svc._shell_parser = AsyncMock(spec=ShellParser)
    facts = (
        [{"executable": "rm", "name": "rm", "argv": ["note.txt"]}]
        if parser_outcome == "limit_exceeded"
        else []
    )
    svc._shell_parser.analyze.return_value = ShellParserResult(parser_outcome, facts)
    command = "if [ -n fixture ]; then rm note.txt; fi"

    result = await svc.authorize(request(command=command))

    svc._shell_parser.analyze.assert_awaited_once_with(command)
    (policy_input,) = svc._opa_client.calls
    assert policy_input["request"]["type"] == "authorize"
    assert policy_input["intent"]["shell_analysis"]["fully_parsed"] is False
    assert policy_input["intent"]["shell_analysis"]["commands"] == facts
    assert result.writ is None
    assert not svc._durable_store.claims
    assert not svc._durable_store.writs
    if verdict == "deny":
        assert result.status == "denied"
        assert result.error_code is None
    else:
        assert result.status == "error"
        assert result.error_code == f"shell_parser_{parser_outcome}"
        assert result.retryable is (parser_outcome == "unavailable")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["expired", "future", "changed_arguments"])
async def test_invalid_assertion_stops_before_policy(tmp_path, monkeypatch, case):
    svc = service(tmp_path, monkeypatch)
    req = request()
    if case == "expired":
        req.host_approval = req.host_approval.model_copy(
            update={"attested_at": time.time() - 80, "expires_at": time.time() - 20}
        )
    elif case == "future":
        req.host_approval = req.host_approval.model_copy(
            update={"attested_at": time.time() + 60, "expires_at": time.time() + 90}
        )
    elif case == "changed_arguments":
        req.tool_call.arguments["command"] = "rm other.txt"
    result = await svc.authorize(req)
    assert result.status == "error"
    assert result.writ is None
    assert svc._opa_client.calls == []


@pytest.mark.asyncio
async def test_two_replicas_issue_only_one_grant_for_an_approval(tmp_path, monkeypatch):
    store = ClaimStore()
    first = service(tmp_path / "first", monkeypatch, store=store)
    second = service(tmp_path / "second", monkeypatch, store=store)
    results = await asyncio.gather(first.authorize(request()), second.authorize(request()))
    assert sorted(r.status for r in results) == ["approved", "error"]
    assert len(store.writs) == 1
    # Even refreshing the assertion's timestamps cannot reuse the approval ID.
    assert (await second.authorize(request())).status == "error"


@pytest.mark.asyncio
async def test_failure_after_consumption_does_not_release_approval(tmp_path, monkeypatch):
    svc = service(tmp_path, monkeypatch)
    monkeypatch.setattr(
        svc._writ_signing, "sign", AsyncMock(side_effect=RuntimeError("private signer detail"))
    )
    result = await svc.authorize(request())
    assert result.status == "error"
    assert len(svc._durable_store.claims) == 1
    assert "private signer detail" not in result.model_dump_json()
    ledger = svc.council.ledger
    outcome = ledger.query_by_intent(result.decision_id)[-1].payload
    assert outcome["outcome"] == "failed"
    assert outcome["stage"] == "signing"
    assert not outcome["signature_confirmed"]
    assert outcome["writ_storage"] == outcome["intent_link"] == "not_attempted"
    assert (await svc.authorize(request())).status == "error"


def test_inspection_cannot_request_a_grant():
    with pytest.raises(ValidationError):
        AuthorizeInput.model_validate(request(policy_only=True).model_dump(mode="json"))


@pytest.mark.parametrize(
    "field,value", [("version", True), ("attested_at", True), ("expires_at", float("nan"))]
)
def test_approval_rejects_coercion_and_nonfinite_times(field, value):
    fields = request().host_approval.model_dump()
    fields[field] = value
    with pytest.raises(ValidationError):
        HostApprovalAttestation.model_validate(fields)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["deny", "require_quorum", "escalate"])
async def test_existing_deterministic_restrictions_remain_in_force(tmp_path, monkeypatch, decision):
    from nomos.level_1.policy.rules import DecisionType, PolicyRule

    svc = service(tmp_path, monkeypatch)
    svc.council._policy_engine.rules.add(
        PolicyRule(
            rule_id="test-restriction",
            name="Existing operator requirement",
            priority=0,
            decision=DecisionType(decision),
        )
    )
    result = await svc.authorize(request())
    assert result.status == "denied"
    assert result.writ is None
    assert not svc._durable_store.claims


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", [{"tool:write"}, {"host_approval:attest"}])
async def test_revoked_permission_stops_before_consumption(tmp_path, monkeypatch, remaining):
    svc = service(tmp_path, monkeypatch)
    first = AgentIdentity("authenticated-worker", "Worker", {"tool:write", "host_approval:attest"})
    revoked = AgentIdentity("authenticated-worker", "Worker", remaining)
    monkeypatch.setattr(
        svc,
        "_resolve_pre_intent_agent",
        AsyncMock(
            side_effect=[
                (first, None),
                (first, None),
                (revoked, None),
            ]
        ),
    )
    result = await svc.authorize(request())
    assert result.status == "error"
    assert result.writ is None
    assert not svc._durable_store.claims


@pytest.mark.asyncio
async def test_host_approval_permission_does_not_grant_runtime_reporting(tmp_path, monkeypatch):
    svc = service(tmp_path, monkeypatch, runtime_permission=False)
    result = await svc.authorize(request(runtime=True))
    assert result.status == "error"
    assert result.error_code == "untrusted_runtime_context"
    assert result.writ is None
    assert not svc._durable_store.claims


@pytest.mark.asyncio
async def test_runtime_permission_revoked_during_inspection_prevents_grant(tmp_path, monkeypatch):
    """Reauthentication must recheck runtime authority as well as human approval."""
    svc = service(tmp_path, monkeypatch)
    first = AgentIdentity(
        "authenticated-worker",
        "Worker",
        {"tool:write", "host_approval:attest", "runtime_context:attest"},
    )
    revoked = AgentIdentity(
        "authenticated-worker", "Worker", {"tool:write", "host_approval:attest"}
    )
    monkeypatch.setattr(
        svc,
        "_resolve_pre_intent_agent",
        AsyncMock(side_effect=[(first, None), (first, None), (revoked, None)]),
    )
    result = await svc.authorize(request(runtime=True))
    assert result.status == "error"
    assert result.writ is None
    assert not svc._durable_store.claims
    assert not svc._durable_store.writs


@pytest.mark.asyncio
async def test_failed_authorization_audit_prevents_minting(tmp_path, monkeypatch):
    svc = service(tmp_path, monkeypatch)
    original = svc._record_consolidated_review

    async def record(intent, **kwargs):
        if kwargs.get("request_type") == "host_approved":
            raise RuntimeError("private audit failure")
        return await original(intent, **kwargs)

    monkeypatch.setattr(svc, "_record_consolidated_review", record)
    result = await svc.authorize(request())
    assert result.status == "error"
    assert result.writ is None
    assert len(svc._durable_store.claims) == 1
    assert not svc._durable_store.writs
    assert "private audit failure" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_failed_durable_claim_prevents_minting(tmp_path, monkeypatch):
    svc = service(tmp_path, monkeypatch)
    monkeypatch.setattr(
        svc._durable_store, "claim_host_approval", AsyncMock(side_effect=OSError("private store"))
    )
    result = await svc.authorize(request())
    assert result.status == "error"
    assert result.writ is None
    assert not svc._durable_store.writs
    assert "private store" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_assertion_expiring_during_signing_is_not_delivered(tmp_path, monkeypatch):
    svc = service(tmp_path, monkeypatch)
    req = request()
    original = svc._writ_signing.sign

    async def sign(*args, **kwargs):
        signature = await original(*args, **kwargs)
        monkeypatch.setattr(time, "time", lambda: req.host_approval.expires_at + 1)
        return signature

    monkeypatch.setattr(svc._writ_signing, "sign", sign)
    result = await svc.authorize(req)
    assert result.status == "error"
    assert result.writ is None
    assert len(svc._durable_store.claims) == 1
    assert not svc._durable_store.writs


@pytest.mark.asyncio
async def test_failed_writ_persistence_withholds_signed_grant(tmp_path, monkeypatch):
    svc = service(tmp_path, monkeypatch)
    monkeypatch.setattr(
        svc._durable_store, "store_writ", AsyncMock(side_effect=OSError("private write failure"))
    )
    result = await svc.authorize(request())
    assert result.status == "error"
    assert result.writ is None
    assert len(svc._durable_store.claims) == 1
    assert "private write failure" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_lost_link_acknowledgment_withholds_writ_and_records_uncertainty(
    tmp_path, monkeypatch
):
    svc = service(tmp_path, monkeypatch)
    linked = {}

    async def link_then_timeout(intent_id, record):
        linked[intent_id] = record["writ_id"]
        raise TimeoutError("private storage error")

    monkeypatch.setattr(svc._durable_store, "store_intent", link_then_timeout)
    approval_request = request()
    await svc.authorize(approval_request)  # The caller loses this response.
    retry = await svc.authorize(approval_request)
    assert retry.status == "error"
    assert retry.error_code == "host_approval_already_consumed"
    assert retry.writ is None
    assert not retry.writ_id
    assert list(svc._durable_store.claims.values()) == [retry.decision_id]
    assert len(svc._durable_store.writs) == 1
    outcome = svc.council.ledger.query_by_intent(retry.decision_id)[-1].payload
    assert outcome["outcome"] == "failed"
    assert outcome["writ_id"] == linked[retry.decision_id]
    assert outcome["writ_storage"] == "acknowledged"
    assert outcome["intent_link"] == "uncertain"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["council", "operation"])
async def test_duplicate_approval_does_not_reveal_an_out_of_scope_intent(
    tmp_path, monkeypatch, scope
):
    svc = service(tmp_path, monkeypatch)
    approval_request = request()
    original = await svc.authorize(approval_request)
    assert original.status == "approved", original.error
    if scope == "council":
        # Exercise the service's scope check even if a lookup can see the old ledger.
        monkeypatch.setattr(svc._settings, "council_id", "other-council")
        duplicate = approval_request.model_copy(update={"council_id": "other-council"})
    else:
        call = approval_request.tool_call.model_copy(
            update={"arguments": {"command": "rm other.txt"}}
        )
        approval = approval_request.host_approval.model_copy(
            update={"operation": call.to_operation()}
        )
        duplicate = approval_request.model_copy(
            update={"tool_call": call, "host_approval": approval}
        )

    retry = await svc.authorize(duplicate)
    assert retry.error_code == "host_approval_already_consumed"
    assert retry.decision_id == ""
    assert retry.writ is None
    assert list(svc._durable_store.claims.values()) == [original.decision_id]
    assert len(svc._durable_store.writs) == 1


@pytest.mark.asyncio
async def test_duplicate_approval_without_an_audit_record_withholds_reference(
    tmp_path, monkeypatch
):
    svc = service(tmp_path, monkeypatch)
    approval_request = request()
    original = await svc.authorize(approval_request)
    assert original.status == "approved", original.error
    monkeypatch.setattr(svc.council.ledger, "get_review_by_intent", lambda _: None)

    retry = await svc.authorize(approval_request)
    assert retry.error_code == "host_approval_already_consumed"
    assert retry.decision_id == ""
    assert retry.writ is None
    assert len(svc._durable_store.writs) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["started", "completed"])
async def test_unconfirmed_issuance_audit_withholds_host_grant(tmp_path, monkeypatch, outcome):
    svc = service(tmp_path, monkeypatch)
    ledger = svc.council.ledger
    append = ledger.append

    def lose_audit_ack(entry_type, payload, **kwargs):
        if entry_type == LedgerEntryType.WRIT_ISSUANCE_RECORDED and payload["outcome"] == outcome:
            raise TimeoutError("private audit failure")
        return append(entry_type, payload, **kwargs)

    monkeypatch.setattr(ledger, "append", lose_audit_ack)
    result = await svc.authorize(request())

    assert result.status == "error"
    assert result.writ is None
    assert len(svc._durable_store.claims) == 1
    assert bool(svc._durable_store.writs) == (outcome == "completed")
    assert (await svc.authorize(request())).status == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("requirement", ["required_approvers", "required_quorum_weight"])
async def test_host_approval_preserves_additional_approval_requirements(
    tmp_path, monkeypatch, requirement
):
    from nomos.level_1.policy.rules import DecisionType, PolicyRule

    svc = service(tmp_path, monkeypatch)
    svc.council._policy_engine.rules.add(
        PolicyRule(
            rule_id="additional-approval",
            name="Additional operator approval requirement",
            priority=0,
            decision=DecisionType.REQUIRE_APPROVAL,
            **{"required_approvers": 1, requirement: 2},
        )
    )
    result = await svc.authorize(request())
    assert result.status == "denied"
    assert result.writ is None
    assert not svc._durable_store.claims
    assert not svc._durable_store.writs


@pytest.mark.asyncio
async def test_local_path_rejection_preserves_delegated_approval(tmp_path, monkeypatch):
    """Inspection for a delegated grant still has to pass local validation."""
    from nomos.level_1.policy import paths

    svc = service(tmp_path, monkeypatch, verdict="allow")
    req = request()
    try:
        with monkeypatch.context() as limits:
            limits.setattr(paths, "_MAX_PATH_INPUT_CHARS", 1)
            rejected = await svc.authorize(req)
        assert rejected.status == "denied"
        assert rejected.opa_evaluation.state == "local_validation_rejected"
        assert rejected.opa_evaluation.decision is None
        assert rejected.writ is None
        assert not svc._opa_client.calls
        assert not svc._durable_store.claims

        retry = await svc.authorize(req)
        assert retry.status == "approved"
        assert retry.writ is not None
        assert len(svc._opa_client.calls) == len(svc._durable_store.claims) == 1
    finally:
        await svc.aclose()
