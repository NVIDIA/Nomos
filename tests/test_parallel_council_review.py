# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Concurrency, cancellation, threshold, and telemetry tests for initial review."""

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from nomos.auth.authenticator import AgentIdentity
from nomos.auth.permissions import PermissionScope
from nomos.auth.writ_factory import WritFactory
from nomos.config.settings import ChairmanConfig, CouncilMemberConfig, CouncilSettings, OPAConfig
from nomos.level_0.clock import MockClock
from nomos.level_0.types import CouncilMember, Intent, PackagedFile, ToolCallRequest
from nomos.level_1.policy import DecisionType, PolicyRule
from nomos.llm.base import LLMBackend, LLMResponse, LLMTimeoutError
from nomos.llm.council_agent import (
    ChairmanDecision,
    ChairmanPreAuthDecision,
    CodeReviewAgent,
    CouncilMemberAgent,
    IntentEvaluation,
)
from nomos.service.council_service import CouncilService
from nomos.service.schemas import AuthorizeInput, ProposeIntentInput


class FakeMember:
    def __init__(
        self,
        member_id: str,
        evaluate: Callable[[Intent], Awaitable[IntentEvaluation]],
    ):
        self.member_id = member_id
        self.display_name = member_id
        self.provider_name = "fake"
        self._evaluate = evaluate

    async def evaluate_intent(self, intent: Intent) -> IntentEvaluation:
        return await self._evaluate(intent)

    async def debate_evaluate(self, intent: Intent, _context: str) -> IntentEvaluation:
        return await self._evaluate(intent)


class FakeChairman:
    provider_name = "fake"

    def __init__(
        self,
        decide: Callable[[Intent], Awaitable[ChairmanDecision]],
        pre_authorize: Callable[..., Awaitable[ChairmanPreAuthDecision]] | None = None,
    ):
        self._decide = decide
        self._pre_authorize = pre_authorize

    async def decide_threshold(self, intent: Intent) -> ChairmanDecision:
        return await self._decide(intent)

    async def pre_authorize(self, **kwargs: Any) -> ChairmanPreAuthDecision:
        assert self._pre_authorize is not None
        return await self._pre_authorize(**kwargs)


# Deliberately unresolvable: _init_signer swallows the failure and leaves
# _key_manager as None, which is what these tests want. Pointing at a real
# location (e.g. the container's /app/keys) would make the run generate or load
# a council signing key outside the test tree. Tests that need a signer pass an
# explicit tmp_path instead.
_NO_SIGNER_KEY_PATH = "/nonexistent/nomos-parallel-review-tests/keys"


def _service(
    *, parallel: bool = True, council_key_path: str = _NO_SIGNER_KEY_PATH
) -> CouncilService:
    return CouncilService(
        CouncilSettings(
            council_id="parallel-test",
            require_auth=False,
            require_justification=True,
            llm_backends={},
            members=[],
            chairman=ChairmanConfig(parallel_member_evaluation=parallel),
            opa=OPAConfig(enabled=False),
            council_key_path=council_key_path,
        )
    )


def _add_member(
    service: CouncilService,
    member_id: str,
    evaluate: Callable[[Intent], Awaitable[IntentEvaluation]],
) -> None:
    service._agents.append(FakeMember(member_id, evaluate))  # type: ignore[arg-type]
    service.council.register_council_member(
        CouncilMember(
            member_id=member_id,
            public_key_hex="",
            display_name=member_id,
            weight=1,
        )
    )


def _proposal(tag: str = "parallel") -> ProposeIntentInput:
    return ProposeIntentInput(
        agent_id="agent-1",
        command="/bin/ls /tmp",
        working_directory="/tmp",
        description=f"Inspect temporary state for {tag} review",
        target_resource="/tmp",
        justification="Validate the parallel council review path",
    )


def _approval(decision: str = "approve") -> IntentEvaluation:
    return IntentEvaluation(decision=decision, reasoning=f"member says {decision}")


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize(
    ("threshold", "last_vote", "status"),
    [
        ("quorum", "approve", "approved"),
        ("quorum", "deny", "requires_human_approval"),
        ("quorum", "timeout", "requires_human_approval"),
        ("unanimous", "timeout", "error"),
    ],
)
async def test_conditional_majority_waits_until_review_round_ends(
    parallel, threshold, last_vote, status, tmp_path, monkeypatch
):
    service = _service(parallel=parallel, council_key_path=str(tmp_path))
    # Isolate vote timing from the signed replay prerequisites, which are
    # exercised through authorize() in test_host_approved_writ.py.
    monkeypatch.setattr(service, "_host_approval_handoff_block_reason", lambda *_: "")
    waiting = asyncio.Event()
    finish = asyncio.Event()

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold=threshold)

    async def last_reviewer(_intent: Intent) -> IntentEvaluation:
        waiting.set()
        await finish.wait()
        if last_vote == "timeout":
            raise LLMTimeoutError("reviewer deadline elapsed")
        return _approval(last_vote)

    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]
    _add_member(service, "approve", lambda _: asyncio.sleep(0, result=_approval()))
    _add_member(
        service,
        "conditional",
        lambda _: asyncio.sleep(0, result=_approval("requires_human_approval")),
    )
    _add_member(service, "last", last_reviewer)
    request = AuthorizeInput(
        agent_id="agent-1",
        council_id=service.council_id,
        tool_call=ToolCallRequest(
            tool_name="example.inspect", subject="user", arguments={"path": "notes.txt"}
        ),
        description="Inspect a requested file in the workspace",
        justification="Validate the review round boundary",
    )

    pending = asyncio.create_task(service.authorize(request))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
        assert not pending.done()
    finally:
        finish.set()
        result = await asyncio.wait_for(pending, timeout=5)

    assert result.status == status, result.error
    assert bool(result.writ) == (status == "approved")
    expected_voters = {"approve", "conditional"}
    if last_vote != "timeout":
        expected_voters.add("last")
    assert {vote.member_id for vote in result.council_members} == expected_voters
    if status == "error":
        assert result.error_code == "review_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("failure", ["timeout", "malformed", "rejected_ballot"])
@pytest.mark.parametrize("consolidated", [False, True])
@pytest.mark.parametrize("tool", ["authorize", "propose"])
@pytest.mark.parametrize(
    "threshold,policy_floor,peer_decisions,expected",
    [
        ("quorum", 0, ("approve", "approve"), "approved"),
        ("quorum", 0, ("deny", "deny"), "denied"),
        ("quorum", 0, ("approve", "deny"), "failed"),
        ("unanimous", 0, ("approve", "approve"), "failed"),
        ("quorum", 3, ("approve", "approve"), "failed"),
    ],
)
async def test_incomplete_member_review_counts_only_available_votes(
    parallel,
    failure,
    consolidated,
    tool,
    threshold,
    policy_floor,
    peer_decisions,
    expected,
    tmp_path,
    caplog,
    monkeypatch,
):
    service = _service(parallel=parallel, council_key_path=str(tmp_path))
    service.council.config.consolidated_review_audit = consolidated
    service.council._quorum_manager._record_audit_entries = not consolidated
    if policy_floor:
        service.council._policy_engine.add_rule(
            PolicyRule(
                rule_id="policy-floor",
                name="Require a minimum approval weight",
                priority=0,
                action_types={"system.exec"},
                decision=DecisionType.REQUIRE_QUORUM,
                required_quorum_weight=policy_floor,
            )
        )
    latency = []
    monkeypatch.setattr(service, "_publish_latency", lambda **kwargs: latency.append(kwargs))
    marker = "private fixture response"

    class FailingBackend(LLMBackend):
        def provider_name(self):
            return "fixture"

        async def complete(self, messages, **kwargs):
            if failure == "timeout":
                raise LLMTimeoutError(marker)
            return LLMResponse(content='{"reasoning": "private fixture response"}', model="fixture")

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold=threshold)

    reviewer = CouncilMemberAgent(
        CouncilMemberConfig(id="m2", backend="fixture"),
        FailingBackend(),
        max_retries=0,
    )
    _add_member(
        service, "m1", lambda _intent: asyncio.sleep(0, result=_approval(peer_decisions[0]))
    )
    if failure == "rejected_ballot":
        cast = service.council.cast_member_vote

        def reject_member_ballot(intent_id, voter_id, *args, **kwargs):
            if voter_id == "m2":
                service.council._quorum_manager.unregister_member(voter_id)
            return cast(intent_id, voter_id, *args, **kwargs)

        monkeypatch.setattr(service.council, "cast_member_vote", reject_member_ballot)
        _add_member(service, "m2", lambda _intent: asyncio.sleep(0, result=_approval()))
    else:
        _add_member(service, "m2", reviewer.evaluate_intent)
    _add_member(
        service, "m3", lambda _intent: asyncio.sleep(0, result=_approval(peer_decisions[1]))
    )
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    proposal = _proposal("incomplete")
    failed = expected == "failed"
    if tool == "authorize":
        result = await service.authorize(
            AuthorizeInput(**proposal.model_dump(exclude_defaults=True))
        )
        assert result.status == ("error" if failed else expected)
        assert bool(result.writ) == (expected == "approved")
        intent_id = result.decision_id
    else:
        result = await service.propose_intent(proposal)
        assert (result.success, result.state) == (not failed, expected)
        intent_id = result.intent_id
    assert result.model_dump().get("error_code") == ("review_failed" if failed else None)
    assert {vote.member_id for vote in result.council_members} == {"m1", "m3"}
    workflow = service.council.get_workflow(intent_id)
    assert workflow.state.value == expected
    assert workflow.vote_record.required_weight == (
        3 if policy_floor or threshold == "unanimous" else 2
    )
    if failed:
        assert service.council.get_active_workflows() == []
    assert service.council._submission_preflights == {}
    assert service.council._quorum_manager.get_pending_votes() == []
    assert latency[-1]["outcome"] == ("error" if failed else expected)
    actor = next(actor for actor in latency[-1]["actors"] if actor["member_id"] == "m2")
    if failure == "rejected_ballot":
        assert actor["decision"] == "approve"
    else:
        assert (actor["status"], actor["decision"]) == ("error", "")
    assert marker not in result.model_dump_json()
    assert marker not in caplog.text

    entries = [
        entry
        for i in range(service.council.ledger.length())
        if (entry := service.council.ledger.get(i)) is not None
    ]
    outcome = {"approved": "approve", "denied": "deny", "failed": "aborted"}[expected]
    if consolidated:
        [review] = [
            entry.payload for entry in entries if entry.entry_type.value == "intent_review_recorded"
        ]
        assert (review["final"]["state"], review["final"]["decision"]) == (expected, outcome)
        assert {v["member_id"] for v in review["quorum"]["member_votes"]} == {"m1", "m3"}
        assert marker not in str(review)
    else:
        [decision] = [
            entry.payload for entry in entries if entry.entry_type.value == "decision_made"
        ]
        assert decision["outcome"] == outcome
        assert decision["deny_weight"] == peer_decisions.count("deny")


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("failure", ["inference", "rejected_ballot"])
@pytest.mark.parametrize(
    "threshold,second_vote,expected",
    [
        ("unanimous", "approve", "error"),
        ("quorum", "approve", "approved"),
        ("quorum", "deny", "error"),
    ],
)
async def test_partial_debate_counts_current_round_votes_only(
    parallel, failure, threshold, second_vote, expected, tmp_path
):
    service = _service(parallel=parallel, council_key_path=str(tmp_path))
    calls = {member_id: 0 for member_id in ("m1", "m2", "m3")}

    async def member(_intent: Intent, member_id: str) -> IntentEvaluation:
        calls[member_id] += 1
        if calls[member_id] == 1:
            return _approval("deny" if member_id == "m2" else "approve")
        if member_id == "m3":
            if failure == "inference":
                raise RuntimeError("failed re-evaluation")
            service.council._quorum_manager.unregister_member(member_id)
        return _approval(second_vote if member_id == "m2" else "approve")

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold=threshold)

    for member_id in calls:
        _add_member(
            service, member_id, lambda intent, member_id=member_id: member(intent, member_id)
        )
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]
    result = await service.authorize(
        AuthorizeInput(**_proposal("incomplete debate").model_dump(exclude_defaults=True)),
        enable_debate=True,
    )

    assert result.status == expected
    assert result.error_code == ("review_failed" if expected == "error" else None)
    assert bool(result.writ) == (expected == "approved")
    [audit] = [
        entry.payload
        for i in range(service.council.ledger.length())
        if (entry := service.council.ledger.get(i)) is not None
        and entry.entry_type.value == "intent_review_recorded"
    ]
    first, partial = audit["debate_rounds"]
    assert (first["round_number"], partial["round_number"], result.debate_rounds) == (0, 1, 0)
    assert {vote["member_id"]: vote["decision"] for vote in first["votes"]} == {
        "m1": "approve",
        "m2": "deny",
        "m3": "approve",
    }
    assert {vote["member_id"] for vote in partial["votes"]} == {"m1", "m2"}
    assert set(audit["quorum"]["votes"]) == {"m1", "m2"}
    if expected == "error":
        assert service.council.get_active_workflows() == []
    assert service.council._quorum_manager.get_pending_votes() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("tool", ["authorize", "propose"])
