# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import hashlib
from unittest.mock import AsyncMock, Mock, call

import pytest
import yaml

from nomos.config.settings import StorageConfig, load_council_catalog
from nomos.service.council_service import CouncilService, request_agent_token
from nomos.service.errors import DependencyUnavailableError
from nomos.service.registry import CouncilRegistry
from nomos.service.schemas import AuthorizeInput, ProposeIntentInput
from nomos.store.redis_store import RedisStore
from tests.fixtures.mcp_account import MCP_ACCOUNT_TOKEN


def _write_catalog(tmp_path, *, default_key_path=""):
    path = tmp_path / "multi.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "shared": {
                    "require_auth": False,
                    "require_council_membership": True,
                    "llm_backends": {},
                    "members": [],
                    "opa": {"enabled": False},
                    "council_key_path": "",
                    "ledger_path": "",
                    "redis": {"host": ""},
                    "storage": {"mode": "redis"},
                },
                "councils": {
                    "council-a": {"council_key_path": default_key_path} if default_key_path else {},
                    "council-b": {},
                },
            }
        )
    )
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize("require_auth", [False, True])
async def test_readiness_keeps_executor_key_bound_to_default_council(
    tmp_path, monkeypatch, require_auth
):
    export = tmp_path / "executor" / "council.pub"
    monkeypatch.setenv("COUNCIL_PUBLIC_KEY_EXPORT_PATH", str(export))
    catalog = load_council_catalog(str(_write_catalog(tmp_path)))
    catalog.get("council-a").council_key_path = str(tmp_path / "a")
    catalog.get("council-b").council_key_path = str(tmp_path / "b")
    catalog.get("council-b").require_auth = require_auth

    monkeypatch.setattr(CouncilService, "init_stores", AsyncMock())
    registry = CouncilRegistry(catalog)
    try:
        async with registry.request_scope():
            default = await registry.get()
            expected = bytes.fromhex(default.get_public_key().public_key_hex)
            assert export.read_bytes() == expected
            if require_auth:
                with pytest.raises(DependencyUnavailableError):
                    await registry.get("council-b", for_readiness=True)
            else:
                other = await registry.get("council-b", for_readiness=True)
                assert other.get_public_key().public_key_hex != expected.hex()
            assert export.read_bytes() == expected
    finally:
        await registry.aclose()


@pytest.mark.asyncio
async def test_background_recovery_retries_only_redis_and_keeps_postgres_maintenance(
    tmp_path, monkeypatch, caplog
):
    catalog = load_council_catalog(str(_write_catalog(tmp_path)))
    settings = catalog.get("council-b")
    settings.require_auth = True
    settings.storage = StorageConfig(mode="postgres", dsn="postgresql://localhost/nomos")
    monkeypatch.setattr(CouncilService, "_build_postgres_ledger_storage", lambda self, cid: None)
    monkeypatch.setattr(CouncilService, "_build_workflow_store", lambda self: None)
    postgres = AsyncMock()
    postgres.connect_with_retry.return_value = True
    pools = Mock(return_value=postgres)
    monkeypatch.setattr("nomos.service.council_service.PostgresStore", pools)
    first, second, recovered = (Mock(spec=RedisStore) for _ in range(3))
    first.health_check.return_value = second.health_check.return_value = False
    first.close.side_effect = RuntimeError("private cleanup details")
    recovered.health_check.return_value = True
    retry_failed = asyncio.Event()
    second.close.side_effect = retry_failed.set
    redis = Mock(side_effect=[first, second, recovered])
    monkeypatch.setattr("nomos.service.council_service.RedisStore", redis)

    registry = CouncilRegistry(catalog)
    try:
        async with registry.request_scope():
            with pytest.raises(DependencyUnavailableError):
                await registry.get("council-b", for_readiness=True)
            service = await registry.get("council-b")
            assert "Failed to close unhealthy Redis client: RuntimeError" in caplog.text
            assert "private cleanup details" not in caplog.text
            janitor = service._workflow_janitor
            assert janitor is not None
        await asyncio.wait_for(retry_failed.wait(), timeout=5)
        async with registry.request_scope():
            with pytest.raises(DependencyUnavailableError):
                await registry.get("council-b", for_readiness=True)
            assert (await registry.get("council-b")) is service
            assert not service.auth_available
            assert not janitor.done()
            first.close.assert_awaited_once()
            second.close.assert_awaited_once()
        await asyncio.wait_for(service._auth_recovery, timeout=5)
        async with registry.request_scope():
            current, _ = await registry.service_for_propose(
                ProposeIntentInput(
                    council_id="council-b",
                    agent_id="agent-1",
                    description="Read workspace contents for diagnostics",
                    target_resource="/workspace",
                    justification="Need to verify workspace state",
                )
            )
            assert current is service
            assert service.auth_available and service.redis_store is recovered
            assert (await registry.get("council-b", for_readiness=True)) is service
            assert service._durable_store is postgres
            assert service._workflow_janitor is janitor and not janitor.done()
            pools.assert_called_once()
            postgres.connect_with_retry.assert_awaited_once()
            postgres.close.assert_not_awaited()
    finally:
        await registry.aclose()
    postgres.close.assert_awaited_once()
    assert janitor.done()


