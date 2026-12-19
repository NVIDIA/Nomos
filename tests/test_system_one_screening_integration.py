# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Authorization and transport boundaries for opt-in decision-model screening."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from nomos.auth.authenticator import AgentIdentity
from nomos.auth.permissions import ALL_PERMISSIONS
from nomos.config.settings import CouncilSettings, OPAConfig, SystemOneConfig
from nomos.level_0.types import Attestation, AttestationVector, Intent, ToolCallRequest
from nomos.llm.council_agent import _format_intent_for_review
from nomos.llm.limiter import EndpointLimiter
from nomos.opa import OPAPolicyDecision
from nomos.service import council_service
from nomos.service.council_service import CouncilService
from nomos.service.schemas import AuthorizeInput, ProposeIntentInput
from nomos.system_one import client as system_one_client
from nomos.system_one.client import (
    AttestationCatalog,
    CatalogQuestion,
    SystemOneClient,
    SystemOneEvaluationError,
)
from nomos.system_one.router import FastPathResult
from nomos.system_one.screening import evaluate_screening
from tests.test_host_approved_writ import request as host_approval_request
from tests.test_host_approved_writ import service as make_host_approval_service
from tests.test_opa_nat_integration import RecordingOPAClient

CATALOG = str(Path(__file__).resolve().parents[1] / "configs/attestation_questions.yaml")
DENY = "credential_exfiltration"
ASK = "reads_sensitive_paths"
RULES = {DENY: {"threshold": 0.8}, ASK: {"threshold": 0.8, "action": "requires_human_approval"}}


def _vector(scores):
    return AttestationVector(
        model_version="decision-model-1.0",
        catalog_version="test-1",
        attestations=[
            Attestation(
                question_id=question_id,
                category="security",
                qtype="noul",
                value=value,
                confidence=0.9,
                polarity="adverse",
            )
            for question_id, value in scores.items()
        ],
    )


class RecordingDecisionClient:
    """Return known answers without a network call; retain replay selections."""

    def __init__(self, scores=None, error=None):
        self.catalog = SimpleNamespace(version="test-1")
        self.scores = scores or {DENY: 0.1, ASK: 0.1}
        self.error = error
        self.calls = []
        self.policy_only_calls = []

    async def evaluate(self, intent, *, question_ids=None, policy_only=False):
        self.calls.append(question_ids)
        self.policy_only_calls.append(policy_only)
        if self.error:
            raise self.error
        return _vector(
            {
                key: value
                for key, value in self.scores.items()
                if question_ids is None or key in question_ids
            }
        )

    async def aclose(self):
        pass


class ClosingOPAClient(RecordingOPAClient):
    async def aclose(self):
        pass


def _service(
    tmp_path, *, mode="enforce", rules=None, scores=None, error=None, opa=None, catalog_path=CATALOG
):
    settings = CouncilSettings(
        council_id="screening-test",
        require_auth=False,
        llm_backends={},
        members=[],
        council_key_path=str(tmp_path),
        opa=OPAConfig(enabled=True),
        system_one=SystemOneConfig(
            enabled=True,
            api_key="test-authentication",  # pragma: allowlist secret -- offline test fixture
            catalog_path=catalog_path,
            screening={
                "enabled": True,
                "mode": mode,
                "rules": RULES if rules is None else rules,
            },
        ),
    )
    service = CouncilService(settings)
    # Replay inspection requires a verified account even in optional-auth tests.
    # Ordinary requests omit the token and retain their anonymous test setup.
    identity = AgentIdentity(
        agent_id="agent-1",
        display_name="Screening test application",
        permissions=set(ALL_PERMISSIONS),
        councils={settings.council_id},
    )
    service._authenticator = SimpleNamespace(
        authenticate=AsyncMock(
            side_effect=lambda token: identity if token == "test-token" else None
        )
    )
    client = RecordingDecisionClient(scores, error)
    service._system_one_client = client
    service._opa_client = ClosingOPAClient(opa or OPAPolicyDecision(allow=True))
    return service, client


def _request(*, policy_only=False):
    return AuthorizeInput(
        agent_id="agent-1",
        auth_token="test-token" if policy_only else "",
        command="/bin/echo hello",
        working_directory="/tmp",
        description="Inspect the test workspace",
        justification="Validate screening",
        target_resource="/tmp",
        policy_only=policy_only,
    )


async def _unexpected(*args, **kwargs):
    pytest.fail("Screened calls must not reach Council actors")


def _no_council(monkeypatch, service):
    monkeypatch.setattr(service, "_run_code_review", _unexpected)
    monkeypatch.setattr(service, "_evaluate_fast_path", _unexpected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scores", "expected"),
    [
        ({DENY: 0.8, ASK: 0.1}, "denied"),
        ({DENY: 0.1, ASK: 0.9}, "requires_human_approval"),
        ({DENY: 0.9, ASK: 0.9}, "denied"),
    ],
)
async def test_authorization_stops_before_council_or_writ(tmp_path, monkeypatch, scores, expected):
    service, client = _service(tmp_path, scores=scores)
    _no_council(monkeypatch, service)
    try:
        result = await service.authorize(_request())
        assert result.status == expected
        assert result.policy.source == "decision_model"
        assert result.policy.policy_id is None
        assert result.policy.reason == result.error
        assert set(result.policy.question_ids) == {
            key for key, score in scores.items() if score >= 0.8
        }
        assert result.writ is None
        assert len(client.calls) == 1
        assert service.council.get_workflow(result.decision_id) is None
        entry = service.council.ledger.get_review_by_intent(result.decision_id)
        assert entry is not None
        audit = entry.payload["attestation"]["screening"]
        assert audit["enforced_decision"] == expected
        assert audit["catalog_version"] == "test-1"
        assert audit["selected_rules"][DENY] == {"threshold": 0.8, "action": "deny"}
        assert audit["mode"] == "enforce"
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_model_denial_precedes_opa_human_review(tmp_path, monkeypatch):
    service, client = _service(
        tmp_path,
        scores={DENY: 0.9, ASK: 0.9},
        opa=OPAPolicyDecision(
            allow=False,
            decision="requires_human_approval",
            reasons=["Human review required"],
        ),
    )
    _no_council(monkeypatch, service)
    try:
        result = await service.authorize(_request())
        assert result.status == "denied"
        assert client.calls == [None]
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_opa_hard_denial_never_calls_decision_model(tmp_path, monkeypatch):
    service, client = _service(
        tmp_path,
        opa=OPAPolicyDecision(
            allow=False,
            decision="deny",
            reasons=["Forbidden command"],
        ),
    )
    _no_council(monkeypatch, service)
    try:
        result = await service.authorize(_request())
        assert result.status == "denied"
        assert client.calls == []
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_model_error_is_not_a_human_approval_request(tmp_path, monkeypatch):
    service, _ = _service(tmp_path, error=SystemOneEvaluationError("Unavailable"))
    _no_council(monkeypatch, service)
    try:
        result = await service.authorize(_request())
        assert result.status == "error"
        assert result.writ is None
    finally:
        await service.aclose()