@pytest.mark.parametrize("native_deny", [False, True])
async def test_incomplete_packaged_file_review_preserves_native_denial(
    monkeypatch, parallel, tool, native_deny
):
    service = _service(parallel=parallel)
    if native_deny:
        service.council._policy_engine.add_rule(
            PolicyRule(
                rule_id="deny-fixture",
                name="Deny test commands",
                priority=0,
                action_types={"system.exec"},
                decision=DecisionType.DENY,
            )
        )

    class IncompleteReviewer(LLMBackend):
        def provider_name(self):
            return "fixture"

        async def complete(self, messages, **kwargs):
            return LLMResponse(content="{}", model="fixture")

    async def unexpected_vote(*_args, **_kwargs):
        pytest.fail("The Council must not vote without the configured file review")

    service._code_reviewer = CodeReviewAgent(IncompleteReviewer(), max_retries=0)
    monkeypatch.setattr(service, "_evaluate_agents", unexpected_vote)
    service._chairman = FakeChairman(unexpected_vote)  # type: ignore[assignment]
    values = _proposal("incomplete files").model_dump(exclude_defaults=True)
    values["packaged_files"] = [PackagedFile(path="note.txt", content_base64="bm90ZQ==")]
    if tool == "authorize":
        result = await service.authorize(AuthorizeInput(**values))
        assert result.status == ("denied" if native_deny else "error")
        assert result.error_code == (None if native_deny else "review_failed")
        assert result.writ is None
        intent_id = result.decision_id
    else:
        result = await service.propose_intent(ProposeIntentInput(**values))
        assert result.state == ("denied" if native_deny else "failed")
        assert not result.success
        intent_id = result.intent_id

    if native_deny:
        assert "error_code" not in result.model_dump()
    else:
        assert result.model_dump()["error_code"] == "review_failed"

    workflow = service.council.get_workflow(intent_id)
    if native_deny:
        assert workflow is not None and workflow.state.value == "denied"
        assert workflow.denial_reason in result.error
    else:
        assert workflow is None
    assert result.code_review is None
    assert service.council.get_active_workflows() == []
    assert service.council._submission_preflights == {}
    entries = [
        entry
        for i in range(service.council.ledger.length())
        if (entry := service.council.ledger.get(i)) is not None
        and entry.entry_type.value == "intent_review_recorded"
    ]
    [audit] = entries
    assert audit.payload["final"]["decision"] == ("deny" if native_deny else "aborted")


def _packaged_request_with_failed_reviewer(service):
    class IncompleteReviewer(LLMBackend):
        def provider_name(self):
            return "fixture"

        async def complete(self, messages, **kwargs):
            return LLMResponse(content="{}", model="fixture")

    service._code_reviewer = CodeReviewAgent(IncompleteReviewer(), max_retries=0)
    values = _proposal("incomplete files").model_dump(exclude_defaults=True)
    values["packaged_files"] = [PackagedFile(path="note.txt", content_base64="bm90ZQ==")]
    return values


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["authorize", "propose"])
@pytest.mark.parametrize("rejection", ["justification", "capacity"])
async def test_failed_packaged_review_preserves_admission_error(tool, rejection):
    service = _service()
    values = _packaged_request_with_failed_reviewer(service)
    if rejection == "justification":
        values["justification"] = ""
        expected = "Justification required for all intents"
    else:
        service.council.config.max_pending_intents = 1
        reserved = service.council.preflight_intent(
            Intent.create(
                agent_id="agent-1",
                description="Inspect a separate request",
                target_resource="/tmp",
                justification="Hold the only admission slot",
            )
        ).preflight
        assert reserved is not None
        expected = "Maximum pending intents exceeded"

    ledger_length = service.council.ledger.length()
    try:
        if tool == "authorize":
            result = await service.authorize(AuthorizeInput(**values))
            assert result.status == "error"
            assert result.error_code is None
            assert result.writ is None
        else:
            result = await service.propose_intent(ProposeIntentInput(**values))
            assert not result.success
            assert result.state == ""
        assert result.error == expected
        assert service.council.ledger.length() == ledger_length
    finally:
        if rejection == "capacity":
            service.council.release_preflight(reserved)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["authorize", "propose"])
async def test_failed_packaged_review_commits_native_denial_on_owning_loop(tool, monkeypatch):
    service = _service()
    clock = MockClock()
    service.council._clock = clock
    service.council.config.preflight_ttl_seconds = 1
    service.council._policy_engine.add_rule(
        PolicyRule(
            rule_id="deny-fixture",
            name="Deny test commands",
            priority=0,
            action_types={"system.exec"},
            decision=DecisionType.DENY,
        )
    )

    preflight = service.council.preflight_intent

    def schedule_expiry_after_preflight(intent):
        result = preflight(intent)
        asyncio.get_running_loop().call_soon(lambda: clock.advance(seconds=2))
        return result

    monkeypatch.setattr(service.council, "preflight_intent", schedule_expiry_after_preflight)
    values = _packaged_request_with_failed_reviewer(service)
    if tool == "authorize":
        result = await service.authorize(AuthorizeInput(**values))
        assert result.status == "denied"
        assert result.error_code is None
        assert result.writ is None
    else:
        result = await service.propose_intent(ProposeIntentInput(**values))
        assert result.state == "denied"
        assert not result.success
    assert service.council._submission_preflights == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["authorize", "propose"])
