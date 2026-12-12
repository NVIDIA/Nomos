# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""OPA diagnostics distinguish policy verdicts, outages and stages never reached."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from nomos.auth.authenticator import AgentIdentity
from nomos.auth.writ_factory import WritFactory
from nomos.level_0.types import Attestation, AttestationVector, CouncilMember, Intent
from nomos.level_1.ledger import LedgerEntryType
from nomos.llm.council_agent import IntentEvaluation
from nomos.opa import OPAEvaluationError
from nomos.opa.client import describe_opa_evaluation, parse_opa_decision
from nomos.service.schemas import AuthorizeInput, ProposeIntentInput
from nomos.system_one.router import FastPathResult
from tests.opa_test_support import RecordingOPAClient, make_opa_service

_PRIVATE_ERROR = "https://opa.example.invalid/sensitive-error-detail"
_CASES = {
    "allow": ("evaluated", True, "allow", ""),
    "deny": ("evaluated", False, "deny", "OPA policy returned false"),
    "undefined": ("undefined", False, None, "OPA decision was undefined"),
    "fail_closed": ("error", False, None, "OPA evaluation failed"),
    "fail_open": ("error", True, None, "OPA unavailable; fail-open allowed by deployment config"),
    "disabled": ("disabled", None, None, ""),
}


def _request(api, *, suffix="hello", **overrides):
    fields = {
        "agent_id": "agent-1",
        "description": "Print a synthetic diagnostic greeting",
        "target_resource": "/tmp",
        "command": f"/bin/echo {suffix}",
        "working_directory": "/tmp",
        "justification": "Requested for an isolated policy-state test",
        **overrides,
    }
    return AuthorizeInput(**fields) if api == "authorize" else ProposeIntentInput(**fields)


def _configure_opa(service, case):
    service._settings.opa.fail_closed = case != "fail_open"
    if case == "disabled":
        service._settings.opa.enabled = False
        service._opa_client = None
    elif case.startswith("fail_"):
        service._opa_client = RecordingOPAClient(error=OPAEvaluationError(_PRIVATE_ERROR))
    else:
        payload = {} if case == "undefined" else {"result": case == "allow"}
        service._opa_client = RecordingOPAClient(parse_opa_decision(payload))


def _service(tmp_path, case, *, council_decision="approve", evaluator=None):
    service = make_opa_service(tmp_path)
    _configure_opa(service, case)
    reviewed = []

    async def evaluate(intent):
        reviewed.append(intent)
        if evaluator is not None:
            return await evaluator(intent)
        return IntentEvaluation(decision=council_decision, reasoning="Synthetic member review")

    service._agents.append(
        SimpleNamespace(
            member_id="member",
            display_name="Member",
            provider_name="fixture",
            evaluate_intent=evaluate,
        )
    )
    service.council.register_council_member(
        CouncilMember(member_id="member", display_name="Member", public_key_hex="", weight=1)
    )
    return service, reviewed


def _expected(case, policy_id):
    state, allow, decision, reason = _CASES[case]
    return {
        "state": state,
        "policy_id": policy_id,
        "effective_allow": allow,
        "decision": decision,
        "reason": reason,
    }


def _reviews(service):
    ledger = service.council.ledger
    return [
        entry.payload
        for index in range(ledger.length())
        if (entry := ledger.get(index)).entry_type == LedgerEntryType.INTENT_REVIEW_RECORDED
    ]


def _assert_audit_matches_public(record, expected):
    assert record["opa"] == {
        "enabled": expected["state"] != "disabled",
        "evaluation_state": expected["state"],
        "effective_allow": expected["effective_allow"],
        "allow": expected["effective_allow"],
        "decision": expected["decision"],
        "policy_id": expected["policy_id"],
        "reason": expected["reason"],
    }


