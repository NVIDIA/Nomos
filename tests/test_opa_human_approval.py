# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Explicit human-approval outcomes and authenticated policy-only inspection."""

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from nomos.auth.authenticator import AgentIdentity
from nomos.auth.permissions import ALL_PERMISSIONS
from nomos.config import settings
from nomos.config.settings import OPAConfig
from nomos.level_0.types import ToolCallRequest
from nomos.level_1.ledger.entry import LedgerEntryType
from nomos.level_1.ledger.storage import FileLedgerStorage, InMemoryLedgerStorage
from nomos.llm.limiter import EndpointLimiter
from nomos.opa import (
    OPAEvaluationError,
    OPAPolicyDecision,
    parse_opa_decision,
)
from nomos.opa.shell_parser import ShellParserResult
from nomos.service.schemas import AuthorizeInput
from tests.opa_test_support import RecordingOPAClient, evaluate_shell_policy, make_opa_service


def _authenticated_opa_service(tmp_path, **kwargs):
    """Keep policy tests authenticated without depending on an account store."""
    service = make_opa_service(tmp_path, **kwargs)
    identity = AgentIdentity(
        agent_id="agent-1",
        display_name="Test application",
        permissions=set(ALL_PERMISSIONS),
        councils={service.council_id},
    )
    service._authenticator = SimpleNamespace(authenticate=AsyncMock(return_value=identity))
    return service