@pytest.mark.parametrize(
    "parallel,phase", [(False, "initial"), (False, "debate"), (True, "debate")]
)
async def test_incomplete_review_keeps_outcome_when_other_workflows_finish(tool, parallel, phase):
    service = _service(parallel=parallel)
    service.council.config.max_pending_intents = 2
    waiting = asyncio.Event()
    release = asyncio.Event()
    attempts = 0

    async def peer(intent):
        return _approval("approve" if "delayed review" in intent.description else "deny")

    async def reviewer(intent):
        nonlocal attempts
        if "delayed review" not in intent.description:
            return _approval("deny")
        attempts += 1
        if phase == "debate" and attempts == 1:
            return _approval("deny")
        waiting.set()
        await release.wait()
        raise RuntimeError("review unavailable")

    async def chairman(_intent):
        return ChairmanDecision(threshold="unanimous")

    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]
    _add_member(service, "m1", peer)
    _add_member(service, "m2", reviewer)

    async def run(tag):
        proposal = _proposal(tag)
        if tool == "authorize":
            return await service.authorize(
                AuthorizeInput(**proposal.model_dump(exclude_defaults=True)), enable_debate=True
            )
        return await service.propose_intent(proposal, enable_debate=True)

    task = asyncio.create_task(run("delayed review"))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
        for tag in ("other review B", "other review C"):
            other = await run(tag)
            assert (other.status if tool == "authorize" else other.state) == "denied"
    finally:
        release.set()
        result = await asyncio.wait_for(task, timeout=5)

    if tool == "authorize":
        assert (result.status, result.error_code, result.writ) == ("error", "review_failed", None)
        intent_id = result.decision_id
    else:
        assert (result.success, result.state, result.error) == (
            False,
            "failed",
            "Council review could not complete",
        )
        intent_id = result.intent_id
    assert result.model_dump()["error_code"] == "review_failed"
    assert result.debate_rounds == 0
    assert [x.round_number for x in result.debate_history] == ([0, 1] if phase == "debate" else [0])
    assert service.council.get_workflow(intent_id).state.value == "failed"
    entries = [
        entry.payload
        for i in range(service.council.ledger.length())
        if (entry := service.council.ledger.get(i)) is not None
        and entry.entry_type.value == "intent_review_recorded"
        and entry.payload["intent_id"] == intent_id
    ]
    [audit] = entries
    assert (audit["final"]["state"], audit["final"]["decision"]) == ("failed", "aborted")
    assert audit["policy_evaluation"]
    assert {vote["member_id"] for vote in audit["quorum"]["member_votes"]} == {"m1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["authorize", "propose"])
@pytest.mark.parametrize("handoff", ["before_debate", "after_continuation"])
async def test_pending_review_expires_at_parallel_handoff(tool, handoff, monkeypatch):
    service = _service()
    clock = MockClock()
    service.council._clock = clock
    service.council.config.default_token_ttl_seconds = 1

    async def chairman(_intent):
        return ChairmanDecision(threshold="unanimous")

    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]
    _add_member(service, "m1", lambda _intent: asyncio.sleep(0, result=_approval()))
    _add_member(service, "m2", lambda _intent: asyncio.sleep(0, result=_approval("deny")))

    if handoff == "before_debate":
        commit = service._commit_parallel_initial_review

        async def commit_then_expire(*args, **kwargs):
            result = await commit(*args, **kwargs)
            assert result[2].state.value == "awaiting_approval"
            clock.advance(seconds=2)
            return result

        monkeypatch.setattr(service, "_commit_parallel_initial_review", commit_then_expire)
    else:
        continue_review = service._continue_review_outcome

        async def continue_then_expire(*args, **kwargs):
            result = await continue_review(*args, **kwargs)
            assert result[3].state.value == "awaiting_approval"
            clock.advance(seconds=2)
            service.council.maintain_local_workflows()
            return result

        monkeypatch.setattr(service, "_continue_review_outcome", continue_then_expire)

    max_rounds = 1 if handoff == "before_debate" else 0
    proposal = _proposal("expired after pending finalization")
    if tool == "authorize":
        result = await service.authorize(
            AuthorizeInput(**proposal.model_dump(exclude_defaults=True)),
            enable_debate=True,
            max_debate_rounds=max_rounds,
        )
        assert (result.status, result.writ) == ("error", None)
    else:
        result = await service.propose_intent(
            proposal, enable_debate=True, max_debate_rounds=max_rounds
        )
        assert (result.success, result.state) == (False, "failed")

    assert result.error_code == "review_failed"
    assert result.debate_rounds == 0
    assert [round_.round_number for round_ in result.debate_history] == [0]
    [audit] = [
        entry.payload
        for entry in service.council.ledger._storage.iterate()
        if entry.entry_type.value == "intent_review_recorded"
    ]
    assert (audit["final"]["state"], audit["final"]["decision"]) == ("expired", "aborted")
    assert {vote["member_id"] for vote in audit["quorum"]["member_votes"]} == {"m1", "m2"}
    await service.aclose_workflows()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["authorize", "propose"])
async def test_aborted_review_audit_is_retried_with_original_payload(tool, monkeypatch):
    service = _service()
    clock = MockClock()
    service.council._clock = clock
    service.council.config.workflow_retention_seconds = 1
    reviewer_calls = 0

    async def chairman(_intent):
        return ChairmanDecision(threshold="unanimous")

    async def reviewer(_intent):
        nonlocal reviewer_calls
        reviewer_calls += 1
        if reviewer_calls == 1:
            return _approval("deny")
        raise RuntimeError("review unavailable")

    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]
    _add_member(service, "m1", lambda _intent: asyncio.sleep(0, result=_approval()))
    _add_member(service, "m2", reviewer)
    original_append = service._append_review_entry
    attempts = []
    ledger_unavailable = True

    def append(payload, intent_id):
        attempts.append(payload)
        if ledger_unavailable:
            raise RuntimeError("ledger unavailable")
        return original_append(payload, intent_id)

    monkeypatch.setattr(service, "_append_review_entry", append)
    proposal = _proposal("failed audit")
    with pytest.raises(RuntimeError, match="ledger unavailable"):
        if tool == "authorize":
            await service.authorize(
                AuthorizeInput(**proposal.model_dump(exclude_defaults=True)), enable_debate=True
            )
        else:
            await service.propose_intent(proposal, enable_debate=True)

    service._workflow_janitor.cancel()
    [payload] = attempts
    intent_id = payload["intent_id"]
    assert (payload["final"]["state"], payload["final"]["decision"]) == ("failed", "aborted")
    assert [v["member_id"] for v in payload["quorum"]["member_votes"]] == ["m1"]
    assert [[v["member_id"] for v in rnd["votes"]] for rnd in payload["debate_rounds"]] == [
        ["m1", "m2"],
        ["m1"],
    ]
    assert service.council._quorum_manager.get_pending_votes() == []

    clock.advance(seconds=3600)
    service.council.maintain_local_workflows()
    workflow = service.council._workflows[intent_id]
    assert workflow.state.value == "failed"
    await service._record_expired_reviews()
    ledger_unavailable = False
    await service._record_expired_reviews()
    await service._record_expired_reviews()
    assert attempts == [payload, payload, payload]
    assert reviewer_calls == 2
    audit = service.council.ledger.get_review_by_intent(intent_id)
    assert audit.payload == payload
    assert workflow.metadata["audit_committed"] is True
    await service._workflow_runtime.flush(intent_id, workflow.logical_version)
    service.council.maintain_local_workflows()
    assert intent_id not in service.council._workflows
    await service.aclose_workflows()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["authorize", "propose"])
@pytest.mark.parametrize(
    "parallel,phase,expiry",
    [
        (parallel, phase, expiry)
        for parallel, phase in [(False, "initial"), (False, "debate"), (True, "debate")]
        for expiry in ("failed_inference", "valid_inference", "finalization")
    ]
    + [(True, "initial", "finalization")],
)
@pytest.mark.parametrize("consolidated", [False, True])
async def test_review_keeps_failure_outcome_when_workflow_expires(
    tool, parallel, phase, expiry, consolidated, monkeypatch
):
    service = _service(parallel=parallel)
    service.council.config.consolidated_review_audit = consolidated
    service.council._quorum_manager._record_audit_entries = not consolidated
    clock = MockClock()
    service.council._clock = clock
    service.council.config.default_token_ttl_seconds = 1
    service.council.config.workflow_retention_seconds = 60
    attempts = 0

    async def peer(_intent):
        return _approval()

    async def reviewer(_intent):
        nonlocal attempts
        attempts += 1
        if phase == "debate" and attempts == 1:
            return _approval("deny")
        if expiry != "finalization":
            clock.advance(seconds=2)
        if expiry == "failed_inference":
            raise RuntimeError("review unavailable")
        return _approval()

    async def chairman(_intent):
        return ChairmanDecision(threshold="unanimous")

    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]
    _add_member(service, "m1", peer)
    _add_member(service, "m2", reviewer)

    if expiry == "finalization":
        finalize = service.council.finalize_intent_review

        def expire_before_finalize(intent_id, **kwargs):
            if phase == "initial" or attempts == 2:
                clock.advance(seconds=2)
            return finalize(intent_id, **kwargs)

        monkeypatch.setattr(service.council, "finalize_intent_review", expire_before_finalize)

    proposal = _proposal("expired workflow")
    if tool == "authorize":
        result = await service.authorize(
            AuthorizeInput(**proposal.model_dump(exclude_defaults=True)), enable_debate=True
        )
        assert (result.status, result.writ) == ("error", None)
        intent_id = result.decision_id
    else:
        result = await service.propose_intent(proposal, enable_debate=True)
        assert (result.success, result.state) == (False, "failed")
        intent_id = result.intent_id

    assert result.model_dump()["error_code"] == "review_failed"
    assert result.debate_rounds == 0
    assert [round_.round_number for round_ in result.debate_history] == (
        [0, 1] if phase == "debate" else [0]
    )
    assert {vote.member_id for vote in result.council_members} == (
        {"m1", "m2"} if expiry == "finalization" else set()
    )
    assert service.council.get_workflow(intent_id).state.value == "expired"
    assert service.council._quorum_manager.get_pending_votes() == []
    audit_type = "intent_review_recorded" if consolidated else "decision_made"
    [audit] = [
        entry.payload
        for i in range(service.council.ledger.length())
        if (entry := service.council.ledger.get(i)) is not None
        and entry.entry_type.value == audit_type
        and entry.payload["intent_id"] == intent_id
    ]
    if consolidated:
        assert (audit["final"]["state"], audit["final"]["decision"]) == ("expired", "aborted")
        assert {v["member_id"] for v in audit["quorum"].get("member_votes", [])} == {
            v.member_id for v in result.council_members
        }
    else:
        assert audit["outcome"] == "aborted"


@pytest.mark.asyncio
async def test_parallel_happy_path_enters_chairman_and_all_members_before_release():
    service = _service()
    entered: set[str] = set()
    all_entered = asyncio.Event()
    release = asyncio.Event()
    received: list[Intent] = []

    async def wait_at_latch(name: str, intent: Intent) -> IntentEvaluation:
        entered.add(name)
        received.append(intent)
        if len(entered) == 4:
            all_entered.set()
        await release.wait()
        return _approval()

    async def chairman(_intent: Intent) -> ChairmanDecision:
        entered.add("chairman")
        if len(entered) == 4:
            all_entered.set()
        await release.wait()
        return ChairmanDecision(threshold="unanimous", reasoning="all members required")

    for member_id in ("m1", "m2", "m3"):
        _add_member(
            service,
            member_id,
            lambda intent, member_id=member_id: wait_at_latch(member_id, intent),
        )
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    pending = asyncio.create_task(service.propose_intent(_proposal("latch")))
    await asyncio.wait_for(all_entered.wait(), timeout=1)

    assert entered == {"chairman", "m1", "m2", "m3"}
    assert len({id(intent) for intent in received}) == 1
    assert service.council.get_active_workflows() == []

    release.set()
    result = await pending
    assert result.state == "approved"
    assert [vote.member_id for vote in result.council_members] == ["m1", "m2", "m3"]


