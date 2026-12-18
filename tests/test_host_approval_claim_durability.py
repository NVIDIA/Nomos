# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fail-closed approval consumption under a PostgreSQL commit barrier."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from nomos.config.settings import RedisConfig, StorageConfig
from nomos.store.base import HostApprovalDurabilityError, HostApprovalRequestRef
from nomos.store.postgres_store import PostgresStore
from nomos.store.redis_store import RedisStore


def test_claim_profile_is_disabled_by_default_and_rejects_other_modes():
    assert StorageConfig().host_approval_claims == "disabled"
    with pytest.raises(ValidationError, match="postgres"):
        StorageConfig(
            mode="redis", dsn="postgresql://localhost/unused", host_approval_claims="enabled"
        )
    with pytest.raises(ValidationError):
        StorageConfig(host_approval_claims="single_primary")
    config = StorageConfig(
        mode="postgres", dsn="postgresql://localhost/unused", host_approval_claims="enabled"
    )
    assert config.host_approval_claims == "enabled"


def test_pending_approval_request_lifetime_defaults_to_one_hour():
    assert StorageConfig().host_approval_request_ttl_seconds == 3_600


@pytest.mark.parametrize("value", [1, 600, 86_400])
def test_pending_approval_request_lifetime_accepts_an_override(value):
    config = StorageConfig(host_approval_request_ttl_seconds=value)
    assert config.host_approval_request_ttl_seconds == value


@pytest.mark.parametrize("value", [0, -1, 86_401, True, 2.5])
def test_pending_approval_request_lifetime_rejects_invalid_seconds(value):
    with pytest.raises(ValidationError, match="host_approval_request_ttl_seconds"):
        StorageConfig(host_approval_request_ttl_seconds=value)


@pytest.mark.asyncio
async def test_redis_refuses_host_claims_without_writing():
    store = RedisStore(RedisConfig())
    store._client = AsyncMock()
    request = HostApprovalRequestRef("decision", "a" * 64)
    with pytest.raises(HostApprovalDurabilityError, match="durability"):
        await store.claim_host_approval("approval-key", "intent-1")
    with pytest.raises(HostApprovalDurabilityError, match="requests"):
        await store.record_host_approval_request(request, 60)
    with pytest.raises(HostApprovalDurabilityError, match="requests"):
        await store.host_approval_request_matches(request)
    store._client.set.assert_not_awaited()


@pytest.mark.asyncio
async def test_postgres_claims_require_explicit_profile_before_using_pool():
    store = PostgresStore("postgresql://localhost/unused")
    request = HostApprovalRequestRef("decision", "a" * 64)
    with pytest.raises(HostApprovalDurabilityError, match="enabled"):
        await store.claim_host_approval("approval-key", "intent-1")
    with pytest.raises(HostApprovalDurabilityError, match="enabled"):
        await store.record_host_approval_request(request, 60)
    with pytest.raises(HostApprovalDurabilityError, match="enabled"):
        await store.host_approval_request_matches(request)


class ClaimConnection:
    """Capture SQL while exposing separate INSERT and COMMIT outcomes."""

    def __init__(self, *, commit_error=None, nested=False):
        from psycopg.pq import TransactionStatus

        self.info = SimpleNamespace(
            transaction_status=TransactionStatus.INTRANS if nested else TransactionStatus.IDLE
        )
        self.commit_error = commit_error
        self.statements = []
        self.committed = False

    def add_notice_handler(self, handler):
        self.notice_handler = handler

    def remove_notice_handler(self, handler):
        assert self.notice_handler is handler
        self.notice_handler = None

    @asynccontextmanager
    async def transaction(self):
        yield
        if self.commit_error is not None:
            raise self.commit_error
        self.committed = True

    async def execute(self, sql, params=None):
        self.statements.append(sql)
        return SimpleNamespace(fetchone=AsyncMock(return_value=("approval-key",)))


class ClaimPool:
    def __init__(self, connection):
        self.conn = connection

    @asynccontextmanager
    async def connection(self):
        yield self.conn


def claim_store(connection):
    store = PostgresStore("postgresql://localhost/unused", host_approval_claims="enabled")
    store._pool = ClaimPool(connection)
    return store


@pytest.mark.asyncio
async def test_postgres_claim_forces_sync_commit_and_waits_for_commit():
    conn = ClaimConnection()
    assert await claim_store(conn).claim_host_approval("approval-key", "intent-1") is True
    assert conn.committed
    assert conn.notice_handler is None
    assert "SET LOCAL client_min_messages = 'warning'" in conn.statements
    assert "SET LOCAL synchronous_commit = 'on'" in conn.statements
    assert conn.statements.index("SET LOCAL synchronous_commit = 'on'") < next(
        i for i, sql in enumerate(conn.statements) if sql.startswith("INSERT")
    )


@pytest.mark.asyncio
async def test_nested_transaction_cannot_acknowledge_uncommitted_claim():
    conn = ClaimConnection(nested=True)
    with pytest.raises(HostApprovalDurabilityError, match="transaction"):
        await claim_store(conn).claim_host_approval("approval-key", "intent-1")
    assert conn.statements == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [OSError("lost commit acknowledgement"), asyncio.CancelledError()]
)
async def test_unacknowledged_commit_never_reports_a_successful_claim(error):
    conn = ClaimConnection(commit_error=error)
    with pytest.raises(type(error)):
        await claim_store(conn).claim_host_approval("approval-key", "intent-1")
    assert not conn.committed
    assert conn.notice_handler is None