def _request(**kwargs):
    return AuthorizeInput(
        agent_id="agent-1",
        auth_token="test-token",
        command="/bin/echo hello",
        working_directory="/tmp",
        **kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("require_auth", [True, False])
@pytest.mark.parametrize("authentication", ["missing_token", "invalid_token", "unavailable"])
async def test_policy_inspection_rejects_unverified_identity_before_opa_and_audit(
    tmp_path, require_auth, authentication
):
    """Optional authentication never permits anonymous policy inspection."""
    service = make_opa_service(tmp_path)
    service._settings.require_auth = require_auth
    if authentication != "unavailable":
        service._authenticator = SimpleNamespace(authenticate=AsyncMock(return_value=None))
    opa = RecordingOPAClient(OPAPolicyDecision(allow=True))
    service._opa_client = opa
    ledger = service.council.ledger
    initial_length = ledger.length()
    request = _request(policy_only=True)
    if authentication == "missing_token":
        request = request.model_copy(update={"auth_token": ""})

    result = await service.authorize(request)

    assert result.status == "error"
    assert "token" in result.error.lower() or "authentication" in result.error.lower()
    if not require_auth:
        assert result.error_code == "authentication_required"
    assert result.writ is None
    assert result.decision_id == ""
    assert opa.calls == []
    assert ledger.length() == initial_length


@pytest.mark.asyncio
@pytest.mark.parametrize("require_auth", [True, False])
async def test_policy_inspection_attributes_opa_and_audit_to_token_identity(tmp_path, require_auth):
    """The verified account wins over a different caller-supplied agent ID."""
    service = _authenticated_opa_service(tmp_path)
    service._settings.require_auth = require_auth
    opa = RecordingOPAClient(OPAPolicyDecision(allow=True))
    service._opa_client = opa
    request = _request(policy_only=True).model_copy(update={"agent_id": "unverified-label"})

    result = await service.authorize(request)

    assert result.status == "policy_allowed", result.error
    assert result.writ is None
    service._authenticator.authenticate.assert_awaited_once_with("test-token")
    assert len(opa.calls) == 1
    assert opa.calls[0]["request"]["authenticated"] is True
    assert opa.calls[0]["agent"]["id"] == "agent-1"
    assert opa.calls[0]["intent"]["agent_id"] == "agent-1"
    ledger = service.council.ledger
    records = [
        entry.payload
        for index in range(ledger.length())
        if (entry := ledger.get(index)).entry_type == LedgerEntryType.INTENT_REVIEW_RECORDED
    ]
    assert len(records) == 1
    assert records[0]["agent_id"] == "agent-1"
    assert records[0]["intent"]["agent_id"] == "agent-1"
    assert records[0]["request_type"] == "policy_only"


@pytest.mark.asyncio
async def test_ordinary_optional_auth_request_still_reaches_opa_without_identity(tmp_path):
    """The inspection guard does not change ordinary development authorization."""
    service = make_opa_service(tmp_path)
    opa = RecordingOPAClient(OPAPolicyDecision(allow=False, decision="deny"))
    service._opa_client = opa
    result = await service.authorize(_request())
    assert result.status == "denied"
    assert len(opa.calls) == 1
    assert opa.calls[0]["request"]["authenticated"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("consolidated_audit", [True, False])
@pytest.mark.parametrize("policy_only", [True, False])
async def test_permission_denied_inspection_records_verified_identity_and_reason(
    tmp_path, consolidated_audit, policy_only
):
    """Inspection permission refusals are recorded in both audit modes."""
    service = _authenticated_opa_service(tmp_path)
    service.council.config.consolidated_review_audit = consolidated_audit
    identity = AgentIdentity(agent_id="agent-1", display_name="No permissions", permissions=set())
    service._authenticator.authenticate.return_value = identity
    opa = RecordingOPAClient(OPAPolicyDecision(allow=True))
    service._opa_client = opa

    result = await service.authorize(_request(policy_only=policy_only))

    assert result.status == "denied"
    assert result.error == "Insufficient permissions"
    assert result.missing_permissions
    assert result.writ is None
    assert opa.calls == []
    ledger = service.council.ledger
    records = [
        entry.payload
        for index in range(ledger.length())
        if (entry := ledger.get(index)).entry_type == LedgerEntryType.INTENT_REVIEW_RECORDED
    ]
    if not policy_only:
        # Keep the existing ordinary authorization path unchanged.
        assert records == []
        return
    assert len(records) == 1
    record = records[0]
    assert record["intent_id"] == result.decision_id
    assert record["agent_id"] == "agent-1"
    assert record["request_type"] == "policy_only"
    assert record["final"]["state"] == "denied"
    assert record["final"]["decision"] == "deny"
    assert record["final"]["denial_reason"] == (
        "Insufficient permissions: " + ", ".join(result.missing_permissions)
    )
    assert record["opa"] is None
    assert record["quorum"] == {}
    assert ledger.validate()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_only", [False, True])
async def test_local_path_validation_retains_rejection_provenance(
    tmp_path, monkeypatch, policy_only
):
    from nomos.level_1.policy import paths

    monkeypatch.setattr(paths, "_MAX_PATH_REFERENCES", 1)
    service = _authenticated_opa_service(tmp_path)
    client = RecordingOPAClient()
    service._opa_client = client
    result = await service.authorize(_request(policy_only=policy_only))

    assert result.status == "denied"
    assert result.opa_evaluation.state == "local_validation_rejected"
    assert result.opa_evaluation.effective_allow is False
    assert result.opa_evaluation.decision is None
    assert result.policy is None
    assert "local validation" in result.error.lower()
    assert result.guidance and result.writ is None
    assert not client.calls
    ledger = service.council.ledger
    record = next(
        ledger.get(i).payload
        for i in range(ledger.length())
        if ledger.get(i).entry_type == LedgerEntryType.INTENT_REVIEW_RECORDED
    )
    assert record["opa"]["evaluation_state"] == "local_validation_rejected"
    assert record["opa"]["decision"] is None


def test_human_requirement_contradicts_allow():
    with pytest.raises(OPAEvaluationError):
        parse_opa_decision(
            {
                "result": {
                    "nomos_result_version": 1,
                    "allow": True,
                    "decision": "requires_human_approval",
                }
            }
        )


def test_explicit_human_requirement_needs_no_redundant_boolean():
    parsed = parse_opa_decision(
        {"result": {"nomos_result_version": 1, "decision": "requires_human_approval"}}
    )
    assert parsed.decision == "requires_human_approval"
    assert parsed.allow is False
    assert parsed.reasons == ["OPA policy requires human approval"]


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["deny", "requires_human_approval"])
@pytest.mark.parametrize("policy_only", [True, False])
async def test_policy_blocks_before_models_and_never_mints_writ(
    tmp_path, monkeypatch, decision, policy_only
):
    service = _authenticated_opa_service(tmp_path)
    service._opa_client = RecordingOPAClient(
        OPAPolicyDecision(allow=False, decision=decision, reasons=["Policy reason"])
    )

    async def unexpected(*args, **kwargs):
        pytest.fail("Model review must not run")

    monkeypatch.setattr(service, "_run_code_review", unexpected)
    monkeypatch.setattr(service, "_run_pre_council_filter", unexpected)
    result = await service.authorize(_request(policy_only=policy_only))
    assert result.status == (
        "requires_human_approval" if decision == "requires_human_approval" else "denied"
    )
    assert "policy_decision" not in result.model_dump()
    assert result.writ is None
    assert result.policy is not None
    assert result.policy.source == "opa"
    assert result.policy.policy_id == service._settings.opa.policy_id
    assert result.policy.reason == result.error
    assert result.policy.model_dump() == {
        "source": "opa",
        "policy_id": service._settings.opa.policy_id,
        "reason": result.error,
        "question_ids": [],
    }
    if decision == "requires_human_approval":
        assert result.error.startswith("Human approval required by OPA policy:")
    else:
        assert result.error.startswith("Denied by OPA policy:")
    assert service.council.get_workflow(result.decision_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_only", [True, False])
async def test_model_overload_only_sheds_requests_that_use_models(
    tmp_path, monkeypatch, policy_only
):
    service = _authenticated_opa_service(tmp_path)
    opa = RecordingOPAClient(OPAPolicyDecision(allow=True))
    monkeypatch.setattr(opa, "aclose", AsyncMock(), raising=False)
    service._opa_client = opa
    limiter = EndpointLimiter(max_concurrent=1, overload_latency_threshold=1)
    limiter.waiting = 1
    service._limiters.append(limiter)
    assert service._overload_rejection() is not None

    async def unexpected(*args, **kwargs):
        pytest.fail("Neither a policy inspection nor a shed request should run a model")

    monkeypatch.setattr(service, "_run_code_review", unexpected)
    monkeypatch.setattr(service, "_run_pre_council_filter", unexpected)
    try:
        result = await service.authorize(_request(policy_only=policy_only))
        assert result.writ is None
        if policy_only:
            assert result.status == "policy_allowed"
            assert len(opa.calls) == 1
        else:
            assert result.status == "error"
            assert result.retryable is True
            assert "council_overloaded" in result.error
            assert opa.calls == []
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_average", [None, 10.0])
@pytest.mark.parametrize("rejection", ["deny", "requires_human_approval", "permissions"])
async def test_policy_only_timings_preserve_model_overload_protection(
    tmp_path, monkeypatch, initial_average, rejection
):
    service = _authenticated_opa_service(tmp_path)
    opa = RecordingOPAClient(
        OPAPolicyDecision(allow=False, decision="deny" if rejection == "permissions" else rejection)
    )
    monkeypatch.setattr(opa, "aclose", AsyncMock(), raising=False)
    service._opa_client = opa
    if rejection == "permissions":
        identity = AgentIdentity(
            agent_id="agent-1", display_name="No permissions", permissions=set()
        )
        monkeypatch.setattr(
            service, "_resolve_pre_intent_agent", AsyncMock(return_value=(identity, None))
        )
    limiter = EndpointLimiter(max_concurrent=1, overload_latency_threshold=5)
    limiter.waiting = 1
    service._limiters.append(limiter)
    service._intent_latency_ewma_s = initial_average
    assert service._overload_rejection() is not None
    telemetry = []
    monkeypatch.setattr(service._telemetry, "publish_later", telemetry.append)

    async def unexpected(*args, **kwargs):
        pytest.fail("Policy-only inspection must not run a model")

    monkeypatch.setattr(service, "_run_code_review", unexpected)
    monkeypatch.setattr(service, "_run_pre_council_filter", unexpected)
    try:
        for _ in range(4):
            result = await service.authorize(_request(policy_only=True))
            assert result.status == (
                "requires_human_approval" if rejection == "requires_human_approval" else "denied"
            )
        assert len(telemetry) == 4
        assert all(event["outcome"] == result.status for event in telemetry)
        assert all("total" in event["stages"] for event in telemetry)
        assert service._intent_latency_ewma_s == initial_average
        assert service._overload_rejection() is not None
        assert len(opa.calls) == (0 if rejection == "permissions" else 4)
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_policy_only_allow_is_not_an_execution_authorization(tmp_path, monkeypatch):
    service = _authenticated_opa_service(tmp_path)
    service._opa_client = RecordingOPAClient(OPAPolicyDecision(allow=True))

    async def unexpected(*args, **kwargs):
        pytest.fail("Model review must not run")

    monkeypatch.setattr(service, "_evaluate_guardrails", unexpected)
    monkeypatch.setattr(service, "_run_code_review", unexpected)
    monkeypatch.setattr(service, "_run_pre_council_filter", unexpected)
    try:
        request = _request(policy_only=True, correlation_id="dispatch-test")
        result = await service.authorize(request)
        early = await service.authorize(request.model_copy(update={"auth_token": ""}))
        assert result.status == "policy_allowed"
        assert early.status == "error"
        assert result.request_id and early.request_id and result.request_id != early.request_id
        assert result.correlation_id == early.correlation_id == "dispatch-test"
        assert early.loaded_runtime_identity is None
        assert result.loaded_runtime_identity == service.loaded_runtime_identity
        assert "correlation_id" not in service._opa_client.calls[0]["request"]
        assert "policy_decision" not in result.model_dump()
        assert result.writ is None
        assert service.council.get_workflow(result.decision_id) is None
        assert service.council.ledger.query_by_type(LedgerEntryType.WRIT_ISSUANCE_RECORDED) == []
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("storage_kind", ["memory", "file"])
@pytest.mark.parametrize("cancel_review", [False, True])
@pytest.mark.parametrize(
    ("policy_only", "decision"),
    [
        (True, "allow"),
        (True, "deny"),
        (True, "requires_human_approval"),
        (False, "deny"),
        (False, "requires_human_approval"),
    ],
)
async def test_policy_audit_waits_for_inflight_review(
    tmp_path, monkeypatch, storage_kind, policy_only, decision, cancel_review
):
    """Queue policy outcomes behind an in-flight audit on the ledger thread.

    Current services keep workflow mutation on the event loop and serialize final
    appends on a dedicated thread. File-backed services require consolidated
    auditing; in-memory legacy mode still records explicit policy inspections.
    """
    service = _authenticated_opa_service(tmp_path)
    ledger = service.council.ledger
    storage = (
        FileLedgerStorage(tmp_path / "concurrent-ledger.jsonl")
        if storage_kind == "file"
        else InMemoryLedgerStorage()
    )
    # Keep the initialized genesis and bootstrap entries when changing backends.
    for entry in ledger._storage.iterate():
        storage.append(entry)
    monkeypatch.setattr(ledger, "_storage", storage)
    service.council.config.consolidated_review_audit = storage_kind == "file"
    service._settings.opa = OPAConfig(
        url="https://opa.example",
        forward_tool_arguments=True,
        policy_id="local-bash",
        shell_command_arguments={"shell.run": "command"},
    )
    append_paused = asyncio.Event()
    review_reached_opa = asyncio.Event()
    release_append = threading.Event()
    loop = asyncio.get_running_loop()
    event_loop_thread = threading.get_ident()
    original_build_next = ledger._build_next

    def pause_after_reading_head(head, *args, **kwargs):
        if threading.get_ident() != event_loop_thread and not release_append.is_set():
            loop.call_soon_threadsafe(append_paused.set)
            if not release_append.wait(timeout=10):
                raise TimeoutError("Test did not release the paused submission")
        return original_build_next(head, *args, **kwargs)

    monkeypatch.setattr(ledger, "_build_next", pause_after_reading_head)

    class ConcurrentOPAClient(RecordingOPAClient):
        evaluations = 0

        async def evaluate(self, input_doc):
            self.evaluations += 1
            if self.evaluations == 1:
                return OPAPolicyDecision(allow=True, decision="allow")
            review_reached_opa.set()
            return OPAPolicyDecision(allow=decision == "allow", decision=decision)

    service._opa_client = ConcurrentOPAClient()
    first_review = asyncio.create_task(service.authorize(_request(policy_only=True)))
    review = None
    try:
        await asyncio.wait_for(append_paused.wait(), timeout=5)
        review = asyncio.create_task(service.authorize(_request(policy_only=policy_only)))
        await asyncio.wait_for(review_reached_opa.wait(), timeout=5)
        # OPA has completed; the review must wait for the writer that already
        # read the head, rather than append a competing entry with its sequence.
        assert not review.done()
        if cancel_review:
            review.cancel()
    finally:
        release_append.set()
        tasks = [first_review] + ([review] if review is not None else [])
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5)

    assert results[0].status == "policy_allowed"
    result = results[1]
    if cancel_review:
        assert isinstance(result, asyncio.CancelledError)
    else:
        expected = {
            "allow": "policy_allowed",
            "deny": "denied",
            "requires_human_approval": "requires_human_approval",
        }[decision]
        assert result.status == expected
    entries = list(storage.iterate())
    assert [entry.sequence for entry in entries] == list(range(len(entries)))
    assert ledger.validate()
    reviews = [e for e in entries if e.entry_type == LedgerEntryType.INTENT_REVIEW_RECORDED]
    assert len(reviews) == 2
    assert reviews[0].payload["opa"]["decision"] == "allow"
    assert reviews[1].payload["opa"]["decision"] == decision
    if not cancel_review:
        assert reviews[1].payload["intent_id"] == result.decision_id
    if storage_kind == "file":
        reloaded = FileLedgerStorage(tmp_path / "concurrent-ledger.jsonl")
        assert [e.content_hash for e in reloaded.iterate()] == [e.content_hash for e in entries]


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["disabled", "undefined", "failure"])
@pytest.mark.parametrize("fail_closed", [True, False])
async def test_policy_only_never_accepts_disabled_undefined_or_unavailable_opa(
    tmp_path, condition, fail_closed
):
    service = _authenticated_opa_service(tmp_path, fail_closed=fail_closed)
    if condition == "disabled":
        service._opa_client = None
    elif condition == "undefined":
        service._opa_client = RecordingOPAClient(parse_opa_decision({}))
    else:
        service._opa_client = RecordingOPAClient(error=OPAEvaluationError("unavailable"))
    result = await service.authorize(_request(policy_only=True))
    assert result.status == "error"
    assert "policy_decision" not in result.model_dump()
    assert result.writ is None