@pytest.mark.asyncio
async def test_first_proposal_recovers_non_default_council_without_readiness(tmp_path, monkeypatch):
    catalog = load_council_catalog(str(_write_catalog(tmp_path)))
    catalog.get("council-b").require_auth = True
    proposal = ProposeIntentInput(
        council_id="council-b",
        agent_id="reader",
        auth_token=MCP_ACCOUNT_TOKEN,
        description="Read workspace contents for diagnostics",
        target_resource="/workspace",
        justification="Need to verify workspace state",
    )
    offline = Mock(spec=RedisStore)
    offline.health_check.return_value = False
    recovered = Mock(spec=RedisStore)
    recovered.health_check.return_value = True
    recovered.get_rate_limit_count.return_value = 0
    recovered.find_agent_by_token_hash.return_value = "reader"
    recovered.get_account.return_value = {
        "token_hash": hashlib.sha256(MCP_ACCOUNT_TOKEN.encode()).hexdigest(),
        "enabled": "1",
    }
    recovered.get_account_permissions.return_value = set()
    recovered.get_account_councils.return_value = {"council-b"}
    recovered.verify_account_integrity.return_value = True
    stores = Mock(side_effect=[offline, recovered])
    monkeypatch.setattr("nomos.service.council_service.RedisStore", stores)
    monkeypatch.setattr(CouncilService, "start_workflow_maintenance", Mock())

    registry = CouncilRegistry(catalog)
    try:
        service, _ = await registry.service_for_propose(proposal)
        assert service.council_id == "council-b"
        offline.health_check.assert_awaited_once()
        assert not service.auth_available

        await registry.service_for_propose(proposal)
        assert stores.call_count == 1

        # Recovery completes with no calls to readiness or the review endpoints.
        await asyncio.wait_for(service._auth_recovery, timeout=5)
        assert service.auth_available
        current, request = await registry.service_for_propose(proposal)
        assert current is service
        identity, error = await current._resolve_request_agent(request.agent_id, request.auth_token)
        assert error is None
        assert identity.agent_id == "reader"
        recovered.health_check.assert_awaited_once()
    finally:
        await registry.aclose()