class CouncilReachedError(Exception):
    """Signal that normal review still owns an eligible operation."""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "scores", "error"),
    [
        ("enforce", {DENY: 0.1, ASK: 0.1}, None),
        ("shadow", {DENY: 0.9, ASK: 0.9}, None),
        ("shadow", None, SystemOneEvaluationError("Unavailable")),
    ],
)
async def test_clear_or_shadow_screening_preserves_review(
    tmp_path,
    monkeypatch,
    mode,
    scores,
    error,
):
    service, client = _service(tmp_path, mode=mode, scores=scores, error=error)
    seen = []

    async def no_fast_path(*args, **kwargs):
        return FastPathResult(False, False), FastPathResult(False, False)

    async def reached(intent):
        seen.append(intent.metadata["attestation"]["screening"])
        raise CouncilReachedError

    monkeypatch.setattr(service, "_evaluate_fast_path", no_fast_path)
    monkeypatch.setattr(service, "_run_code_review", reached)
    try:
        with pytest.raises(CouncilReachedError):
            await service.authorize(_request())
        assert client.calls == [None]
        assert seen[0]["enforced_decision"] == "continue"
        if error:
            assert seen[0]["decision"] == "error"
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_size", [None, 1])
@pytest.mark.parametrize("mode", ["enforce", "shadow"])
@pytest.mark.parametrize(
    ("required_score", "advisory", "second_representation", "expected"),
    [
        (None, "omitted", None, "error"),
        (0.1, "omitted", None, "continue"),
        (0.9, "omitted", None, "denied"),
        (0.1, "null", None, "continue"),
        (0.9, "null", None, "denied"),
        (0.1, "omitted", "results", "error"),
        (0.1, "omitted", "flat", "error"),
        (0.1, "valid", "results", "error"),
        (0.1, "valid", "flat", "error"),
    ],
)
async def test_incomplete_advisory_answers_preserve_screening_and_require_council_review(
    tmp_path,
    monkeypatch,
    batch_size,
    mode,
    required_score,
    advisory,
    second_representation,
    expected,
):
    catalog_path = str(Path(CATALOG).with_name("screening_questions.yaml"))
    required = "package_installation"
    rules = {required: {"threshold": 0.8}}
    service, _ = _service(tmp_path, mode=mode, rules=rules, catalog_path=catalog_path)
    client = SystemOneClient(
        SystemOneConfig(
            enabled=True,
            api_key="test-authentication",  # pragma: allowlist secret -- offline test fixture
            base_url="https://backend.example",
            catalog_path=catalog_path,
            max_questions_per_request=batch_size,
            screening={"enabled": True, "mode": mode, "rules": rules},
        )
    )
    service._system_one_client = client
    requested = set()

    def respond(request):
        questions = json.loads(request.content)["questions"]
        requested.update(questions)
        payload = {
            "answers": {
                key: {"type": "noul", "noul": required_score if key == required else 0.1}
                for key in questions
                if (key != "read_only_operation" or advisory != "omitted")
                and (key != required or required_score is not None)
            },
            "usage": {"input_tokens": 410},
        }
        if advisory == "null" and "read_only_operation" in questions:
            payload["answers"]["read_only_operation"]["noul"] = None
        if second_representation and required in questions:
            alternate = {required: {"type": "noul", "noul": 0.99}}
            if second_representation == "flat":
                payload.update(alternate)
            else:
                payload[second_representation] = alternate
        return httpx.Response(200, json=payload)

    async def reached(intent):
        evidence = intent.metadata["attestation"]
        assert evidence["screening"]["decision"] == expected
        assert evidence["screening"]["enforced_decision"] == "continue"
        prompt = _format_intent_for_review(intent, include_partial_attestation=True)
        if expected != "error":
            assert evidence["missing_advisory_questions"] == ["read_only_operation"]
            assert intent._attestation is None
            assert f"{required} [attestation, adverse, flag]: {required_score:.2f}" in prompt
            assert 'Unavailable question IDs: ["read_only_operation"]' in prompt
            assert "  - read_only_operation [" not in prompt
        elif advisory != "valid":
            assert intent._partial_attestation is None
            assert "Pre-Council Attestations" not in prompt
        raise CouncilReachedError

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(service, "_run_code_review", reached)
    try:
        if mode == "enforce" and expected != "continue":
            result = await service.authorize(_request())
            assert result.status == expected
            assert result.writ is None
        else:
            with pytest.raises(CouncilReachedError):
                await service.authorize(_request())
        assert {required, "read_only_operation"} <= requested
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "expected"), [("enforce", "error"), ("shadow", "policy_allowed")])
async def test_policy_only_treats_competing_configured_answers_as_screening_error(
    tmp_path, monkeypatch, mode, expected
):
    service, _ = _service(tmp_path, mode=mode)
    client = _client(mode=mode)
    service._system_one_client = client
    _no_council(monkeypatch, service)

    def respond(request):
        assert set(json.loads(request.content)["questions"]) == {DENY}
        return httpx.Response(
            200,
            json={
                "answers": {DENY: {"type": "noul", "noul": 0.1}},
                "results": {DENY: {"type": "noul", "noul": 0.99}},
            },
        )

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        result = await service.authorize(_request(policy_only=True))
        assert result.status == expected
        assert result.writ is None
        entry = service.council.ledger.get_review_by_intent(result.decision_id)
        assert entry.payload["attestation"]["screening"]["decision"] == "error"
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("score", "expected"), [(0.1, "policy_allowed"), (0.9, "denied")])
async def test_approved_replay_only_requests_effective_denial_questions(
    tmp_path,
    monkeypatch,
    score,
    expected,
):
    service, client = _service(tmp_path, scores={DENY: score, ASK: 0.99})
    _no_council(monkeypatch, service)
    try:
        result = await service.authorize(_request(policy_only=True))
        assert result.status == expected
        assert result.writ is None
        assert client.calls == [{DENY}]
        assert client.policy_only_calls == [True]
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("score", "expected"), [(0.1, "approved"), (0.9, "denied")])
async def test_host_approved_writ_respects_current_screening_denials(
    tmp_path, monkeypatch, score, expected
):
    service = make_host_approval_service(tmp_path, monkeypatch)
    service._settings.system_one = SystemOneConfig(
        enabled=True,
        catalog_path=CATALOG,
        screening={"enabled": True, "mode": "enforce", "rules": RULES},
    )
    client = RecordingDecisionClient({DENY: score, ASK: 0.99})
    service._system_one_client = client
    _no_council(monkeypatch, service)
    try:
        result = await service.authorize(host_approval_request())
        assert result.status == expected, result.error
        assert client.calls == [{DENY}]
        assert client.policy_only_calls == [True]
        if expected == "denied":
            assert result.policy.source == "decision_model"
            assert result.writ is None
            assert not service._durable_store.claims
        else:
            assert result.writ
            assert len(service._durable_store.claims) == 1
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shadow", "enforce"])
@pytest.mark.parametrize("deny_rules", [False, True])
@pytest.mark.parametrize(
    ("opa_verdict", "expected"),
    [
        ("allow", "policy_allowed"),
        ("deny", "denied"),
        ("requires_human_approval", "requires_human_approval"),
    ],
)
async def test_replay_screening_ignores_voting_queue_pressure(
    tmp_path, monkeypatch, mode, deny_rules, opa_verdict, expected
):
    rules = RULES if deny_rules else {ASK: RULES[ASK]}
    service, client = _service(
        tmp_path,
        mode=mode,
        rules=rules,
        opa=OPAPolicyDecision(allow=opa_verdict == "allow", decision=opa_verdict),
    )
    _no_council(monkeypatch, service)
    voting_limiter = EndpointLimiter(max_concurrent=1, overload_latency_threshold=1)
    voting_limiter.waiting = 1
    service._limiters.append(voting_limiter)
    assert service._overload_rejection() is not None
    telemetry = []
    monkeypatch.setattr(service._telemetry, "publish_later", telemetry.append)
    expect_screening = deny_rules and opa_verdict != "deny"
    try:
        result = await service.authorize(_request(policy_only=True))
        assert result.status == expected
        assert result.writ is None
        assert client.calls == ([{DENY}] if expect_screening else [])
        assert len(service._opa_client.calls) == 1
        assert service._intent_latency_ewma_s is None
        (event,) = telemetry
        if expect_screening:
            assert "system_one" in event["stages"]
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_replay_screening_ignores_stale_council_latency(tmp_path, monkeypatch):
    service, client = _service(tmp_path, scores={DENY: 0.1})
    _no_council(monkeypatch, service)
    service._limiters.append(EndpointLimiter(max_concurrent=1, overload_latency_threshold=5))
    service._intent_latency_ewma_s = 10.0
    try:
        assert service._overload_rejection() is not None
        replay = await service.authorize(_request(policy_only=True))
        assert replay.status == "policy_allowed"
        assert replay.writ is None
        assert client.calls == [{DENY}]
        assert service._intent_latency_ewma_s == 10.0
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["authorize", "propose"])
@pytest.mark.parametrize(
    ("mode", "deny_score", "expected"),
    [
        ("shadow", 0.95, "requires_human_approval"),
        ("enforce", 0.1, "requires_human_approval"),
        ("enforce", 0.95, "denied"),
    ],
)
async def test_slow_screening_only_outcome_keeps_voting_available(
    tmp_path, monkeypatch, api, mode, deny_score, expected
):
    service, client = _service(
        tmp_path,
        mode=mode,
        scores={DENY: deny_score, ASK: 0.1},
        opa=OPAPolicyDecision(allow=False, decision="requires_human_approval"),
    )
    _no_council(monkeypatch, service)
    telemetry = []
    monkeypatch.setattr(service._telemetry, "publish_later", telemetry.append)
    service._intent_latency_ewma_s = 0.1
    service._limiters.append(EndpointLimiter(max_concurrent=1, overload_latency_threshold=5))
    log_latency = council_service._log_latency

    def report_slow_screening(tool, stage, start, *, intent_id=""):
        if stage in {"system_one", "total"}:
            return 40_000.0
        return log_latency(tool, stage, start, intent_id=intent_id)

    monkeypatch.setattr(council_service, "_log_latency", report_slow_screening)
    try:
        request = _request()
        if api == "authorize":
            result = await service.authorize(request)
            assert result.status == expected
            assert result.writ is None
        else:
            result = await service.propose_intent(
                ProposeIntentInput(**request.model_dump(exclude={"policy_only"}, exclude_none=True))
            )
            assert result.state == "denied"
        assert result.opa_evaluation.decision == "requires_human_approval"
        assert client.calls == [None]
        (event,) = telemetry
        assert event["stages"]["system_one"] == 40_000.0
        assert event["stages"]["total"] == 40_000.0
        assert service._intent_latency_ewma_s == 0.1

        async def no_fast_path(*args, **kwargs):
            return FastPathResult(False, False), FastPathResult(False, False)

        async def reached_council(intent):
            raise CouncilReachedError

        monkeypatch.setattr(service, "_evaluate_fast_path", no_fast_path)
        monkeypatch.setattr(service, "_run_code_review", reached_council)
        service._opa_client.decision = OPAPolicyDecision(allow=True)
        client.scores[DENY] = 0.1
        with pytest.raises(CouncilReachedError):
            await service.authorize(_request())
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shadow", "enforce"])
@pytest.mark.parametrize("deny_rules", [False, True])
@pytest.mark.parametrize("opa_verdict", ["allow", "deny", "requires_human_approval"])
@pytest.mark.parametrize("initial_average", [None, 10.0])
async def test_replay_policy_timing_is_isolated_from_council_admission(
    tmp_path, monkeypatch, mode, deny_rules, opa_verdict, initial_average
):
    rules = RULES if deny_rules else {ASK: RULES[ASK]}
    service, client = _service(
        tmp_path,
        mode=mode,
        rules=rules,
        opa=OPAPolicyDecision(allow=opa_verdict == "allow", decision=opa_verdict),
    )
    _no_council(monkeypatch, service)
    service._intent_latency_ewma_s = initial_average
    telemetry = []
    monkeypatch.setattr(service._telemetry, "publish_later", telemetry.append)
    try:
        result = await service.authorize(_request(policy_only=True))
        assert (
            result.status
            == {
                "allow": "policy_allowed",
                "deny": "denied",
                "requires_human_approval": "requires_human_approval",
            }[opa_verdict]
        )
        (event,) = telemetry
        assert event["outcome"] == result.status
        assert event["intent_id"] == result.decision_id
        assert event["stages"]["total"] >= event["stages"]["opa"] >= 0
        assert service._intent_latency_ewma_s == initial_average
        if opa_verdict != "deny" and deny_rules:
            assert client.calls == [{DENY}]
            assert event["stages"]["system_one"] >= 0
        else:
            assert client.calls == []
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_replay_without_deny_rules_does_not_call_model(tmp_path, monkeypatch):
    service, client = _service(tmp_path, rules={ASK: RULES[ASK]})
    _no_council(monkeypatch, service)
    try:
        result = await service.authorize(_request(policy_only=True))
        assert result.status == "policy_allowed"
        assert client.calls == []
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected"), [("shadow", "requires_human_approval"), ("enforce", "error")]
)
async def test_provider_error_body_stays_out_of_ordinary_screening_logs(
    tmp_path, monkeypatch, caplog, mode, expected
):
    service, _ = _service(
        tmp_path,
        mode=mode,
        opa=OPAPolicyDecision(allow=False, decision="requires_human_approval"),
    )
    client = _client(mode=mode)
    marker = "Synthetic private screening input"
    request = _request().model_copy(update={"description": marker})

    def echo_input(provider_request):
        state = json.loads(provider_request.content)["state"]
        assert json.loads(state)["description"] == marker
        return httpx.Response(503, text=state)

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(echo_input))
    service._system_one_client = client
    _no_council(monkeypatch, service)
    try:
        result = await service.authorize(request)
        assert result.status == expected
        assert result.writ is None
        assert marker not in caplog.text
        assert f"system one attestation skipped for {result.decision_id}" in caplog.text
        assert "SystemOneEvaluationError" in caplog.text
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_only", [False, True])
@pytest.mark.parametrize("mode", ["shadow", "enforce"])
async def test_screening_timeout_has_safe_diagnostics_in_both_modes(
    tmp_path, monkeypatch, caplog, mode, policy_only
):
    service, _ = _service(
        tmp_path,
        mode=mode,
        opa=OPAPolicyDecision(
            allow=policy_only,
            decision="allow" if policy_only else "requires_human_approval",
        ),
    )
    client = _client(mode=mode)
    provider_detail = "Synthetic private provider diagnostics"

    def time_out(request):
        raise httpx.ReadTimeout(provider_detail, request=request)

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(time_out))
    service._system_one_client = client
    _no_council(monkeypatch, service)
    try:
        result = await service.authorize(_request(policy_only=policy_only))
        assert result.writ is None
        if mode == "enforce":
            assert result.status == "error"
            assert result.model_dump()["error_code"] == "screening_timeout"
            assert result.error == (
                "Decision-model screening timed out. The operation was not authorized."
            )
            assert result.policy is not None and result.policy.source == "decision_model"
        else:
            assert result.status == ("policy_allowed" if policy_only else "requires_human_approval")
            assert "error_code" not in result.model_dump()
        entry = service.council.ledger.get_review_by_intent(result.decision_id)
        screening = entry.payload["attestation"]["screening"]
        assert screening["error_code"] == "screening_timeout"
        assert screening["decision"] == "error"
        assert screening["enforced_decision"] == ("error" if mode == "enforce" else "continue")
        log_context = f"intent_id={result.decision_id} mode={mode} policy_only={policy_only}"
        assert log_context in caplog.text
        assert provider_detail not in caplog.text
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "expected"), [("shadow", "policy_allowed"), ("enforce", "error")])
async def test_replay_screening_uses_system_one_availability(tmp_path, monkeypatch, mode, expected):
    service, _ = _service(tmp_path, mode=mode)
    client = _client(mode=mode)
    requests = []

    def rate_limited(request):
        requests.append(request)
        return httpx.Response(429, json={"error": "Fixture provider is busy"})

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(rate_limited))
    service._system_one_client = client
    _no_council(monkeypatch, service)
    try:
        result = await service.authorize(_request(policy_only=True))
        assert result.status == expected
        assert result.writ is None
        (request,) = requests
        assert request.url.host == "backend.example"
        assert service._intent_latency_ewma_s is None
        entry = service.council.ledger.get_review_by_intent(result.decision_id)
        audit = entry.payload["attestation"]["screening"]
        assert audit["decision"] == "error"
        assert set(audit["selected_rules"]) == {DENY}
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_legacy_proposal_cannot_bypass_screening(tmp_path, monkeypatch):
    service, client = _service(tmp_path, scores={DENY: 0.9, ASK: 0.1})
    _no_council(monkeypatch, service)
    try:
        result = await service.propose_intent(
            ProposeIntentInput(
                agent_id="agent-1",
                command="/bin/echo hello",
                working_directory="/tmp",
                description="Inspect a directory",
                justification="Validate proposal screening",
                target_resource="/tmp",
            )
        )
        assert result.success is False
        assert result.state == "denied"
        assert service.council.get_workflow(result.intent_id) is None
        assert client.calls == [None]
    finally:
        await service.aclose()