@pytest.mark.asyncio
async def test_code_review_finishes_before_parallel_fan_out(monkeypatch):
    service = _service()
    code_review_finished = False

    async def code_review(intent: Intent):
        nonlocal code_review_finished
        await asyncio.sleep(0)
        code_review_finished = True
        return intent, None

    async def chairman(_intent: Intent) -> ChairmanDecision:
        assert code_review_finished
        return ChairmanDecision(threshold="unanimous")

    async def member(_intent: Intent) -> IntentEvaluation:
        assert code_review_finished
        return _approval()

    monkeypatch.setattr(service, "_run_code_review", code_review)
    for member_id in ("m1", "m2", "m3"):
        _add_member(service, member_id, member)
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    result = await service.propose_intent(_proposal("code review ordering"))
    assert result.state == "approved"


@pytest.mark.asyncio
async def test_legacy_switch_preserves_chairman_submit_member_order():
    service = _service(parallel=False)
    order: list[str] = []

    async def chairman(_intent: Intent) -> ChairmanDecision:
        order.append("chairman")
        return ChairmanDecision(threshold="unanimous")

    async def member(_intent: Intent) -> IntentEvaluation:
        order.append("member")
        return _approval()

    for member_id in ("m1", "m2", "m3"):
        _add_member(service, member_id, member)
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]
    original_submit = service.council.submit_intent

    def recording_submit(*args: Any, **kwargs: Any):
        order.append("submit")
        return original_submit(*args, **kwargs)

    service.council.submit_intent = recording_submit  # type: ignore[method-assign]
    result = await service.propose_intent(_proposal("legacy"))

    assert result.state == "approved"
    assert order[0:2] == ["chairman", "submit"]
    assert order[2:] == ["member", "member", "member"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("threshold", "decisions", "expected"),
    [
        ("quorum", ["approve", "approve", "deny"], "approved"),
        ("unanimous", ["approve", "approve", "deny"], "denied"),
    ],
)
async def test_parallel_commit_applies_chairman_threshold_before_tally(
    threshold: str,
    decisions: list[str],
    expected: str,
):
    service = _service()

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold=threshold)

    for index, decision in enumerate(decisions):

        async def evaluate(_intent: Intent, decision: str = decision) -> IntentEvaluation:
            return _approval(decision)

        _add_member(service, f"m{index}", evaluate)
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    result = await service.propose_intent(_proposal(threshold))
    workflow = service.council.get_workflow(result.intent_id)

    assert result.state == expected
    assert workflow is not None and workflow.vote_record is not None
    assert workflow.metadata["review_threshold"] == threshold
    assert workflow.vote_record.required_weight == (2 if threshold == "quorum" else 3)


@pytest.mark.asyncio
async def test_chairman_denial_cancels_members_and_discards_completed_results(monkeypatch):
    service = _service()
    entered: set[str] = set()
    all_entered = asyncio.Event()
    cancelled: set[str] = set()

    async def member(_intent: Intent, member_id: str) -> IntentEvaluation:
        entered.add(member_id)
        if len(entered) == 3:
            all_entered.set()
        if member_id == "m1":
            return _approval()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.add(member_id)
            raise
        raise AssertionError("member cancellation latch unexpectedly released")

    for member_id in ("m1", "m2", "m3"):
        _add_member(
            service,
            member_id,
            lambda intent, member_id=member_id: member(intent, member_id),
        )

    async def deny(**_kwargs: Any) -> ChairmanPreAuthDecision:
        await all_entered.wait()
        return ChairmanPreAuthDecision(
            authorized=False,
            reasoning="permission gate denied",
            missing_permissions=["shell.execute"],
        )

    async def unused(_intent: Intent) -> ChairmanDecision:
        raise AssertionError("authenticated authorize must use pre_authorize")

    service._chairman = FakeChairman(unused, deny)  # type: ignore[assignment]
    identity = AgentIdentity(
        agent_id="agent-1",
        display_name="Agent",
        permissions={permission.value for permission in PermissionScope},
        councils={service.council_id},
    )

    async def resolve(*_args: Any, **_kwargs: Any):
        return identity, ""

    monkeypatch.setattr(service, "_resolve_request_agent", resolve)
    result = await service.authorize(
        AuthorizeInput(
            auth_token="token",
            agent_id="agent-1",
            command="/bin/ls /tmp",
            working_directory="/tmp",
            description="Inspect temporary state before an authorized action",
            target_resource="/tmp",
            justification="Test chairman denial cleanup",
        )
    )

    assert result.status == "denied"
    assert cancelled == {"m2", "m3"}
    assert service.council.get_workflow(result.decision_id) is None
    assert service.council._submission_preflights == {}


@pytest.mark.asyncio
async def test_unexpected_chairman_exception_is_sanitized_and_drains_members():
    service = _service()
    members_entered = asyncio.Event()
    entered = 0
    cancelled: set[str] = set()

    async def member(_intent: Intent, member_id: str) -> IntentEvaluation:
        nonlocal entered
        entered += 1
        if entered == 3:
            members_entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.add(member_id)
            raise
        raise AssertionError("member cancellation latch unexpectedly released")

    for member_id in ("m1", "m2", "m3"):
        _add_member(
            service,
            member_id,
            lambda intent, member_id=member_id: member(intent, member_id),
        )

    async def chairman(_intent: Intent) -> ChairmanDecision:
        await members_entered.wait()
        raise RuntimeError("provider secret must not escape")

    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]
    result = await service.propose_intent(_proposal("chairman exception"))

    assert not result.success
    assert result.error == "Chairman evaluation failed"
    assert "provider secret" not in result.error
    assert cancelled == {"m1", "m2", "m3"}
    assert service.council.get_workflow(result.intent_id) is None
    assert service.council._submission_preflights == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("chairman_outcome", ["deny", "error"])
async def test_late_chairman_exit_reports_completed_members_as_discarded(chairman_outcome):
    service = _service()
    members_finished = asyncio.Event()
    finished = 0

    async def member(_intent: Intent) -> IntentEvaluation:
        nonlocal finished
        finished += 1
        if finished == 3:
            members_finished.set()
        return _approval()

    for member_id in ("m1", "m2", "m3"):
        _add_member(service, member_id, member)

    async def chairman_call() -> ChairmanPreAuthDecision:
        await members_finished.wait()
        await asyncio.sleep(0.05)
        if chairman_outcome == "error":
            raise RuntimeError("late chairman failure")
        return ChairmanPreAuthDecision(authorized=False, reasoning="late denial")

    intent = Intent.create(
        agent_id="agent-1",
        action_type="system.noop",
        description=f"Verify completed member telemetry after chairman {chairman_outcome}",
        target_resource="/tmp/telemetry",
        justification="Keep overlapping stage telemetry truthful",
    )
    stages: dict[str, float] = {}
    intervals: list[dict[str, Any]] = []
    actors: list[dict[str, Any]] = []
    started = time.perf_counter()
    pending = service._run_parallel_initial_calls(
        intent,
        chairman_call,
        lambda decision: decision.authorized,
        total_start=started,
        stages=stages,
        stage_intervals=intervals,
        actors=actors,
    )

    if chairman_outcome == "error":
        with pytest.raises(RuntimeError, match="late chairman failure"):
            await pending
    else:
        decision, evaluations = await pending
        assert decision.authorized is False
        assert evaluations is None

    member_interval = next(
        interval for interval in intervals if interval["name"] == "member_evaluation"
    )
    member_actors = [actor for actor in actors if actor["role"] == "council_member"]
    max_actor_ms = max(actor["duration_ms"] for actor in member_actors)

    assert len(member_actors) == 3
    assert member_interval["status"] == "discarded"
    assert member_interval["duration_ms"] == pytest.approx(stages["member_evaluation"], abs=0.1)
    assert max_actor_ms <= member_interval["duration_ms"]
    assert member_interval["duration_ms"] <= stages["parallel_review_wall"]
    assert member_interval["duration_ms"] < stages["chairman"]


@pytest.mark.asyncio
async def test_member_exception_aborts_review_and_keeps_sibling_votes():
    service = _service()

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold="unanimous")

    async def raises(_intent: Intent) -> IntentEvaluation:
        raise RuntimeError("member unavailable")

    _add_member(service, "m1", lambda _intent: asyncio.sleep(0, result=_approval()))
    _add_member(service, "m2", raises)
    _add_member(service, "m3", lambda _intent: asyncio.sleep(0, result=_approval()))
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    result = await service.propose_intent(_proposal("member exception"))
    by_member = {vote.member_id: vote for vote in result.council_members}

    assert not result.success
    assert result.state == "failed"
    assert "m2" not in by_member
    assert by_member["m1"].decision == by_member["m3"].decision == "approve"


@pytest.mark.asyncio
async def test_invalid_member_result_fails_closed_without_orphaning_siblings():
    service = _service()

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold="unanimous")

    async def invalid(_intent: Intent) -> Any:
        return None

    _add_member(service, "m1", invalid)
    _add_member(service, "m2", lambda _intent: asyncio.sleep(0.01, result=_approval()))
    _add_member(service, "m3", lambda _intent: asyncio.sleep(0.01, result=_approval()))
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    before = asyncio.all_tasks()
    result = await service.propose_intent(_proposal("invalid member result"))
    by_member = {vote.member_id: vote for vote in result.council_members}

    assert not result.success
    assert result.state == "failed"
    assert "m1" not in by_member
    assert by_member["m2"].decision == by_member["m3"].decision == "approve"
    # Compare task sets rather than matching a private qualname: renaming the
    # member helper would silently make a name-based filter match nothing and
    # let an orphaned task through.
    await service.aclose_workflows()
    leaked = {
        task
        for task in asyncio.all_tasks() - before
        if task is not asyncio.current_task() and not task.done()
    }
    assert not leaked, f"orphaned member tasks: {leaked}"