@pytest.mark.parametrize("allow", [True, False])
def test_legacy_boolean_is_an_evaluated_policy_verdict(allow):
    decision = parse_opa_decision({"result": allow})
    summary = describe_opa_evaluation(decision, policy_id="test-policy")
    assert decision.evaluation_state == "evaluated"
    assert summary.state == "evaluated"
    assert summary.decision == ("allow" if allow else "deny")
    assert summary.effective_allow is allow


@pytest.mark.parametrize("payload", [{}, {"result": None}])
def test_undefined_response_has_no_fabricated_policy_verdict(payload):
    decision = parse_opa_decision(payload)
    summary = describe_opa_evaluation(decision, policy_id="test-policy")
    assert decision.evaluation_state == "undefined"
    assert summary.effective_allow is False
    assert summary.decision is None


def test_policy_metadata_cannot_impersonate_service_evaluation_state():
    decision = parse_opa_decision(
        {
            "result": {
                "allow": False,
                "evaluation_state": "error",
                "metadata": {
                    "evaluation_error": True,
                    "undefined": True,
                    "evaluation_state": "error",
                },
            }
        }
    )
    summary = describe_opa_evaluation(decision, policy_id="test-policy")
    assert decision.evaluation_state == "evaluated"
    assert summary.state == "evaluated"
    assert summary.decision == "deny"


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["authorize", "propose_intent"])
@pytest.mark.parametrize("case", list(_CASES))
async def test_public_and_audit_state_matrix_preserves_routing(tmp_path, caplog, api, case):
    service, reviewed = _service(tmp_path, case)
    result = await getattr(service, api)(_request(api))
    expected = _expected(case, service._settings.opa.policy_id)
    assert result.opa_evaluation.model_dump() == expected
    records = _reviews(service)
    assert len(records) == 1
    _assert_audit_matches_public(records[0], expected)
    blocked = case in {"deny", "undefined", "fail_closed"}
    assert len(reviewed) == (0 if blocked else 1)
    if api == "authorize":
        assert result.status == ("denied" if blocked else "approved")
        assert (result.writ is None) is blocked
        assert (result.policy is not None) is (case == "deny")
    else:
        assert result.success is True
        assert result.state == ("denied" if blocked else "approved")
    if case in {"fail_closed", "undefined"}:
        assert "Denied by OPA policy" not in result.error
        if api == "authorize":
            guidance = " ".join(result.guidance)
            assert "forbidden" not in guidance.lower()
            assert "Safer revisions" not in guidance
    assert _PRIVATE_ERROR not in result.model_dump_json()
    assert _PRIVATE_ERROR not in json.dumps(records)
    assert _PRIVATE_ERROR not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["authorize", "propose_intent"])
@pytest.mark.parametrize("case", ["allow", "fail_open", "disabled"])
async def test_later_council_denial_does_not_relabel_opa_state(tmp_path, api, case):
    service, reviewed = _service(tmp_path, case, council_decision="deny")
    result = await getattr(service, api)(_request(api))
    expected = _expected(case, service._settings.opa.policy_id)
    assert len(reviewed) == 1
    assert result.opa_evaluation.model_dump() == expected
    if api == "authorize":
        assert result.status == "denied"
        assert result.writ is None
        assert result.policy is None
    else:
        assert result.state == "denied"
    (record,) = _reviews(service)
    _assert_audit_matches_public(record, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["authorize", "propose_intent"])
async def test_auth_rejection_before_opa_has_no_evaluation_summary(tmp_path, monkeypatch, api):
    service, reviewed = _service(tmp_path, "allow")
    monkeypatch.setattr(
        service, "_resolve_pre_intent_agent", AsyncMock(return_value=(None, "Not authenticated"))
    )
    result = await getattr(service, api)(_request(api))
    assert result.opa_evaluation is None
    assert result.error == "Not authenticated"
    assert service._opa_client.calls == []
    assert reviewed == []
    assert _reviews(service) == []