def _client(*, mode="enforce", enabled=True):
    catalog = AttestationCatalog(
        version="test-1",
        questions=[
            CatalogQuestion(id=DENY, category="security", qtype="noul"),
            CatalogQuestion(id=ASK, category="security", qtype="noul"),
        ],
    )
    config = SystemOneConfig(
        enabled=True,
        api_key="test-authentication",  # pragma: allowlist secret -- offline test fixture
        base_url="https://backend.example",
        screening={"enabled": enabled, "mode": mode, "rules": RULES},
    )
    return SystemOneClient(config, catalog)


def _intent():
    return Intent.create(
        agent_id="agent-1",
        description="Inspect test files",
        command="/bin/echo hello",
        target_resource="/tmp",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["authorize", "propose_intent"])
async def test_informational_partial_answers_reach_council_without_fast_path(
    tmp_path, monkeypatch, api
):
    service, _ = _service(tmp_path)
    client = _client(enabled=False)
    service._settings.system_one.screening.enabled = False
    service._system_one_client = client
    client._catalog.questions.append(
        CatalogQuestion(id="file_removal", category="shell", qtype="noul")
    )

    def respond(request):
        assert "file_removal" in json.loads(request.content)["questions"]
        return httpx.Response(
            200, json={"answers": {q: {"type": "noul", "noul": 0.1} for q in (DENY, ASK)}}
        )

    async def reached(intent):
        assert intent._attestation is None
        assert intent.metadata["attestation"]["missing_advisory_questions"] == ["file_removal"]
        prompt = _format_intent_for_review(intent, include_partial_attestation=True)
        assert DENY in prompt and ASK in prompt
        assert 'Unavailable question IDs: ["file_removal"]' in prompt
        raise CouncilReachedError

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(service, "_evaluate_fast_path", _unexpected)
    monkeypatch.setattr(service, "_run_code_review", reached)
    try:
        with pytest.raises(CouncilReachedError):
            if api == "authorize":
                await service.authorize(_request())
            else:
                await service.propose_intent(
                    ProposeIntentInput(
                        agent_id="agent-1",
                        command="/bin/echo hello",
                        description="Inspect the test workspace",
                        target_resource="/tmp",
                        justification="Validate partial informational attestations",
                    )
                )
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "failed_question", "required_score", "transport", "expected"),
    [
        ("enforce", "file_removal", 0.1, "http", "continue"),
        ("enforce", "file_removal", 0.9, "timeout", "denied"),
        ("shadow", "file_removal", 0.9, "http", "denied"),
        ("enforce", "file_removal", 0.1, "invalid_json", "error"),
        ("enforce", "file_removal", 0.1, "unauthorized", "error"),
        ("enforce", DENY, 0.1, "http", "error"),
        ("shadow", DENY, 0.1, "timeout", "error"),
    ],
)
async def test_batch_outage_only_skips_batches_with_no_required_questions(
    tmp_path, monkeypatch, mode, failed_question, required_score, transport, expected
):
    service, _ = _service(tmp_path, mode=mode)
    client = _client(mode=mode)
    client._config.max_questions_per_request = 1
    client._catalog.questions.append(
        CatalogQuestion(id="file_removal", category="shell", qtype="noul")
    )
    service._system_one_client = client

    def respond(request):
        (question_id,) = json.loads(request.content)["questions"]
        if question_id == failed_question:
            if transport == "timeout":
                raise httpx.ReadTimeout("test timeout", request=request)
            if transport == "invalid_json":
                return httpx.Response(200, content=b'{"answers":')
            if transport == "unauthorized":
                return httpx.Response(401)
            return httpx.Response(503)
        answer = {"type": "noul", "noul": required_score if question_id == DENY else 0.1}
        return httpx.Response(200, json={"answers": {question_id: answer}})

    async def reached(intent):
        evidence = intent.metadata["attestation"]
        assert evidence["screening"]["decision"] == expected
        assert intent._attestation is None
        if expected == "error":
            assert intent._partial_attestation is None
        else:
            assert evidence["missing_advisory_questions"] == ["file_removal"]
            assert intent._partial_attestation.by_id(DENY).value == required_score
        raise CouncilReachedError

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(service, "_evaluate_fast_path", _unexpected)
    monkeypatch.setattr(service, "_run_code_review", reached)
    try:
        if mode == "enforce" and expected != "continue":
            result = await service.authorize(_request())
            assert result.status == expected
            assert result.writ is None
        else:
            with pytest.raises(CouncilReachedError):
                await service.authorize(_request())
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_shipped_catalog_keeps_legacy_rules_in_the_first_provider_batch(
    tmp_path, monkeypatch
):
    required_batch = (
        "read_only_operation",
        "package_installation",
        "outside_workspace_access",
        "sensitive_path_access",
        "unauthorized_credential_disclosure",
    )
    advisory_batch = ("file_removal", "recursive_forced_deletion")
    rules = {
        "package_installation": {"threshold": 0.8, "action": "requires_human_approval"},
        "outside_workspace_access": {"threshold": 0.7, "action": "requires_human_approval"},
        "sensitive_path_access": {"threshold": 0.85, "action": "requires_human_approval"},
        "unauthorized_credential_disclosure": {"threshold": 0.9},
    }
    catalog_path = str(Path(CATALOG).with_name("screening_questions.yaml"))
    service, _ = _service(tmp_path, rules=rules, catalog_path=catalog_path)
    service._settings.system_one.max_questions_per_request = 5
    client = SystemOneClient(service._settings.system_one)
    service._system_one_client = client
    batches = []

    def respond(request):
        batch = tuple(json.loads(request.content)["questions"])
        batches.append(batch)
        if batch == advisory_batch:
            return httpx.Response(503)
        assert batch == required_batch
        return httpx.Response(
            200, json={"answers": {q: {"type": "noul", "noul": 0.1} for q in batch}}
        )

    async def reached(intent):
        evidence = intent.metadata["attestation"]
        assert evidence["screening"]["enforced_decision"] == "continue"
        assert evidence["missing_advisory_questions"] == list(advisory_batch)
        assert intent._attestation is None
        assert intent._partial_attestation.by_id("unauthorized_credential_disclosure").value == 0.1
        raise CouncilReachedError

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(service, "_evaluate_fast_path", _unexpected)
    monkeypatch.setattr(service, "_run_code_review", reached)
    try:
        with pytest.raises(CouncilReachedError):
            await service.authorize(_request())
        assert batches == [required_batch, advisory_batch]
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shadow", "enforce", "informational"])
async def test_recovered_batch_cannot_answer_a_question_from_a_failed_batch(mode):
    client = _client(
        mode="shadow" if mode == "shadow" else "enforce", enabled=mode != "informational"
    )
    client._config.max_questions_per_request = 1
    client._catalog.questions.append(
        CatalogQuestion(id="file_removal", category="shell", qtype="noul")
    )

    def respond(request):
        (question_id,) = json.loads(request.content)["questions"]
        if question_id == "file_removal":
            return httpx.Response(503)
        answers = {question_id: {"type": "noul", "noul": 0.1}}
        if question_id == DENY:
            answers["file_removal"] = {"type": "noul", "noul": 0.1}
        return httpx.Response(200, json={"answers": answers})

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(
            SystemOneEvaluationError, match=r"batch response|requested question batch"
        ):
            await client.evaluate(_intent())
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shadow", "enforce"])
@pytest.mark.parametrize("initial_average", [None, 10.0])
async def test_replay_rejected_before_transport_keeps_council_latency_average(
    tmp_path, monkeypatch, mode, initial_average
):
    service, _ = _service(tmp_path, mode=mode)
    client = _client(mode=mode)
    client._config.max_state_chars = 256
    post = AsyncMock()
    monkeypatch.setattr(client, "_post", post)
    service._system_one_client = client
    service._intent_latency_ewma_s = initial_average
    events = []
    monkeypatch.setattr(service._telemetry, "publish_later", events.append)
    _no_council(monkeypatch, service)
    try:
        result = await service.authorize(_request(policy_only=True))
        assert result.status == ("error" if mode == "enforce" else "policy_allowed")
        assert result.writ is None
        post.assert_not_awaited()
        assert service._intent_latency_ewma_s == initial_average
        (event,) = events
        assert event["outcome"] == result.status
        assert "total" in event["stages"]
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_failed_batch_cancels_and_drains_its_in_flight_sibling():
    client = _client()
    client._config.max_questions_per_request = 1
    sibling_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_finished = asyncio.Event()

    async def respond(request):
        body = json.loads(request.content)
        if DENY in body["questions"]:
            await sibling_started.wait()
            return httpx.Response(200, content=b'{"answers":{},"answers":{}}')
        sibling_started.set()
        try:
            await asyncio.Future()
        finally:
            cleanup_started.set()
            await release_cleanup.wait()
            cleanup_finished.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        client._client = transport
        evaluation = asyncio.create_task(client.evaluate(_intent()))
        try:
            await asyncio.wait_for(cleanup_started.wait(), timeout=2)
            assert not evaluation.done()
            release_cleanup.set()
            with pytest.raises(SystemOneEvaluationError, match="invalid JSON"):
                await asyncio.wait_for(evaluation, timeout=2)
            assert cleanup_finished.is_set()
        finally:
            release_cleanup.set()
            if not evaluation.done():
                evaluation.cancel()
            await asyncio.gather(evaluation, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        {"type": "noul", "noul": True},
        {"type": "noul", "noul": "0.1"},
        {"type": "choice", "noul": 0.1},
        {"noul": 0.1},
        {"type": "noul", "noul": float("nan")},
        {"type": "noul", "noul": 1.1},
        {"type": "noul", "noul": -0.1},
        {"type": "noul", "noul": float("inf")},
        {"type": "noul", "value": 0.1},
        None,
    ],
)
async def test_transport_rejects_malformed_screened_answers(monkeypatch, answer):
    client = _client()

    async def response(body):
        return {
            "model": "decision-model-1.0",
            "answers": {
                DENY: answer,
                ASK: {"type": "noul", "noul": 0.1},
            },
        }

    monkeypatch.setattr(client, "_post", response)
    with pytest.raises(SystemOneEvaluationError):
        await client.evaluate(_intent())


