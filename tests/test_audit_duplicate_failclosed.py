# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Audit idempotency must never turn an unrecorded approval into a writ."""

import asyncio
import copy
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nomos.auth.writ_factory import WritFactory, WritIssuanceEvent
from nomos.config.settings import CouncilSettings
from nomos.crypto.signer_provider import InMemorySigner
from nomos.level_0.crypto import KeyPair
from nomos.level_0.types import CouncilMember
from nomos.level_1.ledger import LedgerAppendError, LedgerEntryType
from nomos.llm.council_agent import IntentEvaluation
from nomos.service.council_service import CouncilService
from nomos.service.schemas import AuthorizeInput
from tests.postgres_test_support import postgres_unavailable_reason
from tests.test_postgres_ledger import pool as pool
from tests.test_writ_factory import _make_intent

_PG_SKIP = postgres_unavailable_reason()


class ReviewConflictError(Exception):
    sqlstate = "23505"

    def __init__(self, constraint="ledger_entries_review_idem_idx"):
        self.diag = SimpleNamespace(constraint_name=constraint)


@pytest.mark.asyncio
async def test_failed_writ_audit_preserves_cancellation_before_signing(monkeypatch):
    service = _approving_service()
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    append = service.council.ledger.append

    def fail_start(entry_type, payload, **kwargs):
        if entry_type is LedgerEntryType.WRIT_ISSUANCE_RECORDED and payload["outcome"] == "started":
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(3):
                raise AssertionError("test did not release the pending audit append")
            raise OSError("audit append failed")
        return append(entry_type, payload, **kwargs)

    monkeypatch.setattr(service.council.ledger, "append", fail_start)
    signer = AsyncMock(wraps=service._writ_signing.sign)
    store = AsyncMock()
    factory = WritFactory(
        signer=service._active_signer(),
        sign_async=signer,
        store=store,
        audit_issuance=service._record_writ_issuance,
    )
    attempt = asyncio.create_task(factory.mint_writ(_make_intent(), "probe", "quorum", [], "low"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        attempt.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(attempt, timeout=3)
        signer.assert_not_awaited()
        store.store_writ.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(attempt, return_exceptions=True)
        await service.aclose()


def _approving_service():
    service = CouncilService(
        CouncilSettings(
            council_id="probe",
            require_auth=False,
            require_council_membership=False,
            members=[],
            llm_backends={},
            council_key_path="",
            ledger_path="",
            storage={"mode": "redis"},
            signing={"provider": "local"},
            redis={"host": ""},
            opa={"enabled": False},
            chairman={"enabled": False},
            code_review={"enabled": False},
            telemetry={"enabled": False, "redis_enabled": False},
        )
    )
    signer = InMemorySigner(KeyPair.generate(key_id="probe"))
    service._signer_provider = signer
    service.council.ledger._signer = signer

    class Member:
        member_id = display_name = "member"
        provider_name = "offline"

        async def evaluate_intent(self, intent):
            return IntentEvaluation(decision="approve", reasoning="offline")

    service._agents = [Member()]
    service.council.register_council_member(CouncilMember("member", "", "Member"))
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["unrelated", "missing", "conflicting", "lookup_failure", "matching"]
)
async def test_authorize_requires_matching_committed_audit(mode, monkeypatch):
    service = _approving_service()
    ledger = service.council.ledger
    before = ledger.length()
    append = ledger.append
    minted = []
    original_mint = WritFactory.mint_writ

    async def record_mint(factory, *args, **kwargs):
        minted.append(True)
        return await original_mint(factory, *args, **kwargs)

    monkeypatch.setattr(WritFactory, "mint_writ", record_mint)

    def conflict(entry_type, payload, **kwargs):
        if entry_type != LedgerEntryType.INTENT_REVIEW_RECORDED:
            return append(entry_type, payload, **kwargs)
        if mode in ("matching", "conflicting"):
            stored = copy.deepcopy(payload)
            if mode == "conflicting":
                stored["final"]["decision"] = "deny"
            append(entry_type, stored, **kwargs)
        constraint = (
            "ledger_entries_pkey" if mode == "unrelated" else "ledger_entries_review_idem_idx"
        )
        raise ReviewConflictError(constraint)

    monkeypatch.setattr(ledger, "append", conflict)
    if mode == "lookup_failure":

        def unavailable(intent_id):
            raise RuntimeError("receipt lookup unavailable")

        monkeypatch.setattr(ledger, "get_review_by_intent", unavailable)

    request = AuthorizeInput(
        council_id="probe",
        agent_id="probe",
        command="pwd",
        working_directory="/workspace",
        description="offline review",
        target_resource="/workspace",
        justification="audit check",
    )
    try:
        if mode == "matching":
            result = await service.authorize(request)
            assert result.status == "approved" and result.writ
            assert len(minted) == 1
            entry = ledger.get_review_by_intent(result.decision_id)
            assert entry is not None and entry.payload["final"]["decision"] == "approve"
            workflow = service.council.get_workflow(result.decision_id)
            assert entry.sequence in workflow.ledger_sequences
        else:
            error = (
                ReviewConflictError
                if mode == "unrelated"
                else (RuntimeError if mode == "lookup_failure" else LedgerAppendError)
            )
            with pytest.raises(error):
                await service.authorize(request)
            assert not minted
        appended = [ledger.get(i).entry_type for i in range(before, ledger.length())]
        expected = []
        if mode in ("matching", "conflicting"):
            expected.append(LedgerEntryType.INTENT_REVIEW_RECORDED)
        if mode == "matching":
            expected.extend([LedgerEntryType.WRIT_ISSUANCE_RECORDED] * 2)
        assert appended == expected
    finally:
        service._ledger_executor.shutdown(wait=True)


@pytest.mark.skipif(_PG_SKIP is not None, reason=_PG_SKIP or "")
@pytest.mark.asyncio
async def test_writ_audit_reconciles_lost_postgres_commit_ack(pool, monkeypatch):
    import psycopg

    from tests.test_postgres_ledger import _chain

    service = _approving_service()
    ledger = _chain(pool, service._active_signer())
    ledger.initialize("test")
    monkeypatch.setattr(service, "_council", SimpleNamespace(ledger=ledger))
    storage = ledger._storage
    original = storage._append_once
    attempts = 0

    def lost_reply(build):
        nonlocal attempts
        attempts += 1
        entry = original(build)
        if attempts == 1:
            raise psycopg.OperationalError("lost COMMIT reply")
        return entry

    monkeypatch.setattr(storage, "_append_once", lost_reply)
    event: WritIssuanceEvent = {
        "intent_id": "review-id",
        "writ_id": "writ-id",
        "outcome": "started",
        "stage": "signing",
        "threshold_used": "quorum",
        "signature_confirmed": False,
        "writ_storage": "not_attempted",
        "intent_link": "not_attempted",
    }
    try:
        await service._record_writ_issuance(event)
        assert attempts == 2
        (record,) = ledger.query_by_intent(event["intent_id"])
        assert record.payload == {**event, "event_id": "writ-id:started"}
        with pytest.raises(LedgerAppendError, match="no matching committed event"):
            await service._record_writ_issuance({**event, "intent_id": "different-intent"})
        assert ledger.length() == 2
        await service._record_writ_issuance(
            {**event, "outcome": "completed", "stage": "complete", "signature_confirmed": True}
        )
        assert [
            entry.payload["event_id"] for entry in ledger.query_by_intent(event["intent_id"])
        ] == [
            "writ-id:started",
            "writ-id:completed",
        ]
        assert ledger.validate()
    finally:
        await service.aclose()


@pytest.mark.skipif(_PG_SKIP is not None, reason=_PG_SKIP or "")
def test_real_postgres_duplicate_requires_equal_payload_and_returns_receipt(pool):
    from tests.test_postgres_ledger import _chain

    ledger = _chain(pool)
    ledger.initialize("test")
    service = object.__new__(CouncilService)
    service._council = SimpleNamespace(ledger=ledger)
    payload = {"intent_id": "duplicate", "decision": "approve", "timing": {"total": 1}}
    first = service._append_review_entry(payload, "duplicate")
    assert service._append_review_entry(copy.deepcopy(payload), "duplicate") == first
    with pytest.raises(LedgerAppendError, match="matching committed"):
        service._append_review_entry({**payload, "decision": "deny"}, "duplicate")
    with pytest.raises(LedgerAppendError, match="matching committed"):
        service._append_review_entry({**payload, "timing": {"total": 2}}, "duplicate")
    assert ledger.length() == 2
    assert ledger.validate()


@pytest.mark.skipif(_PG_SKIP is not None, reason=_PG_SKIP or "")
def test_real_postgres_lost_commit_ack_reconciles_matching_receipt(pool, monkeypatch):
    import psycopg

    from tests.test_postgres_ledger import _chain

    ledger = _chain(pool)
    ledger.initialize("test")
    storage = ledger._storage
    original = storage._append_once
    calls = []

    def lost_reply(build):
        calls.append(True)
        entry = original(build)
        if len(calls) == 1:
            # The database committed but the caller could not observe the reply.
            raise psycopg.OperationalError("lost COMMIT reply")
        return entry

    monkeypatch.setattr(storage, "_append_once", lost_reply)
    service = object.__new__(CouncilService)
    service._council = SimpleNamespace(ledger=ledger)
    payload = {"intent_id": "unknown-commit", "decision": "approve"}
    assert service._append_review_entry(payload, "unknown-commit") == 1
    assert len(calls) == 2
    assert ledger.length() == 2
    assert ledger.get_review_by_intent("unknown-commit").payload == payload
    assert ledger.validate()
