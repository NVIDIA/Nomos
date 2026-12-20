# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""DurableStore parity tests: PostgresStore must mirror RedisStore shapes."""

from __future__ import annotations

import pytest
import pytest_asyncio

from nomos.store.base import DurableStore, EphemeralStore, HostApprovalRequestRef
from tests.postgres_test_support import (
    ensure_migrated_and_clean,
    postgres_dsn_for_tests,
    postgres_unavailable_reason,
)
from tests.redis_test_support import redis_config_for_tests, redis_unavailable_reason

_PG_SKIP = postgres_unavailable_reason()
_REDIS_SKIP = redis_unavailable_reason()

BACKENDS = [
    pytest.param("postgres", marks=pytest.mark.skipif(_PG_SKIP is not None, reason=_PG_SKIP or "")),
    pytest.param(
        "redis", marks=pytest.mark.skipif(_REDIS_SKIP is not None, reason=_REDIS_SKIP or "")
    ),
]

INTEGRITY_KEY = "parity-test-integrity-key"


@pytest_asyncio.fixture
async def store(request):
    backend = request.param
    if backend == "postgres":
        from nomos.store.postgres_store import PostgresStore

        dsn = postgres_dsn_for_tests()
        ensure_migrated_and_clean(dsn)
        pg = PostgresStore(dsn, account_integrity_key=INTEGRITY_KEY, host_approval_claims="enabled")
        await pg.connect()
        yield pg
        await pg.close()
    else:
        from nomos.store.redis_store import RedisStore

        config = redis_config_for_tests()
        config = config.model_copy(update={"account_integrity_key": INTEGRITY_KEY})
        rs = RedisStore(config)
        await rs.connect()
        await rs.client.flushdb()
        yield rs
        await rs.client.flushdb()
        await rs.close()


def test_redis_store_conforms_to_protocols():
    from nomos.store.redis_store import RedisStore

    config = redis_config_for_tests()
    rs = RedisStore(config)
    assert isinstance(rs, DurableStore)
    assert isinstance(rs, EphemeralStore)


def test_postgres_store_conforms_to_durable_protocol():
    from nomos.store.postgres_store import PostgresStore

    pg = PostgresStore("postgresql://ignored/ignored")
    assert isinstance(pg, DurableStore)