def test_unreached_stage_is_absent_from_audit_and_recorded_summary_is_frozen(tmp_path):
    service, _ = _service(tmp_path, "disabled")
    intent = Intent.create(
        agent_id="agent-1", description="Synthetic stage not reached", target_resource="/tmp"
    )
    payload = service._consolidated_review_payload(
        intent,
        request_type="authorize",
        final_state="failed",
        decision="aborted",
        workflow=None,
        opa_decision=None,
        votes=None,
        chairman=None,
        code_review=None,
        debate_history=None,
        denial_reason="Stopped before policy evaluation",
        timing=None,
    )
    assert payload["opa"] is None
    assert payload["guardrails"] is None
    summary = describe_opa_evaluation(None, policy_id="test-policy")
    with pytest.raises(ValidationError):
        summary.state = "evaluated"
    intent._opa_evaluation = summary
    assert "_opa_evaluation" not in intent.model_dump()


@pytest.mark.asyncio
async def test_policy_metadata_error_marker_still_attributes_an_actual_policy_denial(tmp_path):
    service, reviewed = _service(tmp_path, "deny")
    service._opa_client = RecordingOPAClient(
        parse_opa_decision(
            {
                "result": {
                    "allow": False,
                    "reasons": ["Explicit synthetic policy rule"],
                    "metadata": {"evaluation_error": True, "undefined": True},
                }
            }
        )
    )
    result = await service.authorize(_request("authorize"))
    assert result.status == "denied"
    assert result.opa_evaluation.state == "evaluated"
    assert result.policy is not None
    assert result.policy.reason == "Denied by OPA policy: Explicit synthetic policy rule"
    assert reviewed == []
    (record,) = _reviews(service)
    assert record["opa"]["evaluation_state"] == "evaluated"
    assert record["opa"]["decision"] == "deny"


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", [False, True])
async def test_fast_path_approval_keeps_completed_opa_summary(tmp_path, monkeypatch, mutation):
    service, reviewed = _service(tmp_path, "allow")

    async def model_stage(intent):
        # Only the model classification is a fixture; routing, signing and audit are real.
        return intent, object()

    monkeypatch.setattr(service, "_run_pre_council_filter", model_stage)
    monkeypatch.setattr(
        service,
        "_evaluate_fast_path",
        AsyncMock(
            return_value=(
                FastPathResult(enabled=not mutation, eligible=True),
                FastPathResult(enabled=mutation, eligible=True),
            )
        ),
    )
    result = await service.authorize(_request("authorize"))
    assert result.status == "approved", result.error
    assert reviewed == []
    assert result.opa_evaluation.model_dump() == _expected("allow", service._settings.opa.policy_id)
    writ = WritFactory.deserialize_writ(result.writ)
    assert writ.threshold_used == ("fast_path_mutation" if mutation else "fast_path")
    (record,) = _reviews(service)
    _assert_audit_matches_public(record, result.opa_evaluation.model_dump())


@pytest.mark.asyncio
async def test_subsequent_signer_error_preserves_opa_diagnostics(tmp_path, monkeypatch):
    service, reviewed = _service(tmp_path, "allow")
    monkeypatch.setattr(service, "_active_signer", lambda: None)
    result = await service.authorize(_request("authorize"))
    assert result.status == "error"
    assert "signer" in result.error.lower()
    assert result.opa_evaluation.model_dump() == _expected("allow", service._settings.opa.policy_id)
    assert len(reviewed) == 1
    (record,) = _reviews(service)
    _assert_audit_matches_public(record, result.opa_evaluation.model_dump())


@pytest.mark.asyncio
async def test_final_expiry_response_retains_opa_diagnostics(tmp_path, monkeypatch):
    service, _ = _service(tmp_path, "allow")
    monkeypatch.setattr(WritFactory, "writ_expired", staticmethod(lambda _: True))
    result = await service.authorize(_request("authorize"))
    assert result.status == "error"
    assert result.writ is None
    assert "expired" in result.error.lower()
    assert result.opa_evaluation.model_dump() == _expected("allow", service._settings.opa.policy_id)