@pytest.mark.asyncio
async def test_policy_deny_short_circuits_parallel_calls_and_keeps_audit_stable():
    calls: dict[bool, list[str]] = {False: [], True: []}
    payloads: dict[bool, dict[str, Any]] = {}
    ledger_types: dict[bool, list[str]] = {}

    for parallel in (False, True):
        service = _service(parallel=parallel)
        records: list[dict[str, Any]] = []
        service._telemetry.publish_later = records.append

        async def chairman(_intent: Intent, *, parallel: bool = parallel) -> ChairmanDecision:
            calls[parallel].append("chairman")
            return ChairmanDecision(
                threshold="quorum",
                reasoning="unused after deterministic policy denial",
                risk_level="high",
            )

        async def member(_intent: Intent, *, parallel: bool = parallel) -> IntentEvaluation:
            calls[parallel].append("member")
            return _approval()

        for member_id in ("m1", "m2", "m3"):
            _add_member(service, member_id, member)
        service._chairman = FakeChairman(chairman)  # type: ignore[assignment]
        service.council._policy_engine.add_rule(
            PolicyRule(
                rule_id="deny-parallel-test",
                name="Deny parallel test commands",
                priority=0,
                action_types={"system.exec"},
                decision=DecisionType.DENY,
            )
        )

        result = await service.propose_intent(_proposal(f"policy deny {parallel}"))
        assert not result.success
        assert result.state == "denied"
        assert len(records) == 1
        assert records[0]["outcome"] == "denied"
        assert records[0]["error_class"] != "upstream"
        assert service.council._submission_preflights == {}
        review_entries = [
            entry
            for sequence in range(service.council.ledger.length())
            if (entry := service.council.ledger.get(sequence)) is not None
            and entry.entry_type.value == "intent_review_recorded"
        ]
        assert len(review_entries) == 1
        payloads[parallel] = review_entries[0].payload
        ledger_types[parallel] = [
            entry.entry_type.value
            for sequence in range(service.council.ledger.length())
            if (entry := service.council.ledger.get(sequence)) is not None
        ]

    assert calls[False] == ["chairman"]
    assert calls[True] == []
    assert ledger_types[False] == ledger_types[True]
    for key in ("policy_evaluation", "quorum"):
        assert payloads[False][key] == payloads[True][key]
    for key in ("state", "decision", "denial_reason"):
        assert payloads[False]["final"][key] == payloads[True]["final"][key]
    assert payloads[False]["chairman"] == payloads[True]["chairman"] == {}


@pytest.mark.asyncio
async def test_authorize_policy_deny_has_zero_llm_calls_and_audit_inclusive_total(monkeypatch):
    service = _service()
    calls: list[str] = []
    records: list[dict[str, Any]] = []
    service._telemetry.publish_later = records.append

    async def chairman(_intent: Intent) -> ChairmanDecision:
        calls.append("chairman")
        return ChairmanDecision(threshold="unanimous")

    async def member(_intent: Intent) -> IntentEvaluation:
        calls.append("member")
        return _approval()

    for member_id in ("m1", "m2", "m3"):
        _add_member(service, member_id, member)
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]
    service.council._policy_engine.add_rule(
        PolicyRule(
            rule_id="deny-parallel-authorize",
            name="Deny parallel authorize commands",
            priority=0,
            action_types={"system.exec"},
            decision=DecisionType.DENY,
        )
    )
    original_record = service._record_consolidated_review

    async def delayed_record(*args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(0.05)
        await original_record(*args, **kwargs)

    monkeypatch.setattr(service, "_record_consolidated_review", delayed_record)
    started = time.perf_counter()
    result = await service.authorize(
        AuthorizeInput(
            agent_id="agent-1",
            command="/bin/ls /tmp",
            working_directory="/tmp",
            description="Inspect temporary state for policy denial",
            target_resource="/tmp",
            justification="Verify authorize short-circuit telemetry",
        )
    )
    wall_ms = (time.perf_counter() - started) * 1000

    assert result.status == "denied"
    assert calls == []
    assert service.council._submission_preflights == {}
    assert records[-1]["stages"]["total"] >= 50
    # Telemetry rounds to 0.1 ms, so allow half a rounding unit.
    assert records[-1]["stages"]["total"] <= wall_ms + 0.05


@pytest.mark.asyncio
async def test_caller_cancellation_drains_children_and_releases_reservation():
    service = _service()
    all_entered = asyncio.Event()
    entered = 0
    cancelled: set[str] = set()

    async def wait_forever(name: str) -> None:
        nonlocal entered
        entered += 1
        if entered == 4:
            all_entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.add(name)
            raise

    async def chairman(_intent: Intent) -> ChairmanDecision:
        await wait_forever("chairman")
        raise AssertionError("unreachable")

    async def member(_intent: Intent, member_id: str) -> IntentEvaluation:
        await wait_forever(member_id)
        raise AssertionError("unreachable")

    for member_id in ("m1", "m2", "m3"):
        _add_member(
            service,
            member_id,
            lambda intent, member_id=member_id: member(intent, member_id),
        )
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    pending = asyncio.create_task(service.propose_intent(_proposal("caller cancellation")))
    await asyncio.wait_for(all_entered.wait(), timeout=1)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    assert cancelled == {"chairman", "m1", "m2", "m3"}
    assert service.council._submission_preflights == {}
    assert service.council.get_active_workflows() == []


@pytest.mark.asyncio
async def test_concurrent_preflights_cannot_race_past_pending_cap():
    service = _service()
    service.council.config.max_pending_intents = 1
    first = Intent.create(
        agent_id="agent-1",
        action_type="system.noop",
        description="First concurrent preflight reservation",
        target_resource="/tmp/first",
        justification="Verify serialized admission",
    )
    second = Intent.create(
        agent_id="agent-1",
        action_type="system.noop",
        description="Second concurrent preflight reservation",
        target_resource="/tmp/second",
        justification="Verify serialized admission",
    )

    results = await asyncio.gather(
        service._preflight_intent(first),
        service._preflight_intent(second),
    )

    assert sum(result.success for result in results) == 1
    assert sum(result.error == "Maximum pending intents exceeded" for result in results) == 1
    admitted = next(result.preflight for result in results if result.success)
    assert admitted is not None
    await service._release_preflight_safely(admitted)


@pytest.mark.asyncio
async def test_concurrent_commits_keep_legacy_ledger_groups_serialized():
    service = _service()
    service.council.config.consolidated_review_audit = False
    service.council._quorum_manager._record_audit_entries = True
    entered = 0
    both_reviews_ready = asyncio.Event()
    release = asyncio.Event()

    async def wait_for_both_reviews(_intent: Intent) -> IntentEvaluation:
        nonlocal entered
        entered += 1
        if entered == 8:  # two chairmen plus three members per request
            both_reviews_ready.set()
        await release.wait()
        return _approval()

    async def chairman(intent: Intent) -> ChairmanDecision:
        await wait_for_both_reviews(intent)
        return ChairmanDecision(threshold="unanimous")

    for member_id in ("m1", "m2", "m3"):
        _add_member(service, member_id, wait_for_both_reviews)
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    requests = [
        asyncio.create_task(service.propose_intent(_proposal("concurrent-a"))),
        asyncio.create_task(service.propose_intent(_proposal("concurrent-b"))),
    ]
    await asyncio.wait_for(both_reviews_ready.wait(), timeout=1)
    release.set()
    results = await asyncio.gather(*requests)
    assert all(result.state == "approved" for result in results)

    entries = [
        entry
        for sequence in range(1, service.council.ledger.length())
        if (entry := service.council.ledger.get(sequence)) is not None
    ]
    expected_types = [
        "intent_submitted",
        "intent_evaluated",
        "quorum_vote",
        "quorum_vote",
        "quorum_vote",
        "quorum_vote",
        "decision_made",
    ]
    assert [entry.entry_type.value for entry in entries] == expected_types * 2
    for offset in (0, len(expected_types)):
        group = entries[offset : offset + len(expected_types)]
        intent_ids = {entry.payload["intent_id"] for entry in group}
        assert len(intent_ids) == 1
        assert group[2].payload["action"] == "opened"
        assert [entry.payload["voter_id"] for entry in group[3:6]] == ["m1", "m2", "m3"]


@pytest.mark.asyncio
async def test_parallel_authorize_records_one_review_before_writ_mint(tmp_path, monkeypatch):
    service = _service(council_key_path=str(tmp_path))
    review_existed_at_mint = False
    original_mint_writ = WritFactory.mint_writ

    async def mint_after_review(factory: WritFactory, *args: Any, **kwargs: Any):
        nonlocal review_existed_at_mint
        review_existed_at_mint = (
            sum(
                entry is not None and entry.entry_type.value == "intent_review_recorded"
                for sequence in range(service.council.ledger.length())
                if (entry := service.council.ledger.get(sequence)) is not None
            )
            == 1
        )
        return await original_mint_writ(factory, *args, **kwargs)

    monkeypatch.setattr(WritFactory, "mint_writ", mint_after_review)

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(
            threshold="unanimous",
            reasoning="Require every member",
            risk_level="high",
        )

    async def member(_intent: Intent) -> IntentEvaluation:
        return _approval()

    for member_id in ("m1", "m2", "m3"):
        _add_member(service, member_id, member)
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    result = await service.authorize(
        AuthorizeInput(
            agent_id="agent-1",
            command="/bin/ls /tmp",
            working_directory="/tmp",
            description="Inspect temporary state before minting a writ",
            target_resource="/tmp",
            justification="Verify review audit ordering",
        )
    )

    assert result.status == "approved", (result.error, result.guidance)
    entries = [
        entry
        for sequence in range(service.council.ledger.length())
        if (entry := service.council.ledger.get(sequence)) is not None
    ]
    review_indexes = [
        index
        for index, entry in enumerate(entries)
        if entry.entry_type.value == "intent_review_recorded"
    ]
    assert len(review_indexes) == 1
    assert review_existed_at_mint is True
    review = entries[review_indexes[0]].payload
    assert review["chairman"]["threshold"] == "unanimous"
    assert review["policy_evaluation"]["decision"] == "require_approval"
    assert review["quorum"]["required_weight"] == 3
    assert [vote["member_id"] for vote in review["quorum"]["member_votes"]] == [
        "m1",
        "m2",
        "m3",
    ]


@pytest.mark.asyncio
async def test_preflight_and_release_are_atomic_loop_transitions():
    service = _service()
    owner = threading.get_ident()
    original = service.council.preflight_intent

    def checked(*args, **kwargs):
        assert threading.get_ident() == owner
        return original(*args, **kwargs)

    service.council.preflight_intent = checked
    intent = Intent.create(
        agent_id="agent-1",
        action_type="system.noop",
        description="Loop owner",
        target_resource="test-resource",
        justification="Check reservation ownership",
    )
    result = await service._preflight_intent(intent)
    assert result.success and result.preflight is not None
    await service._release_preflight_safely(result.preflight)
    assert not service.council._submission_preflights
    await service.aclose_workflows()


@pytest.mark.asyncio
async def test_commit_state_stays_on_loop_while_audit_runs_off_loop():
    service = _service()
    owner = threading.get_ident()
    original_submit = service.council.submit_intent
    original_append = service._append_review_entry
    seen = []

    def checked_submit(*args, **kwargs):
        assert threading.get_ident() == owner
        seen.append("submit")
        return original_submit(*args, **kwargs)

    def checked_append(*args, **kwargs):
        assert threading.get_ident() != owner
        seen.append("audit")
        return original_append(*args, **kwargs)

    service.council.submit_intent = checked_submit
    service._append_review_entry = checked_append
    _add_member(service, "m1", lambda intent: asyncio.sleep(0, result=_approval()))
    result = await service.propose_intent(_proposal("owner"))
    assert result.success and seen == ["submit", "audit"]
    assert not service.council._active_reviews
    await service.aclose_workflows()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["propose", "authorize"])