@pytest.mark.parametrize("store", BACKENDS, indirect=True)
class TestDurableStoreParity:
    @pytest.mark.asyncio
    async def test_account_lifecycle_shapes(self, store):
        await store.set_account("agent-1", "hash-1", display_name="Agent One", enabled=True)
        account = await store.get_account("agent-1")
        assert account is not None
        assert account["token_hash"] == "hash-1"
        assert account["display_name"] == "Agent One"
        assert account["enabled"] == "1"
        assert isinstance(account["created_at"], str)
        assert float(account["created_at"]) > 0
        assert await store.get_account("missing") is None

        await store.set_account("agent-1", "hash-1", display_name="Agent One", enabled=False)
        assert (await store.get_account("agent-1"))["enabled"] == "0"

    @pytest.mark.asyncio
    async def test_permissions_and_councils(self, store):
        await store.set_account("agent-2", "hash-2")
        await store.set_account_permissions("agent-2", {"shell:read", "file:write"})
        assert await store.get_account_permissions("agent-2") == {"shell:read", "file:write"}
        await store.set_account_permissions("agent-2", {"shell:read"})
        assert await store.get_account_permissions("agent-2") == {"shell:read"}

        await store.set_account_councils("agent-2", {"council-a", "council-b"})
        assert await store.get_account_councils("agent-2") == {"council-a", "council-b"}
        assert "agent-2" in await store.get_council_agents("council-a")

        await store.revoke_account_council("agent-2", "council-a")
        assert await store.get_account_councils("agent-2") == {"council-b"}
        assert "agent-2" not in await store.get_council_agents("council-a")

        await store.grant_account_council("agent-2", "council-c")
        assert "council-c" in await store.get_account_councils("agent-2")

    @pytest.mark.asyncio
    async def test_token_index(self, store):
        await store.set_account("agent-3", "hash-3")
        await store.set_token_index("hash-3", "agent-3")
        assert await store.find_agent_by_token_hash("hash-3") == "agent-3"
        assert await store.find_agent_by_token_hash("nope") is None

    @pytest.mark.asyncio
    async def test_integrity_envelope_round_trip(self, store):
        await store.set_account("agent-4", "hash-4")
        await store.set_account_permissions("agent-4", {"shell:read"})
        await store.set_account_councils("agent-4", {"council-a"})

        account = await store.get_account("agent-4")
        permissions = await store.get_account_permissions("agent-4")
        councils = await store.get_account_councils("agent-4")
        assert account.get("_integrity_hmac")
        assert store.verify_account_integrity("agent-4", account, permissions, councils)
        # tampering is detected
        tampered = dict(account)
        tampered["enabled"] = "0" if account["enabled"] == "1" else "1"
        assert not store.verify_account_integrity("agent-4", tampered, permissions, councils)

    @pytest.mark.asyncio
    async def test_writs_outcomes_intents(self, store):
        await store.store_writ("writ-1", {"writ_id": "writ-1", "command": "ls"})
        writ = await store.get_writ("writ-1")
        assert writ == {"writ_id": "writ-1", "command": "ls"}
        assert await store.get_writ("missing") is None

        await store.store_writ_outcome("writ-1", 0, "out-hash", "err-hash", executor_id="ex-1")
        outcome = await store.get_writ_outcome("writ-1")
        assert outcome["exit_code"] == "0"
        assert outcome["stdout_hash"] == "out-hash"
        assert outcome["executor_id"] == "ex-1"
        assert float(outcome["executed_at"]) > 0

        for n in range(3):
            await store.store_intent(
                f"intent-{n}", {"intent_id": f"intent-{n}", "agent_id": "agent-5"}
            )
        intent = await store.get_intent("intent-1")
        assert intent["intent_id"] == "intent-1"
        recent = await store.get_agent_intents("agent-5", limit=2)
        assert len(recent) == 2

    @pytest.mark.asyncio
    async def test_trusted_executors(self, store):
        await store.register_trusted_executor(
            executor_id="openshell:abc",
            public_key_hex="aa" * 32,
            key_fingerprint="ff" * 32,
            metadata={"pool": "default"},
        )
        record = await store.get_trusted_executor("ff" * 32)
        assert record["executor_id"] == "openshell:abc"
        assert record["enabled"] == "1"
        registered_at = record["registered_at"]

        # re-registration preserves registered_at, updates the rest
        await store.register_trusted_executor(
            executor_id="openshell:abc-v2",
            public_key_hex="bb" * 32,
            key_fingerprint="ff" * 32,
            enabled=False,
        )
        updated = await store.get_trusted_executor("ff" * 32)
        assert updated["executor_id"] == "openshell:abc-v2"
        assert updated["enabled"] == "0"
        assert updated["registered_at"] == registered_at

        executors = await store.list_trusted_executors()
        assert any(r["key_fingerprint"] == "ff" * 32 for r in executors)

    @pytest.mark.asyncio
    async def test_health_check(self, store):
        assert await store.health_check() is True


@pytest.mark.parametrize("store", BACKENDS, indirect=True)
class TestAccountAdminParity:
    @pytest.mark.asyncio
    async def test_update_account_fields(self, store):
        await store.set_account("agent-6", "hash-6")
        await store.update_account_fields(
            "agent-6", {"role": "operator", "enabled": "0", "invited_by": "ops"}
        )
        account = await store.get_account("agent-6")
        assert account["role"] == "operator"
        assert account["enabled"] == "0"
        assert account["invited_by"] == "ops"
        # integrity still verifies after partial update
        permissions = await store.get_account_permissions("agent-6")
        councils = await store.get_account_councils("agent-6")
        assert store.verify_account_integrity("agent-6", account, permissions, councils)

    @pytest.mark.asyncio
    async def test_delete_account_cascades(self, store):
        await store.set_account("agent-7", "hash-7")
        await store.set_token_index("hash-7", "agent-7")
        await store.set_account_permissions("agent-7", {"shell:read"})
        await store.set_account_councils("agent-7", {"council-x"})

        await store.delete_account("agent-7")

        assert await store.get_account("agent-7") is None
        assert await store.find_agent_by_token_hash("hash-7") is None
        assert await store.get_account_permissions("agent-7") == set()
        assert "agent-7" not in await store.get_council_agents("council-x")

    @pytest.mark.asyncio
    async def test_delete_token_index_and_list_ids(self, store):
        await store.set_account("agent-8", "hash-8")
        await store.set_token_index("hash-8", "agent-8")
        await store.delete_token_index("hash-8")
        assert await store.find_agent_by_token_hash("hash-8") is None
        assert "agent-8" in await store.list_account_ids()


@pytest.mark.parametrize("store", [BACKENDS[0]], indirect=True)
@pytest.mark.asyncio
async def test_host_approval_consumption_has_one_concurrent_winner(store):
    import asyncio

    results = await asyncio.gather(
        *[store.claim_host_approval("opaque-approval-key", f"intent-{i}") for i in range(12)]
    )
    assert results.count(True) == 1
    assert results.count(False) == 11
    assert await store.claim_host_approval("opaque-approval-key", "fresh-assertion") is False
    assert await store.get_host_approval_intent_id("opaque-approval-key") == (
        f"intent-{results.index(True)}"
    )
    assert await store.get_host_approval_intent_id("unclaimed-approval") is None
    assert await store.claim_host_approval("different-approval", "intent-other") is True