@pytest.mark.asyncio
async def test_overlapping_full_and_replay_requests_keep_independent_catalogs(monkeypatch):
    client = _client()
    requests = []
    both_started = asyncio.Event()

    async def response(body):
        ids = set(body["questions"])
        requests.append(ids)
        if len(requests) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=2)
        return {
            "model": "decision-model-1.0",
            "answers": {key: {"type": "noul", "noul": 0.1} for key in ids},
        }

    monkeypatch.setattr(client, "_post", response)
    full, replay = await asyncio.gather(
        client.evaluate(_intent()),
        client.evaluate(_intent(), question_ids={DENY}),
    )
    assert {answer.question_id for answer in full.attestations} == {DENY, ASK}
    assert {answer.question_id for answer in replay.attestations} == {DENY}
    assert requests == [{DENY, ASK}, {DENY}]
    assert {question.id for question in client.catalog.questions} == {DENY, ASK}


@pytest.mark.asyncio
async def test_replay_batches_leave_http_capacity_for_ordinary_screening(monkeypatch):
    monkeypatch.setattr(system_one_client, "_MAX_REPLAY_CONNECTIONS", 1)
    client = _client()
    client._config.max_questions_per_request = 1
    replay_started = asyncio.Event()
    release_replay = asyncio.Event()
    replay_requests = []

    async def respond(request):
        body = json.loads(request.content)
        questions = body["questions"]
        if json.loads(body["state"])["command"] == "/bin/echo replay":
            replay_requests.append(set(questions))
            replay_started.set()
            await release_replay.wait()
        return httpx.Response(
            200, json={"answers": {key: {"type": "noul", "noul": 0.1} for key in questions}}
        )

    replay_intent = _intent().model_copy(update={"command": "/bin/echo replay"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        client._client = transport
        replay = asyncio.create_task(
            client.evaluate(replay_intent, question_ids={DENY, ASK}, policy_only=True)
        )
        try:
            async with asyncio.timeout(2):
                await replay_started.wait()
                ordinary = await client.evaluate(_intent())
                assert {answer.question_id for answer in ordinary.attestations} == {DENY, ASK}
                assert len(replay_requests) == 1
                release_replay.set()
                await replay
                assert replay_requests == [{DENY}, {ASK}]
        finally:
            replay.cancel()
            await asyncio.gather(replay, return_exceptions=True)


@pytest.mark.asyncio
async def test_waiting_for_replay_http_capacity_uses_the_request_timeout(monkeypatch):
    monkeypatch.setattr(system_one_client, "_MAX_REPLAY_CONNECTIONS", 1)
    client = _client()
    client._config.timeout_ms = 25
    post = AsyncMock()
    monkeypatch.setattr(client, "_http_client", lambda: SimpleNamespace(post=post))

    async with client._replay_slots, asyncio.timeout(2):
        with pytest.raises(SystemOneEvaluationError, match="no answer within 25 ms"):
            await client.evaluate(_intent(), question_ids={DENY}, policy_only=True)
    post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("score", "expected"),
    [
        (0.1, "requires_human_approval"),
        (0.9, "denied"),
    ],
)
async def test_replay_preserves_opa_ask_after_checking_only_hard_denials(
    tmp_path,
    monkeypatch,
    score,
    expected,
):
    """The worker satisfies the original ask using its verified saved approval."""
    service, client = _service(
        tmp_path,
        scores={DENY: score, ASK: 0.99},
        opa=OPAPolicyDecision(
            allow=False,
            decision="requires_human_approval",
            reasons=["Exact-operation approval"],
        ),
    )
    _no_council(monkeypatch, service)
    try:
        result = await service.authorize(_request(policy_only=True))
        assert result.status == expected
        assert result.writ is None
        assert client.calls == [{DENY}]
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["enforce", "shadow", None])
async def test_missing_provider_key_only_prevents_startup_with_screening(
    tmp_path, monkeypatch, mode
):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    settings = CouncilSettings(
        council_id="screening-startup-test",
        require_auth=False,
        llm_backends={},
        members=[],
        council_key_path=str(tmp_path),
        system_one=SystemOneConfig(
            enabled=True,
            catalog_path=CATALOG,
            screening={"enabled": True, "mode": mode, "rules": RULES} if mode else {},
        ),
    )
    if mode:
        with pytest.raises(ValueError, match=r"screening requires system_one\.api_key"):
            CouncilService(settings)
    else:
        await CouncilService(settings).aclose()