async def test_commit_exception_releases_unconsumed_preflight(monkeypatch, operation):
    service = _service()
    completed: set[str] = set()

    async def chairman(_intent: Intent) -> ChairmanDecision:
        completed.add("chairman")
        return ChairmanDecision(threshold="unanimous")

    async def member(_intent: Intent, member_id: str) -> IntentEvaluation:
        completed.add(member_id)
        return _approval()

    for member_id in ("m1", "m2", "m3"):
        _add_member(
            service,
            member_id,
            lambda intent, member_id=member_id: member(intent, member_id),
        )
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    def failing_submit(*_args: Any, **_kwargs: Any):
        raise RuntimeError("plain commit failure")

    monkeypatch.setattr(service.council, "submit_intent", failing_submit)

    with pytest.raises(RuntimeError, match="plain commit failure"):
        if operation == "propose":
            await service.propose_intent(_proposal("plain commit failure"))
        else:
            await service.authorize(
                AuthorizeInput(
                    agent_id="agent-1",
                    command="/bin/ls /tmp",
                    working_directory="/tmp",
                    description="Fail an authorization during council commit",
                    target_resource="/tmp",
                    justification="Verify commit exceptions release admission capacity",
                )
            )

    assert completed == {"chairman", "m1", "m2", "m3"}
    assert service.council._submission_preflights == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["propose", "authorize"])
@pytest.mark.parametrize("failing_step", ["cast_member_vote", "finalize_intent_review"])
async def test_commit_failure_after_submit_leaves_no_orphaned_review(
    monkeypatch, operation, failing_step
):
    """A failure *after* submit_intent must not strand a capacity-holding workflow.

    submit_intent has already consumed the preflight, created the workflow and
    opened the vote by this point, so releasing the reservation cannot undo it.
    Without explicit failed-state cleanup the workflow stays non-terminal forever,
    holding an admission slot while carrying no decision and no consolidated audit.
    """
    service = _service()
    # A single pending slot makes the capacity leak observable: if the orphan
    # survives, the next preflight is refused.
    service.council.config.max_pending_intents = 1

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold="unanimous")

    async def member(_intent: Intent) -> IntentEvaluation:
        return _approval()

    for member_id in ("m1", "m2", "m3"):
        _add_member(service, member_id, member)

    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    def failing(*_args: Any, **_kwargs: Any):
        raise RuntimeError(f"{failing_step} exploded")

    monkeypatch.setattr(service.council, failing_step, failing)

    with pytest.raises(RuntimeError, match=f"{failing_step} exploded"):
        if operation == "propose":
            await service.propose_intent(_proposal("post-submit commit failure"))
        else:
            await service.authorize(
                AuthorizeInput(
                    agent_id="agent-1",
                    command="/bin/ls /tmp",
                    working_directory="/tmp",
                    description="Fail after the council commit has mutated state",
                    target_resource="/tmp",
                    justification="Verify post-submit failures release admission capacity",
                )
            )

    # The preflight was consumed by submit_intent, not leaked back.
    assert service.council._submission_preflights == {}

    # The workflow exists but is terminal, so it no longer holds an admission slot.
    workflows = service.council.get_active_workflows()
    assert workflows == [], f"orphaned non-terminal workflow: {workflows}"
    assert service.council._pending_and_reserved_count() == 0

    # No dangling open vote is left behind for the aborted review.
    assert service.council._quorum_manager.get_pending_votes() == []

    # Capacity is genuinely reusable: a fresh preflight is admitted.
    recovered = service.council.preflight_intent(
        Intent.create(
            agent_id="agent-1",
            action_type="system.noop",
            description="Admission capacity recovered after an aborted commit",
            target_resource="/tmp",
            justification="Verify the aborted review freed its pending slot",
        )
    )
    assert recovered.success, recovered.error


@pytest.mark.asyncio
@pytest.mark.parametrize("consolidated", [False, True], ids=["legacy-audit", "consolidated-audit"])
async def test_aborted_commit_records_a_terminal_audit_entry(monkeypatch, consolidated):
    """An aborted review must not leave the ledger without a terminal record.

    In legacy mode the submission, evaluation and opened vote are already on the
    chain, so the review needs its closing DECISION_MADE. In consolidated mode the
    single INTENT_REVIEW_RECORDED row is the whole audit trail for the review, so
    without it the abort would leave no record at all.
    """
    service = _service()
    service.council.config.consolidated_review_audit = consolidated
    service.council._quorum_manager._record_audit_entries = not consolidated

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold="unanimous")

    async def member(_intent: Intent) -> IntentEvaluation:
        return _approval()

    for member_id in ("m1", "m2", "m3"):
        _add_member(service, member_id, member)
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    def failing(*_args: Any, **_kwargs: Any):
        raise RuntimeError("finalize exploded")

    monkeypatch.setattr(service.council, "finalize_intent_review", failing)

    with pytest.raises(RuntimeError, match="finalize exploded"):
        await service.propose_intent(_proposal("aborted audit"))

    entries = [
        entry
        for sequence in range(service.council.ledger.length())
        if (entry := service.council.ledger.get(sequence)) is not None
    ]

    if consolidated:
        reviews = [e for e in entries if e.entry_type.value == "intent_review_recorded"]
        assert len(reviews) == 1
        payload = reviews[0].payload
        assert payload["final"]["decision"] == "aborted"
        assert payload["final"]["state"] == "failed"
        assert "RuntimeError" in payload["final"]["denial_reason"]
        assert payload["request_type"] == "propose"
        assert payload["intent_id"]
        # The partial ballots that were cast before the failure are retained.
        assert payload["quorum"].get("votes")
    else:
        decisions = [e for e in entries if e.entry_type.value == "decision_made"]
        assert len(decisions) == 1, [e.entry_type.value for e in entries]
        assert decisions[0].payload["outcome"] == "aborted"
        # The terminal entry is the last word on this review.
        assert entries[-1].entry_type.value == "decision_made"


class _CommitInterrupt(BaseException):
    """A BaseException that is not an Exception, like KeyboardInterrupt."""


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_step", ["cast_member_vote", "finalize_intent_review"])
async def test_base_exception_after_submit_still_aborts_the_review(monkeypatch, failing_step):
    """Cleanup must run for every exit after submit_intent, not just Exception.

    submit_intent has consumed the preflight and opened the vote by this point,
    so the callers' preflight release is a no-op. A BaseException that skipped
    the abort would strand the workflow in AWAITING_APPROVAL, holding an
    admission slot with an open vote and no terminal audit record.
    """
    service = _service()
    service.council.config.max_pending_intents = 1
    service.council.config.consolidated_review_audit = True
    service.council._quorum_manager._record_audit_entries = False

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold="unanimous")

    async def member(_intent: Intent) -> IntentEvaluation:
        return _approval()

    for member_id in ("m1", "m2", "m3"):
        _add_member(service, member_id, member)
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    def failing(*_args: Any, **_kwargs: Any):
        raise _CommitInterrupt("interrupted mid-commit")

    monkeypatch.setattr(service.council, failing_step, failing)

    with pytest.raises(_CommitInterrupt):
        await service.propose_intent(_proposal("base exception during commit"))

    assert service.council._submission_preflights == {}
    workflows = service.council.get_active_workflows()
    assert workflows == [], f"orphaned non-terminal workflow: {workflows}"
    assert service.council._pending_and_reserved_count() == 0
    assert service.council._quorum_manager.get_pending_votes() == []

    reviews = [
        entry
        for sequence in range(service.council.ledger.length())
        if (entry := service.council.ledger.get(sequence)) is not None
        and entry.entry_type.value == "intent_review_recorded"
    ]
    assert len(reviews) == 1
    assert reviews[0].payload["final"]["decision"] == "aborted"

    recovered = service.council.preflight_intent(
        Intent.create(
            agent_id="agent-1",
            action_type="system.noop",
            description="Admission capacity recovered after an interrupted commit",
            target_resource="/tmp",
            justification="Verify the aborted review freed its pending slot",
        )
    )
    assert recovered.success, recovered.error


@pytest.mark.asyncio
async def test_failed_abort_audit_still_releases_admission_capacity(monkeypatch):
    """A failing abort-audit append must not cost the admission slot.

    In legacy audit mode abort_vote appends the terminal DECISION_MADE entry.
    That append runs inside the cleanup, so if it raises before the workflow is
    transitioned the review stays AWAITING_APPROVAL and holds its slot forever —
    the audit write becoming the reason capacity is never returned.
    """
    service = _service()
    service.council.config.max_pending_intents = 1
    # Legacy audit: the aborted DECISION_MADE append is the one under test.
    service.council.config.consolidated_review_audit = False
    service.council._quorum_manager._record_audit_entries = True

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold="unanimous")

    async def member(_intent: Intent) -> IntentEvaluation:
        return _approval()

    for member_id in ("m1", "m2", "m3"):
        _add_member(service, member_id, member)
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    def failing_finalize(*_args: Any, **_kwargs: Any):
        raise RuntimeError("finalize exploded")

    monkeypatch.setattr(service.council, "finalize_intent_review", failing_finalize)

    # Fail *only* the aborted DECISION_MADE append, leaving every other ledger
    # write working, so the test pins this path and not ledger failure generally.
    real_append = service.council.ledger.append

    def selective_append(*args: Any, **kwargs: Any):
        payload = kwargs.get("payload") or {}
        if payload.get("outcome") == "aborted":
            raise RuntimeError("ledger unavailable for the abort audit")
        return real_append(*args, **kwargs)

    monkeypatch.setattr(service.council.ledger, "append", selective_append)

    # The caller must learn why the *commit* failed, not why the tidy-up
    # afterwards did. Matching the message (both are RuntimeError) is what makes
    # a substituted cleanup error detectable.
    with pytest.raises(RuntimeError, match="finalize exploded"):
        await service.propose_intent(_proposal("abort audit failure"))

    # And the slot must come back regardless.
    workflows = service.council.get_active_workflows()
    assert workflows == [], f"orphaned non-terminal workflow: {workflows}"
    assert service.council._pending_and_reserved_count() == 0
    assert service.council._submission_preflights == {}

    recovered = service.council.preflight_intent(
        Intent.create(
            agent_id="agent-1",
            action_type="system.noop",
            description="Admission capacity recovered after a failed abort audit",
            target_resource="/tmp",
            justification="Verify a failed audit append does not cost the slot",
        )
    )
    assert recovered.success, recovered.error