@pytest.mark.asyncio
async def test_interleaved_cancelled_review_keeps_its_own_opa_snapshot(tmp_path):
    entered = asyncio.Event()
    held_intents = []

    async def pending_member(intent):
        held_intents.append(intent)
        entered.set()
        await asyncio.Event().wait()

    service, _ = _service(tmp_path, "fail_open", evaluator=pending_member)

    class InterleavedOPA:
        async def evaluate(self, document):
            if document["intent"]["command"].endswith("first"):
                raise OPAEvaluationError(_PRIVATE_ERROR)
            return parse_opa_decision({"result": False})

    service._opa_client = InterleavedOPA()
    first = asyncio.create_task(service.authorize(_request("authorize", suffix="first")))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        second = await service.authorize(_request("authorize", suffix="second"))
        assert second.opa_evaluation.state == "evaluated"
        assert second.opa_evaluation.decision == "deny"
    finally:
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    records = _reviews(service)
    assert len(records) == 2
    first_record = next(
        record for record in records if record["intent_id"] == held_intents[0].intent_id
    )
    _assert_audit_matches_public(
        first_record, _expected("fail_open", service._settings.opa.policy_id)
    )
    second_record = next(record for record in records if record["intent_id"] == second.decision_id)
    _assert_audit_matches_public(second_record, _expected("deny", service._settings.opa.policy_id))


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["allow", "fail_open", "disabled"])
async def test_only_an_evaluated_allow_satisfies_the_real_fast_path_gate(
    tmp_path, monkeypatch, case
):
    service, reviewed = _service(tmp_path, case)
    service._settings.system_one.fast_path.enabled = True
    vector = AttestationVector(
        model_version="synthetic-test-model",
        catalog_version="test-catalog",
        attestations=[
            Attestation(
                question_id="read_only_operation",
                category="risk",
                qtype="noul",
                value=0.99,
                confidence=0.98,
                tier="triage",
                polarity="safe",
            ),
            Attestation(
                question_id="risk_level",
                category="risk",
                qtype="choice",
                value="low",
                confidence=0.99,
                tier="risk",
                detail={"confidence_source": "reported"},
            ),
        ],
    )
    service._system_one_client = SimpleNamespace(evaluate=AsyncMock(return_value=vector))
    identity = AgentIdentity(
        agent_id="agent-1",
        display_name="Test caller",
        permissions={"shell:read", "shell:write", "file:read"},
        councils={service.council_id},
    )
    monkeypatch.setattr(
        service, "_resolve_pre_intent_agent", AsyncMock(return_value=(identity, None))
    )
    result = await service.authorize(_request("authorize"))
    assert result.status == "approved", result.error
    assert len(reviewed) == (0 if case == "allow" else 1)
    assert result.opa_evaluation.model_dump() == _expected(case, service._settings.opa.policy_id)
    (record,) = _reviews(service)
    _assert_audit_matches_public(record, result.opa_evaluation.model_dump())
    fast_path = record["attestation"]["fast_path"]
    assert fast_path["approved"] is (case == "allow")
    if case != "allow":
        assert "OPA did not run and allow" in fast_path["failed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["authorize", "propose_intent"])
async def test_incomplete_member_review_retains_completed_opa_state(tmp_path, api):
    async def unavailable_member(intent):
        raise RuntimeError("Synthetic member unavailable")

    service, reviewed = _service(tmp_path, "allow", evaluator=unavailable_member)
    result = await getattr(service, api)(_request(api))
    assert len(reviewed) == 1
    assert result.opa_evaluation.model_dump() == _expected("allow", service._settings.opa.policy_id)
    if api == "authorize":
        assert result.status == "error"
        assert result.writ is None
    else:
        assert result.success is False
        assert result.state == "failed"
    (record,) = _reviews(service)
    _assert_audit_matches_public(record, result.opa_evaluation.model_dump())