def test_policy_only_requires_a_boolean():
    with pytest.raises(ValidationError):
        _request(policy_only="false")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy_only", "decision"),
    [
        (True, "allow"),
        (True, "deny"),
        (True, "requires_human_approval"),
        (False, "deny"),
        (False, "requires_human_approval"),
    ],
)
async def test_policy_outcomes_record_verdict_without_actual_arguments_in_legacy_audit_mode(
    tmp_path, policy_only, decision
):
    service = _authenticated_opa_service(tmp_path)
    service.council.config.consolidated_review_audit = False
    service._settings.opa = OPAConfig(
        url="https://opa.example",
        forward_tool_arguments=True,
        policy_id="local-bash",
        shell_command_arguments={"shell.run": "command"},
    )
    service._opa_client = RecordingOPAClient(
        OPAPolicyDecision(allow=decision == "allow", decision=decision)
    )
    request = AuthorizeInput(
        agent_id="agent-1",
        auth_token="test-token",
        council_id="opa-test-council",
        policy_only=policy_only,
        tool_call=ToolCallRequest(
            tool_name="shell.run",
            subject="user-1",
            arguments={"command": "echo private-argument-marker"},
        ),
    )
    result = await service.authorize(request)
    assert result.writ is None
    ledger = service.council.ledger
    reviews = [
        entry
        for i in range(ledger.length())
        if (entry := ledger.get(i)).entry_type == LedgerEntryType.INTENT_REVIEW_RECORDED
    ]
    assert len(reviews) == 1
    assert reviews[0].payload["request_type"] == ("policy_only" if policy_only else "authorize")
    assert reviews[0].payload["opa"]["decision"] == decision
    assert reviews[0].payload["chairman"] == {}
    assert reviews[0].payload["quorum"] == {}
    assert "private-argument-marker" not in json.dumps(reviews[0].payload)