@pytest.mark.asyncio
@pytest.mark.parametrize("consolidated", [False, True], ids=["legacy-audit", "consolidated-audit"])
async def test_interrupt_during_abort_propagates_and_still_frees_capacity(
    monkeypatch, consolidated
):
    """An interrupt during cleanup is not traded for the commit error.

    Swallowing a BaseException here to re-raise the commit failure would discard
    an operator's Ctrl-C and let the process continue, so the interrupt wins.
    Nothing is lost by that: Python chains the commit failure as __context__, and
    the workflow still terminalizes because abort_intent_review does it in a
    finally, so the admission slot comes back either way.
    """
    service = _service()
    service.council.config.max_pending_intents = 1
    service.council.config.consolidated_review_audit = consolidated
    service.council._quorum_manager._record_audit_entries = not consolidated

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold="unanimous")

    async def member(_intent: Intent) -> IntentEvaluation:
        return _approval()

    for member_id in ("m1", "m2", "m3"):
        _add_member(service, member_id, member)
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    def failing_finalize(*_args: Any, **_kwargs: Any):
        raise RuntimeError("finalize exploded")

    monkeypatch.setattr(service.council, "finalize_intent_review", failing_finalize)

    target = "intent_review_recorded" if consolidated else "aborted"
    real_append = service.council.ledger.append

    def interrupting_append(*args: Any, **kwargs: Any):
        payload = kwargs.get("payload") or {}
        entry_type = kwargs.get("entry_type")
        hit = (
            getattr(entry_type, "value", "") == target
            if consolidated
            else payload.get("outcome") == target
        )
        if hit:
            raise _CommitInterrupt("interrupted during the abort audit")
        return real_append(*args, **kwargs)

    monkeypatch.setattr(service.council.ledger, "append", interrupting_append)

    with pytest.raises(_CommitInterrupt) as excinfo:
        await service.propose_intent(_proposal("interrupted abort"))

    # The commit failure is preserved on the chain rather than discarded.
    assert isinstance(excinfo.value.__context__, RuntimeError)
    assert "finalize exploded" in str(excinfo.value.__context__)

    # And capacity still comes back, because terminalization is in a finally.
    workflows = service.council.get_active_workflows()
    assert workflows == [], f"orphaned non-terminal workflow: {workflows}"
    assert service.council._pending_and_reserved_count() == 0
    assert service.council._submission_preflights == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["propose", "authorize"])
async def test_missing_parallel_evaluations_fails_closed(monkeypatch, operation):
    service = _service()
    records: list[dict[str, Any]] = []
    service._telemetry.publish_later = records.append

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold="unanimous")

    async def missing_evaluations(*_args: Any, **_kwargs: Any):
        return ChairmanDecision(threshold="unanimous"), None

    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]
    monkeypatch.setattr(service, "_run_parallel_initial_calls", missing_evaluations)

    if operation == "propose":
        result = await service.propose_intent(_proposal("missing evaluations"))
        assert result.success is False
    else:
        result = await service.authorize(
            AuthorizeInput(
                agent_id="agent-1",
                command="/bin/ls /tmp",
                working_directory="/tmp",
                description="Authorize without member evaluations",
                target_resource="/tmp",
                justification="Verify missing evaluations fail closed",
            )
        )
        assert result.status == "error"

    assert result.error == "Council review produced no member evaluations"
    assert records[-1]["outcome"] == "error"
    assert service.council._submission_preflights == {}


@pytest.mark.asyncio
async def test_authorize_cancellation_during_debate_drains_final_audit():
    service = _service()
    calls: dict[str, int] = {member_id: 0 for member_id in ("m1", "m2", "m3")}
    debate_entered = asyncio.Event()
    release_debate = asyncio.Event()
    debating = 0

    async def member(_intent: Intent, member_id: str) -> IntentEvaluation:
        nonlocal debating
        calls[member_id] += 1
        if calls[member_id] == 1:
            return _approval("deny" if member_id == "m3" else "approve")
        debating += 1
        if debating == 3:
            debate_entered.set()
        await release_debate.wait()
        return _approval()

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold="unanimous")

    async def pre_authorize(**_kwargs: Any) -> ChairmanPreAuthDecision:
        return ChairmanPreAuthDecision(authorized=True, threshold="unanimous")

    for member_id in ("m1", "m2", "m3"):
        _add_member(
            service,
            member_id,
            lambda intent, member_id=member_id: member(intent, member_id),
        )
    service._chairman = FakeChairman(chairman, pre_authorize)  # type: ignore[assignment]

    pending = asyncio.create_task(
        service.authorize(
            AuthorizeInput(
                agent_id="agent-1",
                command="/bin/ls /tmp",
                working_directory="/tmp",
                description="Cancel an authorization during council debate",
                target_resource="/tmp",
                justification="Verify admitted reviews reach final audit",
            ),
            enable_debate=True,
        )
    )
    await asyncio.wait_for(debate_entered.wait(), timeout=1)
    pending.cancel()
    await asyncio.sleep(0)
    assert not pending.done()
    release_debate.set()

    with pytest.raises(asyncio.CancelledError):
        await pending

    workflows = list(service.council._workflows.values())
    assert len(workflows) == 1
    assert workflows[0].state.value == "approved"
    review_entries = [
        entry
        for sequence in range(service.council.ledger.length())
        if (entry := service.council.ledger.get(sequence)) is not None
        and entry.entry_type.value == "intent_review_recorded"
    ]
    assert len(review_entries) == 1
    debate_rounds = review_entries[0].payload["debate_rounds"]
    assert len(debate_rounds) == 2
    assert [vote["decision"] for vote in debate_rounds[0]["votes"]] == [
        "approve",
        "approve",
        "deny",
    ]
    assert [vote["decision"] for vote in debate_rounds[1]["votes"]] == [
        "approve",
        "approve",
        "approve",
    ]
    assert service.council._submission_preflights == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [True, False])
async def test_authorize_keeps_the_denial_history_when_the_audit_record_fails(parallel):
    service = _service(parallel=parallel)
    stored: list[dict[str, Any]] = []

    class Store:
        async def store_intent(self, _intent_id: str, data: dict[str, Any]) -> None:
            stored.append(data)

        async def close(self) -> None:
            pass

    service._durable_store = Store()  # type: ignore[assignment]

    async def audit_down(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("ledger append failed")

    service._record_consolidated_review = audit_down  # type: ignore[method-assign]

    async def member(_intent: Intent, member_id: str) -> IntentEvaluation:
        return _approval("deny" if member_id == "m3" else "approve")

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold="unanimous")

    async def pre_authorize(**_kwargs: Any) -> ChairmanPreAuthDecision:
        return ChairmanPreAuthDecision(authorized=True, threshold="unanimous")

    for member_id in ("m1", "m2", "m3"):
        _add_member(
            service,
            member_id,
            lambda intent, member_id=member_id: member(intent, member_id),
        )
    service._chairman = FakeChairman(chairman, pre_authorize)  # type: ignore[assignment]

    # The audit failure is what the caller sees; the denial history is written first.
    with pytest.raises(RuntimeError, match="ledger append failed"):
        await service.authorize(
            AuthorizeInput(
                agent_id="agent-1",
                command="/bin/ls /tmp",
                working_directory="/tmp",
                description="Deny an authorization while the audit record cannot be written",
                target_resource="/tmp",
                justification="Verify the denial history survives an audit failure",
            )
        )

    assert [(row["agent_id"], row["decision"]) for row in stored] == [("agent-1", "denied")]
    await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [True, False])
async def test_authorize_cancelled_while_storing_a_denial_records_the_denial(parallel):
    service = _service(parallel=parallel)
    storing = asyncio.Event()

    class BlockedStore:
        async def store_intent(self, _intent_id: str, _data: dict[str, Any]) -> None:
            storing.set()
            await asyncio.Event().wait()

        async def close(self) -> None:
            pass

    service._durable_store = BlockedStore()  # type: ignore[assignment]

    async def member(_intent: Intent, member_id: str) -> IntentEvaluation:
        return _approval("deny" if member_id == "m3" else "approve")

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold="unanimous")

    async def pre_authorize(**_kwargs: Any) -> ChairmanPreAuthDecision:
        return ChairmanPreAuthDecision(authorized=True, threshold="unanimous")

    for member_id in ("m1", "m2", "m3"):
        _add_member(
            service,
            member_id,
            lambda intent, member_id=member_id: member(intent, member_id),
        )
    service._chairman = FakeChairman(chairman, pre_authorize)  # type: ignore[assignment]

    pending = asyncio.create_task(
        service.authorize(
            AuthorizeInput(
                agent_id="agent-1",
                command="/bin/ls /tmp",
                working_directory="/tmp",
                description="Cancel an authorization while its denial is stored",
                target_resource="/tmp",
                justification="Verify a denied review keeps its audit record",
            )
        )
    )
    await asyncio.wait_for(storing.wait(), timeout=1)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    (workflow,) = service.council._workflows.values()
    assert workflow.state.value == "denied"
    review_entries = [
        entry
        for sequence in range(service.council.ledger.length())
        if (entry := service.council.ledger.get(sequence)) is not None
        and entry.entry_type.value == "intent_review_recorded"
    ]
    assert len(review_entries) == 1
    payload = review_entries[0].payload
    assert payload["intent_id"] == workflow.intent_id
    assert payload["request_type"] == "authorize"
    assert payload["final"]["state"] == "denied"
    assert payload["final"]["decision"] == "deny"
    assert payload["final"]["denied_at"] is not None
    assert [vote["decision"] for vote in payload["quorum"]["member_votes"]] == [
        "approve",
        "approve",
        "deny",
    ]
    assert payload["chairman"]["threshold"] == "unanimous"
    assert review_entries[0].sequence in workflow.ledger_sequences
    await service.aclose()