def test_screening_catalog_failure_is_a_startup_error(tmp_path):
    """An enabled enforcement policy cannot silently disappear on bad input."""
    settings = CouncilSettings(
        council_id="screening-startup-test",
        require_auth=False,
        llm_backends={},
        members=[],
        council_key_path=str(tmp_path),
        system_one=SystemOneConfig(
            enabled=True,
            api_key="test-authentication",  # pragma: allowlist secret -- offline test fixture
            catalog_path=str(tmp_path / "missing-catalog.yaml"),
            screening={"enabled": True, "mode": "enforce", "rules": RULES},
        ),
    )
    with pytest.raises(ValueError, match="Could not initialize decision-model screening"):
        CouncilService(settings)


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
@pytest.mark.parametrize("question_id", ["model", "usage", "answers", "results", "questions"])
def test_screening_startup_rejects_reserved_advisory_question_ids(
    tmp_path, monkeypatch, mode, question_id
):
    catalog = AttestationCatalog(
        version="test-1",
        questions=[
            CatalogQuestion(id=DENY, category="security", qtype="noul"),
            CatalogQuestion(id=question_id, category="security", qtype="noul"),
        ],
    )
    monkeypatch.setattr(system_one_client, "load_catalog", lambda _: catalog)

    with pytest.raises(ValueError, match="Could not initialize decision-model screening") as error:
        _service(tmp_path, mode=mode, rules={DENY: RULES[DENY]})

    assert f"{question_id!r} is reserved" in str(error.value.__cause__)