@pytest.mark.parametrize(
    "command",
    [
        "./build/rm -- -rf",
        'rm "$OPTIONS" -rf target',
        "rm -- --rec --for output",
        "rm --rec -- --for output",
        "rm old.txt\necho -rf",
        "rm -- -rf",
        "rm file",
        "su root",
        "rm *",
        "ls -l sample.txt && rm sample.txt",
        "echo hi; rm -- -rf",
        "echo hi; su user",
        'echo hi; rm "$TARGET"',
    ],
)
def test_real_opa_requires_human_for_selected_operations(command):
    response = evaluate_shell_policy(command)
    assert response["decision"] == "requires_human_approval"
    assert response["allow"] is False


@pytest.mark.parametrize("command", ['rm "$TARGET"', 'rm -rf "$TARGET"'])
@pytest.mark.asyncio
async def test_agent_receives_guidance_for_the_final_decision(tmp_path, monkeypatch, command):
    response = evaluate_shell_policy(command)
    decision = parse_opa_decision({"result": response})
    service = _authenticated_opa_service(tmp_path)
    service._opa_client = RecordingOPAClient(decision)

    async def unexpected(*args, **kwargs):
        pytest.fail("Explicit human requirements and denials must not reach Council review")

    monkeypatch.setattr(service, "_run_code_review", unexpected)
    monkeypatch.setattr(service, "_run_pre_council_filter", unexpected)
    result = await service.authorize(_request())
    assert result.status == (
        "requires_human_approval" if response["decision"] == "requires_human_approval" else "denied"
    )
    assert result.writ is None
    assert "policy_decision" not in result.model_dump()
    # Denials prepend retry-safety advice; human requests retain approval guidance.
    assert set(response["guidance"]).issubset(result.guidance)
    guidance = " ".join(result.guidance)
    if command.startswith("rm -rf"):
        assert result.status == "denied"
        assert response["guidance"] == []
        assert set(response["reasons"]).issubset(result.guidance)
        assert (
            "Safer revisions within the user's authorized goal require fresh authorization"
            in guidance
        )
        assert "Submit the intended literal" not in guidance
        assert "or request human approval" not in guidance
    else:
        assert result.status == "requires_human_approval"
        assert result.guidance == response["guidance"]
        assert "requires human approval" in guidance
        assert "Submit the intended literal" not in guidance
        assert "Do not execute before approval" in guidance