@pytest.mark.asyncio
async def test_recovery_has_one_capped_backoff_without_request_credentials(tmp_path, monkeypatch):
    settings = load_council_catalog(str(_write_catalog(tmp_path))).get("council-a")
    service = CouncilService(settings)
    sleep = AsyncMock()
    monkeypatch.setattr("nomos.service.council_service.asyncio", Mock(wraps=asyncio, sleep=sleep))
    monkeypatch.setattr(service, "start_workflow_maintenance", Mock())
    attempts = []

    async def connect():
        attempts.append(request_agent_token.get())
        return Mock(spec=RedisStore) if len(attempts) == 7 else None

    monkeypatch.setattr(service, "_connect_redis", connect)
    binding = request_agent_token.set(MCP_ACCOUNT_TOKEN)
    try:
        service.start_auth_recovery()
        task = service._auth_recovery
        service.start_auth_recovery()
        assert service._auth_recovery is task
        await asyncio.wait_for(task, timeout=2)
        assert service.auth_available and not any(attempts)
        assert sleep.await_args_list == [call(delay) for delay in (1, 2, 4, 8, 16, 30, 30)]
    finally:
        request_agent_token.reset(binding)
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("reload_catalog", [False, True])
async def test_retirement_drains_in_flight_redis_recovery(tmp_path, monkeypatch, reload_catalog):
    path = _write_catalog(tmp_path)
    registry = CouncilRegistry(load_council_catalog(str(path)), path)
    offline, pending = Mock(spec=RedisStore), Mock(spec=RedisStore)
    offline.health_check.return_value = False
    connecting = asyncio.Event()

    async def slow_connect():
        connecting.set()
        await asyncio.Event().wait()

    pending.connect.side_effect = slow_connect
    monkeypatch.setattr(
        "nomos.service.council_service.RedisStore", Mock(side_effect=[offline, pending])
    )
    try:
        service = await registry.get()
        await asyncio.wait_for(connecting.wait(), timeout=5)
        if reload_catalog:
            data = yaml.safe_load(path.read_text())
            data["shared"]["metadata"] = {"changed": True}
            path.write_text(yaml.safe_dump(data))
            assert await registry.reload_if_changed()
        else:
            await asyncio.wait_for(registry.aclose(), timeout=5)
        await asyncio.wait_for(
            asyncio.gather(service._auth_recovery, return_exceptions=True), timeout=5
        )
        assert service._auth_recovery.cancelled()
        pending.close.assert_awaited_once()
        assert not service.auth_available
    finally:
        await registry.aclose()


@pytest.mark.asyncio
async def test_registry_routes_to_default_council_for_v1(tmp_path):
    registry = CouncilRegistry(load_council_catalog(str(_write_catalog(tmp_path))))

    service, normalized = await registry.service_for_propose(
        ProposeIntentInput(
            agent_id="agent-1",
            description="Read workspace contents for diagnostics",
            target_resource="/workspace",
            justification="Need to verify workspace state",
        )
    )

    assert service.council_id == "council-a"
    assert normalized.council_id == "council-a"
    assert normalized.api_version == "v1"


@pytest.mark.asyncio
async def test_registry_routes_to_explicit_council_for_v2(tmp_path):
    registry = CouncilRegistry(load_council_catalog(str(_write_catalog(tmp_path))))

    service, normalized = await registry.service_for_authorize(
        AuthorizeInput(
            agent_id="agent-1",
            council_id="council-b",
            command="/bin/ls /workspace",
            working_directory="/workspace",
            description="Read workspace contents for diagnostics",
            target_resource="/workspace",
            justification="Need to verify workspace state",
        ),
        require_explicit=True,
    )

    assert service.council_id == "council-b"
    assert normalized.council_id == "council-b"
    assert normalized.api_version == "v2"


@pytest.mark.asyncio
async def test_registry_requires_council_id_for_v2(tmp_path):
    registry = CouncilRegistry(load_council_catalog(str(_write_catalog(tmp_path))))

    with pytest.raises(ValueError, match="council_id is required"):
        await registry.service_for_propose(
            ProposeIntentInput(
                agent_id="agent-1",
                description="Read workspace contents for diagnostics",
                target_resource="/workspace",
                justification="Need to verify workspace state",
            ),
            require_explicit=True,
        )