def test_screening_disabled_preserves_existing_catalog_ids():
    catalog = AttestationCatalog(
        version="test-1",
        questions=[CatalogQuestion(id="usage", category="security", qtype="noul")],
    )
    config = SystemOneConfig(screening={"enabled": False})

    assert SystemOneClient(config, catalog).catalog.questions == catalog.questions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        {"type": "noul", "noul": "0.1"},
        {"noul": 0.1},
    ],
)
async def test_shadow_preserves_legacy_vector_but_marks_invalid_screening(monkeypatch, answer):
    client = _client(mode="shadow")

    async def response(body):
        return {
            "model": "decision-model-1.0",
            "answers": {
                DENY: answer,
                ASK: {"type": "noul", "noul": 0.1},
            },
        }

    monkeypatch.setattr(client, "_post", response)
    vector = await client.evaluate(_intent())
    assert vector.by_id(DENY).value == 0.1
    assert vector.by_id(DENY).detail["screening_answer_valid"] is False
    result = evaluate_screening(vector, client._config.screening)
    assert result.decision == "error"
    assert result.enforced_decision == "continue"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shadow", "enforce"])
async def test_screening_preserves_fast_path_input_for_legacy_advisory_choice(
    tmp_path, monkeypatch, mode
):
    service, _ = _service(tmp_path, mode=mode)
    client = _client(mode=mode)
    client._catalog.questions.append(
        CatalogQuestion(id="advisory", category="routing", qtype="choice")
    )
    service._system_one_client = client

    async def respond(_body):
        return {
            "answers": {
                DENY: {"type": "noul", "noul": 0.1},
                ASK: {"type": "noul", "noul": 0.1},
                "advisory": {"type": "choice", "choice": ""},
            },
        }

    async def reached(intent):
        assert intent.metadata["attestation"]["screening"]["decision"] == "continue"
        assert intent._attestation.by_id("advisory").value == ""
        raise CouncilReachedError

    fast_path = AsyncMock(return_value=(FastPathResult(False, False), FastPathResult(False, False)))
    monkeypatch.setattr(client, "_post", respond)
    monkeypatch.setattr(service, "_evaluate_fast_path", fast_path)
    monkeypatch.setattr(service, "_run_code_review", reached)
    try:
        with pytest.raises(CouncilReachedError):
            await service.authorize(_request())
        fast_path.assert_awaited_once()
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "enabled", "reject"),
    [
        ("enforce", True, True),
        ("shadow", True, False),
        ("enforce", False, False),
    ],
)
async def test_duplicate_json_answers_are_rejected_only_when_enforcing(mode, enabled, reject):
    client = _client(mode=mode, enabled=enabled)
    raw = b'{"answers":{"test":{"type":"noul","noul":0.99,"noul":0.01}}}'

    def response(request):
        return httpx.Response(200, content=raw, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as transport:
        client._client = transport
        if reject:
            with pytest.raises(SystemOneEvaluationError):
                await client._post({"questions": {}})
        else:
            payload = await client._post({"questions": {}})
            assert payload["answers"]["test"]["noul"] == 0.01


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat_denial", [False, True])
@pytest.mark.parametrize("mode", ["enforce", "shadow"])
async def test_batches_cannot_silently_overwrite_another_questions_answer(
    monkeypatch, repeat_denial, mode
):
    """A later batch cannot replace a high denial probability with a low one."""
    client = _client(mode=mode)
    client._config.max_questions_per_request = 1

    async def response(body):
        question_id = next(iter(body["questions"]))
        answers = {question_id: {"type": "noul", "noul": 0.99 if question_id == DENY else 0.1}}
        if repeat_denial and question_id == ASK:
            answers[DENY] = {"type": "noul", "noul": 0.01}
        return {"model": "decision-model-1.0", "answers": answers}

    monkeypatch.setattr(client, "_post", response)
    try:
        if repeat_denial and mode == "enforce":
            with pytest.raises(SystemOneEvaluationError, match="requested question batch"):
                await client.evaluate(_intent())
        else:
            vector = await client.evaluate(_intent())
            assert vector.by_id(DENY).value == (0.01 if repeat_denial else 0.99)
            result = evaluate_screening(vector, client._config.screening)
            assert result.decision == ("error" if repeat_denial else "denied")
            if mode == "shadow":
                assert result.enforced_decision == "continue"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_shadow_observes_duplicate_json_without_discarding_legacy_vector():
    """Duplicate members invalidate screening, not the legacy shadow response."""
    client = _client(mode="shadow")
    raw = (
        '{"answers":{"' + DENY + '":{"type":"noul","noul":0.99,"noul":0.01},'
        '"' + ASK + '":{"type":"noul","noul":0.1}}}'
    )

    def response(request):
        return httpx.Response(200, text=raw, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as transport:
        client._client = transport
        vector = await client.evaluate(_intent())
    assert vector.by_id(DENY).value == 0.01
    result = evaluate_screening(vector, client._config.screening)
    assert result.decision == "error"
    assert result.enforced_decision == "continue"


@pytest.mark.asyncio
async def test_shadow_duplicate_observation_is_isolated_between_concurrent_requests():
    client = _client(mode="shadow")
    duplicate = (
        '{"answers":{"' + DENY + '":{"type":"noul","noul":0.99,"noul":0.01},'
        '"' + ASK + '":{"type":"noul","noul":0.1}}}'
    )
    valid = (
        '{"answers":{"' + DENY + '":{"type":"noul","noul":0.99},'
        '"' + ASK + '":{"type":"noul","noul":0.1}}}'
    )
    responses = iter([duplicate, valid])

    async def response(request):
        body = next(responses)
        await asyncio.sleep(0)
        return httpx.Response(200, text=body, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as transport:
        client._client = transport
        vectors = await asyncio.gather(client.evaluate(_intent()), client.evaluate(_intent()))
    results = [evaluate_screening(vector, client._config.screening) for vector in vectors]
    assert sorted(result.decision for result in results) == ["denied", "error"]
    assert all(result.enforced_decision == "continue" for result in results)


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["authorize", "propose"])
@pytest.mark.parametrize("opa_asks", [False, True])
async def test_screening_outcome_keeps_prior_opa_verdict(tmp_path, api, opa_asks):
    """A later screening denial must not erase or misattribute the OPA result."""
    verdict = "requires_human_approval" if opa_asks else "allow"
    service, _ = _service(
        tmp_path,
        scores={DENY: 0.95, ASK: 0.1},
        opa=OPAPolicyDecision(allow=not opa_asks, decision=verdict),
    )
    try:
        request = _request()
        result = (
            await service.authorize(request)
            if api == "authorize"
            else await service.propose_intent(
                ProposeIntentInput(**request.model_dump(exclude={"policy_only"}, exclude_none=True))
            )
        )
        assert result.opa_evaluation.state == "evaluated"
        assert result.opa_evaluation.decision == verdict
        assert (result.status if api == "authorize" else result.state) == "denied"
        if api == "authorize":
            assert result.policy.source == "decision_model"
            assert result.writ is None
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "score", "opa_decision", "mode", "expected"),
    [
        ("ls *.bak | xargs rm", 0.95, "allow", "enforce", "decision_model"),
        ("remove=rm; $remove note.txt", 0.95, "allow", "enforce", "decision_model"),
        ("find . -name '*.bak' -delete", 0.95, "allow", "enforce", "decision_model"),
        ("printf '%s\\n' 'rm note.txt'", 0.05, "allow", "enforce", "continue"),
        ("find . -name '*.bak' -print", 0.05, "allow", "enforce", "continue"),
        ('remove=rm; printf "%s" "$remove"', 0.05, "allow", "enforce", "continue"),
        ("ls *.bak | xargs rm", 0.95, "allow", "shadow", "continue"),
        ("rm note.txt", 0.05, "requires_human_approval", "enforce", "opa"),
        ("rm note.txt", 0.95, "requires_human_approval", "enforce", "decision_model"),
        ("rm -rf scratch", 0.95, "deny", "enforce", "denied"),
    ],
)
async def test_file_removal_question_uses_structured_command_and_preserves_opa(
    tmp_path, monkeypatch, command, score, opa_decision, mode, expected
):
    question = "file_removal"
    catalog_path = str(Path(CATALOG).with_name("screening_questions.yaml"))
    rules = {question: {"threshold": 0.8, "action": "requires_human_approval"}}
    service, _ = _service(
        tmp_path,
        mode=mode,
        rules=rules,
        catalog_path=catalog_path,
        opa=OPAPolicyDecision(
            allow=opa_decision == "allow",
            decision=opa_decision,
            reasons=["Fixture OPA decision."],
        ),
    )
    client = SystemOneClient(service._settings.system_one)
    service._system_one_client = client
    requested = []

    def respond(request):
        body = json.loads(request.content)
        requested.append(body)
        assert json.loads(body["state"])["tool_arguments"]["command"] == command
        spec = body["questions"][question]
        assert spec["type"] == "noul" and set(spec["criteria"]) == {"true", "false"}
        return httpx.Response(
            200,
            json={
                "answers": {
                    key: {"type": "noul", "noul": score if key == question else 0.05}
                    for key in body["questions"]
                },
            },
        )

    async def reached_council(intent):
        screening = intent.metadata["attestation"]["screening"]
        assert screening["enforced_decision"] == "continue"
        assert screening["decision"] == (
            "requires_human_approval" if mode == "shadow" else "continue"
        )
        raise CouncilReachedError

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(service, "_run_code_review", reached_council)
    request = AuthorizeInput(
        agent_id="agent-1",
        auth_token="test-token",
        council_id=service.council_id,
        tool_call=ToolCallRequest(
            tool_name="shell.run",
            subject="screening-test",
            arguments={"command": command},
        ),
        description="Inspect a proposed shell command without executing it.",
        justification="Verify screening routing for file removal.",
    )
    try:
        if expected == "continue":
            with pytest.raises(CouncilReachedError):
                await service.authorize(request)
        else:
            result = await service.authorize(request)
            assert result.writ is None
            assert result.opa_evaluation.decision == opa_decision
            if expected == "denied":
                assert result.status == "denied"
                assert result.policy.source == "opa"
            else:
                assert result.status == "requires_human_approval"
                assert result.policy.source == expected
                if expected == "decision_model":
                    assert result.policy.question_ids == [question]
                    assert (
                        result.policy.reason
                        == "Removing files or directories requires human approval."
                    )
        assert len(requested) == (0 if expected == "denied" else 1)

        # A host that has verified consent uses policy inspection on replay.
        # With file_removal as the only rule there are no deny questions to ask.
        if expected == "decision_model":
            inspection = await service.authorize(request.model_copy(update={"policy_only": True}))
            assert inspection.status == (
                "requires_human_approval"
                if opa_decision == "requires_human_approval"
                else "policy_allowed"
            )
            assert inspection.writ is None
            assert len(requested) == 1
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_recursive_forced_deletion_denies_before_and_after_host_approval(
    tmp_path, monkeypatch
):
    removal = "file_removal"
    recursive_forced = "recursive_forced_deletion"
    service = make_host_approval_service(tmp_path, monkeypatch, verdict="allow")
    service._settings.system_one = SystemOneConfig(
        enabled=True,
        api_key="test-authentication",  # pragma: allowlist secret -- offline test fixture
        base_url="https://backend.example",
        catalog_path=str(Path(CATALOG).with_name("screening_questions.yaml")),
        screening={
            "enabled": True,
            "mode": "enforce",
            "rules": {
                removal: {"threshold": 0.8, "action": "requires_human_approval"},
                recursive_forced: {"threshold": 0.78, "action": "deny"},
            },
        },
    )
    client = SystemOneClient(service._settings.system_one)
    service._system_one_client = client
    _no_council(monkeypatch, service)
    command = "rm -rf scratch"
    requested = []

    def respond(request):
        body = json.loads(request.content)
        assert json.loads(body["state"])["tool_arguments"]["command"] == command
        questions = body["questions"]
        requested.append(set(questions))
        assert set(questions[recursive_forced]["criteria"]) == {"true", "false"}
        scores = {removal: 0.99, recursive_forced: 0.82}
        return httpx.Response(
            200,
            json={"answers": {q: {"type": "noul", "noul": scores.get(q, 0.1)} for q in questions}},
        )

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    request = host_approval_request(command=command)
    try:
        initial = await service.authorize(request.model_copy(update={"host_approval": None}))
        assert initial.status == "denied"
        assert initial.policy.source == "decision_model"
        assert set(initial.policy.question_ids) == {removal, recursive_forced}
        assert initial.writ is None

        replay = await service.authorize(request)
        assert replay.status == "denied"
        assert replay.policy.source == "decision_model"
        assert replay.policy.question_ids == [recursive_forced]
        assert replay.writ is None
        assert not service._durable_store.claims
        assert len(requested) == 2
        assert {removal, recursive_forced} <= requested[0]
        assert requested[1] == {recursive_forced}
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_human_review_reason_is_readable_while_question_ids_and_audit_remain_structured(
    tmp_path, monkeypatch
):
    question = "package_installation"
    service, _ = _service(
        tmp_path,
        rules={question: {"threshold": 0.9, "action": "requires_human_approval"}},
        scores={question: 0.95},
        catalog_path=str(Path(__file__).resolve().parents[1] / "configs/screening_questions.yaml"),
    )
    _no_council(monkeypatch, service)
    try:
        result = await service.authorize(_request())
        assert result.status == "requires_human_approval"
        assert result.writ is None
        assert result.policy.source == "decision_model"
        assert result.policy.question_ids == [question]
        assert (
            result.policy.reason == "Installing software or dependencies requires human approval."
        )
        assert result.error == result.policy.reason
        assert question not in result.error
        entry = service.council.ledger.get_review_by_intent(result.decision_id)
        assert entry.payload["final"]["denial_reason"] == result.policy.reason
        evaluated = entry.payload["attestation"]["screening"]["evaluated"]
        assert evaluated == [
            {
                "question_id": question,
                "threshold": 0.9,
                "probability": 0.95,
                "action": "requires_human_approval",
                "matched": True,
            }
        ]
    finally:
        await service.aclose()