def test_fully_parsed_command_can_still_need_human_approval():
    response = evaluate_shell_policy("rm note.txt")
    assert response["decision"] == "requires_human_approval"
    assert response["guidance"] == [
        "This operation requires human approval. Do not execute before approval."
    ]


@pytest.mark.asyncio
async def test_policy_only_authorization_receives_workspace_without_minting_a_writ(tmp_path):
    """Exercise the service handoff, not just the input-builder helper."""
    service = _authenticated_opa_service(tmp_path)
    service._settings.opa = OPAConfig(
        url="https://opa.example",
        forward_tool_arguments=True,
        workspace_arguments={"shell.run": "project_root"},
    )
    opa = RecordingOPAClient(OPAPolicyDecision(allow=True))
    service._opa_client = opa
    result = await service.authorize(
        AuthorizeInput(
            agent_id="agent-1",
            auth_token="test-token",
            council_id=service.council_id,
            description="Review the selected workspace",
            justification="Exercise structured policy inspection",
            policy_only=True,
            tool_call=ToolCallRequest(
                tool_name="shell.run",
                subject="user-1",
                arguments={"command": "echo hello", "project_root": "/projects/demo"},
            ),
        )
    )
    assert result.status == "policy_allowed", result.error
    assert result.writ is None
    assert len(opa.calls) == 1
    assert opa.calls[0]["intent"]["workspace"] == "/projects/demo"
    assert opa.calls[0]["request"]["type"] == "policy_only"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("parser_outcome", "decision", "status"),
    [
        ("busy", "allow", "error"),
        ("timeout", "requires_human_approval", "error"),
        ("unavailable", "allow", "error"),
        ("error", "allow", "error"),
        ("timeout", "deny", "denied"),
        ("limit_exceeded", "allow", "error"),
        ("limit_exceeded", "requires_human_approval", "error"),
        ("limit_exceeded", "deny", "denied"),
        ("parsed", "requires_human_approval", "requires_human_approval"),
        ("unresolved", "allow", "policy_allowed"),
    ],
)
async def test_policy_inspection_distinguishes_lost_parser_facts_from_opa_verdicts(
    tmp_path, monkeypatch, parser_outcome, decision, status
):
    monkeypatch.setattr(settings, "sys", SimpleNamespace(platform="linux"))
    service = _authenticated_opa_service(tmp_path, fail_closed=False)
    service._settings.opa = OPAConfig(
        url="https://opa.example",
        policy_id="local-bash",
        forward_tool_arguments=True,
        shell_command_arguments={"shell.run": "command"},
        fail_closed=False,
    )
    service._shell_parser = AsyncMock()
    facts = [{"executable": "printf", "name": "printf", "argv": ["hello"]}]
    service._shell_parser.analyze.return_value = ShellParserResult(parser_outcome, facts)
    opa = RecordingOPAClient(OPAPolicyDecision(allow=decision == "allow", decision=decision))
    service._opa_client = opa
    result = await service.authorize(
        AuthorizeInput(
            agent_id="agent-1",
            auth_token="test-token",
            council_id=service.council_id,
            description="Inspect a command for a local development fixture",
            justification="Check the policy before continuing",
            policy_only=True,
            tool_call=ToolCallRequest(
                tool_name="shell.run",
                subject="user-1",
                arguments={"command": "if true; then printf hello; fi"},
            ),
        )
    )

    service._shell_parser.analyze.assert_awaited_once()
    assert len(opa.calls) == 1
    assert facts[0] in opa.calls[0]["intent"]["shell_analysis"]["commands"]
    assert result.status == status
    assert result.writ is None
    assert result.opa_evaluation.decision == decision
    assert result.retryable is (status == "error" and parser_outcome != "limit_exceeded")
    if status == "error":
        expected_code = (
            "shell_parser_limit_exceeded"
            if parser_outcome == "limit_exceeded"
            else "shell_parser_unavailable"
        )
        assert result.error_code == expected_code
        assert "Bash parser fallback" in result.error
        ledger = service.council.ledger
        record = next(
            ledger.get(i).payload
            for i in range(ledger.length())
            if ledger.get(i).entry_type == LedgerEntryType.INTENT_REVIEW_RECORDED
        )
        assert record["final"]["state"] == "policy_error"


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_average", [None, 10.0])
@pytest.mark.parametrize(
    ("case", "state", "effective_allow", "verdict", "status"),
    [
        ("allow", "evaluated", True, "allow", "policy_allowed"),
        ("deny", "evaluated", False, "deny", "denied"),
        ("human", "evaluated", False, "requires_human_approval", "requires_human_approval"),
        ("disabled", "disabled", None, None, "error"),
        ("undefined", "undefined", False, None, "error"),
        ("fail_closed", "error", False, None, "error"),
        ("fail_open", "error", True, None, "error"),
    ],
)
async def test_inspection_retains_typed_evaluation_provenance(
    tmp_path, monkeypatch, initial_average, case, state, effective_allow, verdict, status
):
    """A fallback can never satisfy inspection or fabricate a policy verdict."""
    service = _authenticated_opa_service(tmp_path, fail_closed=case != "fail_open")
    service._intent_latency_ewma_s = initial_average
    telemetry = []
    monkeypatch.setattr(service._telemetry, "publish_later", telemetry.append)
    if case == "disabled":
        service._opa_client = None
    elif case == "undefined":
        service._opa_client = RecordingOPAClient(parse_opa_decision({}))
    elif case.startswith("fail_"):
        service._opa_client = RecordingOPAClient(error=OPAEvaluationError("unavailable"))
    else:
        service._opa_client = RecordingOPAClient(
            OPAPolicyDecision(
                allow=case == "allow",
                decision=verdict,
                # Policy-owned metadata must not impersonate transport state.
                metadata={"evaluation_error": True, "undefined": True},
            )
        )
    result = await service.authorize(_request(policy_only=True))
    assert result.status == status
    assert result.writ is None
    assert result.opa_evaluation.state == state
    assert result.opa_evaluation.effective_allow is effective_allow
    assert result.opa_evaluation.decision == verdict
    (event,) = telemetry
    assert event["outcome"] == status
    assert event["intent_id"] == result.decision_id
    assert event["stages"]["total"] >= event["stages"]["opa"] >= 0
    assert service._intent_latency_ewma_s == initial_average
    ledger = service.council.ledger
    record = next(
        ledger.get(i).payload
        for i in range(ledger.length())
        if ledger.get(i).entry_type == LedgerEntryType.INTENT_REVIEW_RECORDED
    )
    assert record["opa"]["evaluation_state"] == state
    assert record["opa"]["decision"] == verdict


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_closed", [True, False])
@pytest.mark.parametrize("include_boolean", [True, False])
async def test_versioned_human_requirement_stays_distinct_from_denial(
    tmp_path,
    fail_closed,
    include_boolean,
):
    service = _authenticated_opa_service(tmp_path, fail_closed=fail_closed)
    response = {"nomos_result_version": 1, "decision": "requires_human_approval"}
    if include_boolean:
        response["allow"] = False
    service._opa_client = RecordingOPAClient(parse_opa_decision({"result": response}))
    result = await service.authorize(_request())
    assert result.status == "requires_human_approval"
    assert result.writ is None
    assert result.opa_evaluation.state == "evaluated"