@pytest.mark.parametrize("store", [BACKENDS[0]], indirect=True)
@pytest.mark.asyncio
async def test_bound_approval_cannot_consume_mismatched_or_expired_request(store):
    import time

    request = HostApprovalRequestRef("decision", "a" * 64)
    mismatch = HostApprovalRequestRef("decision", "b" * 64)
    await store.record_host_approval_request(request, time.time() + 60)

    assert await store.host_approval_request_matches(request)
    assert not await store.host_approval_request_matches(mismatch)
    assert not await store.claim_host_approval("approval", "intent", request=mismatch)
    assert await store.get_host_approval_intent_id("approval") is None

    async with store.pool.connection() as connection:
        await connection.execute(
            "UPDATE host_approval_requests SET expires_at = clock_timestamp() - interval '1 second'"
        )
    assert not await store.host_approval_request_matches(request)
    assert not await store.claim_host_approval("approval", "intent", request=request)
    assert await store.get_host_approval_intent_id("approval") is None

    # Recording another request also removes expired request rows.
    next_request = HostApprovalRequestRef("decision-next", "a" * 64)
    await store.record_host_approval_request(next_request, time.time() + 60)
    async with store.pool.connection() as connection:
        cursor = await connection.execute("SELECT decision_id FROM host_approval_requests")
        assert await cursor.fetchall() == [("decision-next",)]


@pytest.mark.parametrize("store", [BACKENDS[0]], indirect=True)
@pytest.mark.asyncio
async def test_reused_approval_id_cannot_consume_a_new_request(store):
    import time

    request = HostApprovalRequestRef("decision", "a" * 64)
    await store.record_host_approval_request(request, time.time() + 60)
    assert await store.claim_host_approval("used-approval", "original")
    assert not await store.claim_host_approval("used-approval", "duplicate", request=request)
    assert await store.host_approval_request_matches(request)
    assert await store.get_host_approval_intent_id("used-approval") == "original"


@pytest.mark.parametrize("store", [BACKENDS[0]], indirect=True)
@pytest.mark.asyncio
async def test_distinct_approval_ids_cannot_consume_the_same_request(store):
    import asyncio
    import time

    from nomos.store.postgres_store import PostgresStore

    request = HostApprovalRequestRef("decision", "a" * 64)
    await store.record_host_approval_request(request, time.time() + 60)
    other = PostgresStore(postgres_dsn_for_tests(), host_approval_claims="enabled")
    await other.connect()
    try:
        assert await other.host_approval_request_matches(request)
        results = await asyncio.gather(
            store.claim_host_approval("first", "intent-first", request=request),
            other.claim_host_approval("second", "intent-second", request=request),
        )
        assert results.count(True) == 1
        assert not await other.host_approval_request_matches(request)
        for key, won in zip(("first", "second"), results, strict=True):
            original_intent = f"intent-{key}" if won else None
            assert await store.get_host_approval_intent_id(key) == original_intent
    finally:
        await other.close()