@pytest.mark.asyncio
async def test_council_telemetry_records_only_dashboard_metadata(monkeypatch):
    from nomos.mcp_server.app import _RequestSourceMiddleware
    from nomos.service.telemetry import request_source

    service = _service()
    records = []
    monkeypatch.setattr(service._telemetry, "publish_later", records.append)

    async def authenticate(token):
        assert token == "fixture-private-account-token"
        return AgentIdentity("verified-agent", "", {PermissionScope.SHELL_READ.value}, set())

    async def chairman(_intent):
        return ChairmanDecision(
            threshold="quorum", risk_level="high", reasoning="private reasoning"
        )

    async def member(_intent):
        return IntentEvaluation(decision="approve", reasoning="private member response")

    monkeypatch.setattr(service, "_authenticate", authenticate)
    service._chairman = FakeChairman(chairman)
    for member_id in ("m1", "m2", "m3"):
        _add_member(service, member_id, member)

    proposal = _proposal().model_copy(
        update={
            "agent_id": "unverified-agent",
            "auth_token": "fixture-private-account-token",
        }
    )

    async def app(_scope, _receive, _send):
        result = await service.propose_intent(proposal)
        assert result.state == "approved"

    middleware = _RequestSourceMiddleware(app)
    await middleware({"type": "http", "headers": [(b"x-council-source", b"demo")]}, None, None)

    assert request_source.get() == "direct"
    assert len(records) == 1
    assert "fixture-private-account-token" not in str(records)
    assert "private reasoning" not in str(records)
    assert "private member response" not in str(records)
    assert "unverified-agent" not in str(records)
    assert records[0]["decision"]["approval_votes"] == 3
    assert records[0]["agent_authenticated"] is True
    assert records[0]["dashboard"] == {
        "agent_id": "verified-agent",
        "source": "demo",
        "risk_level": "high",
        "threshold": "quorum",
        "approval_votes": 3,
        "denial_votes": 0,
        "requires_human_approval_votes": 0,
        "abstain_votes": 0,
        "changed_votes": 0,
        "debate_rounds": 0,
    }


@pytest.mark.asyncio
async def test_parallel_latency_and_interval_telemetry_reflect_overlap():
    service = _service()
    records: list[dict[str, Any]] = []
    service._telemetry.publish_later = records.append

    async def chairman(_intent: Intent) -> ChairmanDecision:
        await asyncio.sleep(0.06)
        return ChairmanDecision(threshold="unanimous")

    async def member(_intent: Intent) -> IntentEvaluation:
        await asyncio.sleep(0.06)
        return _approval()

    for member_id in ("m1", "m2", "m3"):
        _add_member(service, member_id, member)
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]

    result = await service.propose_intent(_proposal("telemetry"))
    payload = records[-1]

    assert result.state == "approved"
    assert payload["timing_model"] == "overlapping"
    intervals = {interval["name"]: interval for interval in payload["stage_intervals"]}
    assert intervals["chairman"]["overlap_group"] == "initial_review"
    assert intervals["member_evaluation"]["overlap_group"] == "initial_review"
    assert payload["stages"]["parallel_review_wall"] < (
        payload["stages"]["chairman"] + payload["stages"]["member_evaluation"]
    )
    assert payload["stages"]["total"] >= payload["stages"]["parallel_review_wall"]
    review = next(
        entry
        for sequence in range(service.council.ledger.length())
        if (entry := service.council.ledger.get(sequence)) is not None
        and entry.entry_type.value == "intent_review_recorded"
    )
    assert review.payload["timing"]["timing_model"] == "overlapping"
    assert review.payload["timing"]["stage_intervals"] == payload["stage_intervals"]


@pytest.mark.asyncio
async def test_parallel_total_includes_delayed_final_audit(monkeypatch):
    service = _service()
    records: list[dict[str, Any]] = []
    service._telemetry.publish_later = records.append

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold="unanimous")

    async def member(_intent: Intent) -> IntentEvaluation:
        return _approval()

    for member_id in ("m1", "m2", "m3"):
        _add_member(service, member_id, member)
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]
    original_record = service._record_consolidated_review

    async def delayed_record(*args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(0.05)
        await original_record(*args, **kwargs)

    monkeypatch.setattr(service, "_record_consolidated_review", delayed_record)
    started = time.perf_counter()
    result = await service.propose_intent(_proposal("delayed audit telemetry"))
    wall_ms = (time.perf_counter() - started) * 1000

    assert result.state == "approved"
    reported_total_ms = records[-1]["stages"]["total"]
    assert reported_total_ms >= 50
    assert reported_total_ms <= wall_ms + 0.05


@pytest.mark.asyncio
async def test_authorize_publishes_telemetry_when_approval_expires_during_audit(
    tmp_path, monkeypatch
):
    service = _service(council_key_path=str(tmp_path / "keys"))
    records: list[dict[str, Any]] = []
    service._telemetry.publish_later = records.append

    async def chairman(_intent: Intent) -> ChairmanDecision:
        return ChairmanDecision(threshold="unanimous")

    async def member(_intent: Intent) -> IntentEvaluation:
        return _approval()

    _add_member(service, "member", member)
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]
    original_record = service._record_consolidated_review

    async def expire_after_audit(intent: Intent, **kwargs: Any) -> None:
        await original_record(intent, **kwargs)
        workflow = service.council.get_workflow(intent.intent_id)
        assert workflow is not None and workflow.state.value == "approved"
        workflow.metadata["decision_expires_at"] = "2020-01-01T00:00:00+00:00"

    monkeypatch.setattr(service, "_record_consolidated_review", expire_after_audit)
    result = await service.authorize(
        AuthorizeInput(
            **_proposal("approval expires during audit").model_dump(exclude_defaults=True)
        )
    )

    assert result.status == "error"
    assert result.error == "Workflow approval expired before writ mint"
    assert result.writ is None
    assert len(records) == 1
    assert records[0]["intent_id"] == result.decision_id
    assert records[0]["outcome"] == "error"
    assert "total" in records[0]["stages"]


@pytest.mark.asyncio
async def test_parallel_review_collect_excludes_submit_and_tally_time(monkeypatch):
    service = _service()
    records: list[dict[str, Any]] = []
    service._telemetry.publish_later = records.append

    async def chairman(_intent: Intent) -> ChairmanDecision:
        await asyncio.sleep(0.02)
        return ChairmanDecision(threshold="unanimous")

    async def member(_intent: Intent) -> IntentEvaluation:
        await asyncio.sleep(0.02)
        return _approval()

    for member_id in ("m1", "m2", "m3"):
        _add_member(service, member_id, member)
    service._chairman = FakeChairman(chairman)  # type: ignore[assignment]
    original_submit = service.council.submit_intent

    def delayed_submit(*args: Any, **kwargs: Any):
        time.sleep(0.05)
        return original_submit(*args, **kwargs)

    monkeypatch.setattr(service.council, "submit_intent", delayed_submit)
    result = await service.propose_intent(_proposal("review stage boundary"))
    stages = records[-1]["stages"]

    assert result.state == "approved"
    assert stages["submit"] >= 50
    assert stages["review_collect"] < stages["submit"]
    assert stages["review_collect"] >= stages["member_evaluation"]


@pytest.mark.asyncio
async def test_parallel_members_start_while_chairman_is_pending_and_legacy_waits():
    """Parallel review overlaps the chairman with the members; legacy serialises them.

    Asserted structurally rather than by wall clock: the earlier form compared two
    50 ms runs with a 1.5x margin (about 17 ms of slack) and the parallel run went
    first, so it also paid the service's cold start. On a contended CI runner that
    measured "parallel" at 208 ms against "legacy" at 103 ms and failed every PR
    of the afternoon. Here the chairman waits until every member has *started*:
    only a concurrent fan-out can satisfy that, and in legacy mode the members
    cannot start until the chairman has returned. Each member also records
    whether the chairman had already returned when it started, so the legacy
    ordering is asserted directly rather than inferred from the chairman's wait.
    """

    async def run(parallel: bool) -> tuple[bool, list[str], list[bool]]:
        service = _service(parallel=parallel)
        all_members_started = asyncio.Event()
        chairman_returned = asyncio.Event()
        started_ids: list[str] = []
        started_before_chairman_returned: list[bool] = []
        chairman_saw_all_members_start = False

        async def chairman(_intent: Intent) -> ChairmanDecision:
            nonlocal chairman_saw_all_members_start
            try:
                # Generous only as a hang guard for the parallel case; in legacy
                # mode this always times out because the members are not called
                # until the chairman has answered.
                await asyncio.wait_for(all_members_started.wait(), timeout=10 if parallel else 0.2)
                chairman_saw_all_members_start = True
            except TimeoutError:
                chairman_saw_all_members_start = False
            chairman_returned.set()
            return ChairmanDecision(threshold="unanimous")

        def member_for(member_id: str) -> Callable[[Intent], Awaitable[IntentEvaluation]]:
            async def member(_intent: Intent) -> IntentEvaluation:
                started_ids.append(member_id)
                started_before_chairman_returned.append(not chairman_returned.is_set())
                if len(started_ids) == 3:
                    all_members_started.set()
                await asyncio.sleep(0.01)
                return _approval()

            return member

        for member_id in ("m1", "m2", "m3"):
            _add_member(service, member_id, member_for(member_id))
        service._chairman = FakeChairman(chairman)  # type: ignore[assignment]
        result = await service.propose_intent(_proposal(f"overlap-{parallel}"))
        assert result.state == "approved"
        return chairman_saw_all_members_start, started_ids, started_before_chairman_returned

    overlapped, started_ids, early = await run(True)
    assert overlapped, "parallel review must fan members out while the chairman is pending"
    assert sorted(started_ids) == ["m1", "m2", "m3"]
    assert early == [True, True, True], "every member must start before the chairman returns"

    overlapped, started_ids, early = await run(False)
    assert not overlapped, "legacy review must not call members before the chairman returns"
    assert sorted(started_ids) == ["m1", "m2", "m3"]
    assert early == [False, False, False], "no member may start before the chairman returns"
