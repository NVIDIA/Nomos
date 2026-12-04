# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Permission-gated delegated approval produces verifiable execution authority."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from nomos.auth.authenticator import AgentIdentity
from nomos.auth.permissions import PermissionScope, permissions_for_role
from nomos.auth.writ_factory import WritFactory
from nomos.level_0.types.host_approval import (
    HostApprovalAttestation,
    runtime_digest,
)
from nomos.level_0.types.runtime_context import ToolRuntimeContext
from nomos.nat.functions import AuthorizeInput
from nomos.opa import OPAEvaluationError, OPAPolicyDecision
from nomos.opa.client import parse_opa_decision
from tests.opa_test_support import RecordingOPAClient, make_opa_service


class ClaimStore:
    """Deterministic store double; backend atomicity is tested against both stores."""

    def __init__(self):
        self.claims = set()
        self.writs = {}

    async def claim_host_approval(self, key, intent_id):
        if key in self.claims:
            return False
        self.claims.add(key)
        return True

    async def store_writ(self, key, value):
        self.writs[key] = value

    async def store_intent(self, *args):
        pass


def request(*, approval_id="approval-1", runtime=False, **updates):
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
    call = {"tool_name": "shell.run", "arguments": {"command": "rm note.txt"}, "subject": "user"}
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
        runtime_context_sha256=runtime_digest(context),
        attested_at=time.time(),
        expires_at=time.time() + 60,
    )
    return ordinary.model_copy(update={"host_approval": approval, **updates})


def service(
    tmp_path, monkeypatch, *, verdict="requires_human_approval", permission=True, store=None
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
        permissions={"tool:write"} | ({"host_approval:attest"} if permission else set()),
        councils={svc.council_id},
    )
    monkeypatch.setattr(svc, "_resolve_pre_intent_agent", AsyncMock(return_value=(identity, None)))
    return svc


def test_permission_is_separate_from_operation_permissions():
    assert PermissionScope.HOST_APPROVAL_ATTEST.value == "host_approval:attest"
    for role in ["readonly", "developer", "operator", "demo"]:
        assert "host_approval:attest" not in permissions_for_role(role)
    # The existing admin role means all registered permissions, including this one.
    assert "host_approval:attest" in permissions_for_role("admin")


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["allow", "requires_human_approval"])
@pytest.mark.parametrize("runtime", [False, True])
async def test_valid_assertion_yields_signed_bound_grant(tmp_path, monkeypatch, verdict, runtime):
    svc = service(tmp_path, monkeypatch, verdict=verdict)
    if runtime:
        svc._settings.runtime_context = type(svc._settings.runtime_context).model_validate(
            {
                "trusted_hosts": [
                    {
                        "agent_id": "authenticated-worker",
                        "source": "example.application",
                        "tools": ["shell.run"],
                    }
                ],
            }
        )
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


@pytest.mark.asyncio
async def test_ordinary_account_cannot_assert_human_approval(tmp_path, monkeypatch):
    svc = service(tmp_path, monkeypatch, permission=False)
    result = await svc.authorize(request())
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
@pytest.mark.parametrize("case", ["expired", "future", "changed_arguments", "changed_runtime"])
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
    else:
        req.tool_call = req.tool_call.model_copy(
            update={
                "runtime_context": ToolRuntimeContext.model_validate(
                    {
                        "version": 1,
                        "source": "example.application",
                        "runtime": {"working_directory": "/other"},
                    }
                )
            }
        )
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