@pytest.mark.parametrize("store", [BACKENDS[0]], indirect=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("opa_unavailable", [False, True])
async def test_host_approval_retry_recovers_original_audit_after_lost_response(
    store, tmp_path, monkeypatch, opa_unavailable
):
    from nomos.level_1.ledger import LedgerEntryType
    from nomos.opa import OPAEvaluationError
    from tests.test_host_approved_writ import request, service

    council = service(tmp_path, monkeypatch, store=store, direct=True)
    approval_request = request()
    store_intent = store.store_intent

    async def commit_link_then_lose_ack(intent_id, record):
        await store_intent(intent_id, record)
        raise TimeoutError("simulated lost intent-link acknowledgment")

    monkeypatch.setattr(store, "store_intent", commit_link_then_lose_ack)
    try:
        first = await council.authorize(approval_request)
        assert first.status == "error"
        assert first.writ is None
        assert not first.writ_id

        if opa_unavailable:
            council._opa_client.error = OPAEvaluationError("OPA unavailable during recovery")
        policy_calls = len(council._opa_client.calls)
        retry = await council.authorize(approval_request)
        assert retry.error_code == "host_approval_already_consumed"
        assert retry.decision_id == first.decision_id
        assert len(council._opa_client.calls) == policy_calls
        assert retry.writ is None
        assert not retry.writ_id
        attempts = [
            entry.payload
            for entry in council.council.ledger.query_by_intent(retry.decision_id)
            if entry.entry_type == LedgerEntryType.WRIT_ISSUANCE_RECORDED
        ]
        assert [attempt["outcome"] for attempt in attempts] == ["started", "failed"]
        assert attempts[-1]["writ_storage"] == "acknowledged"
        assert attempts[-1]["intent_link"] == "uncertain"
        assert await store.get_writ(attempts[-1]["writ_id"]) is not None
        async with store.pool.connection() as conn:
            claims = await conn.execute("SELECT intent_id FROM host_approval_claims")
            assert await claims.fetchall() == [(retry.decision_id,)]
            writs = await conn.execute("SELECT writ_id FROM writs")
            assert await writs.fetchall() == [(attempts[-1]["writ_id"],)]
    finally:
        await council.aclose()


@pytest.mark.parametrize("store", [BACKENDS[0]], indirect=True)
@pytest.mark.asyncio
async def test_host_approval_commit_warning_withholds_writ(store, tmp_path, monkeypatch):
    from tests.test_host_approved_writ import request, service

    # A deferred trigger exercises a real PostgreSQL warning during COMMIT,
    # where synchronous-replication cancellation can also leave a local commit.
    async with store.pool.connection() as conn:
        await conn.execute("""
            CREATE FUNCTION test_warn_approval_commit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE WARNING 'simulated unconfirmed approval replication';
                RETURN NEW;
            END;
            $$
            """)
        await conn.execute("""
            CREATE CONSTRAINT TRIGGER test_warn_approval_commit
            AFTER INSERT ON host_approval_claims DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION test_warn_approval_commit()
            """)

    council = service(tmp_path, monkeypatch, store=store, direct=True)
    try:
        result = await council.authorize(request())
        assert result.error_code == "host_approval_durability_unavailable"
        assert result.status == "error"
        assert result.writ is None
        assert not result.writ_id
        async with store.pool.connection() as conn:
            claims = await conn.execute("SELECT intent_id FROM host_approval_claims")
            assert await claims.fetchall() == [(result.decision_id,)]
            writs = await conn.execute("SELECT writ_id FROM writs")
            assert await writs.fetchall() == []
    finally:
        try:
            async with store.pool.connection() as conn:
                await conn.execute("DROP TRIGGER test_warn_approval_commit ON host_approval_claims")
                await conn.execute("DROP FUNCTION test_warn_approval_commit()")
        finally:
            await council.aclose()


@pytest.mark.parametrize("store", [BACKENDS[0]], indirect=True)
@pytest.mark.asyncio
async def test_host_approval_claim_is_visible_to_an_independent_store(store):
    from nomos.store.postgres_store import PostgresStore

    other = PostgresStore(postgres_dsn_for_tests(), host_approval_claims="enabled")
    await other.connect()
    try:
        assert await store.claim_host_approval("independent-claim", "intent-first")
        assert not await other.claim_host_approval("independent-claim", "intent-second")
    finally:
        await other.close()


@pytest.mark.parametrize("store", [BACKENDS[0]], indirect=True)
@pytest.mark.asyncio
async def test_host_approval_claim_overrides_inherited_async_commit(store):
    """A trigger checks the actual setting on a deliberately weakened connection."""
    from nomos.store.postgres_store import PostgresStore

    # The fixture supplies a clean database. A separate one-connection pool makes
    # the weakened session and the claim session provably the same connection.
    single = PostgresStore(
        postgres_dsn_for_tests(),
        pool_min_size=1,
        pool_max_size=1,
        host_approval_claims="enabled",
    )
    await single.connect()
    try:
        async with single.pool.connection() as conn:
            await conn.execute("SET synchronous_commit = 'off'")
            assert await (await conn.execute("SHOW synchronous_commit")).fetchone() == ("off",)
            await conn.execute(
                "CREATE OR REPLACE FUNCTION test_claim_sync_commit() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN "
                "IF current_setting('synchronous_commit') <> 'on' THEN "
                "RAISE EXCEPTION 'claim did not force synchronous commit'; END IF; "
                "RETURN NEW; END $$"
            )
            await conn.execute(
                "CREATE TRIGGER test_claim_sync_commit BEFORE INSERT ON host_approval_claims "
                "FOR EACH ROW EXECUTE FUNCTION test_claim_sync_commit()"
            )
        try:
            assert await single.claim_host_approval("async-default-claim", "intent-first")
            async with single.pool.connection() as conn:
                # SET LOCAL must not change unrelated transactions in this pool.
                assert await (await conn.execute("SHOW synchronous_commit")).fetchone() == ("off",)
        finally:
            async with single.pool.connection() as conn:
                await conn.execute("DROP TRIGGER test_claim_sync_commit ON host_approval_claims")
                await conn.execute("DROP FUNCTION test_claim_sync_commit()")
    finally:
        await single.close()
