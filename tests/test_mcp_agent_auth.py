# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from nomos.mcp_server.agent_auth import MCPAgentAuth
from nomos.service.council_service import CouncilService, request_agent_token


@pytest.mark.asyncio
async def test_each_mcp_request_requires_a_valid_agent_token():
    async def handle(_request):
        return JSONResponse({"authenticated": request_agent_token.get() == "valid-agent"})

    authenticate = AsyncMock(side_effect=lambda value: value == "valid-agent")
    app = Starlette(
        routes=[Route("/mcp", handle, methods=["GET", "POST"]), Route("/healthz", handle)]
    )
    app.add_middleware(MCPAgentAuth, authenticate=authenticate, mcp_path="/mcp")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://service") as client:
        missing, invalid, valid, health = await asyncio.gather(
            client.post("/mcp"),
            client.get("/mcp", headers={"Authorization": "Bearer unknown-agent"}),
            client.post("/mcp", headers={"Authorization": "Bearer valid-agent"}),
            client.get("/healthz"),
        )
    assert missing.status_code == invalid.status_code == 401
    assert missing.headers["WWW-Authenticate"] == "Bearer"
    assert valid.json() == {"authenticated": True}
    assert health.json() == {"authenticated": False}
    assert not request_agent_token.get()


@pytest.mark.asyncio
async def test_http_auth_fails_closed_when_the_account_store_is_unavailable():
    from redis.exceptions import ConnectionError

    authenticate = AsyncMock(side_effect=ConnectionError("fixture store unavailable"))
    app = Starlette()
    app.add_middleware(MCPAgentAuth, authenticate=authenticate, mcp_path="/mcp")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://service") as client:
        response = await client.post("/mcp", headers={"Authorization": "Bearer valid-agent"})
    assert response.status_code == 503
    assert response.content == b""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("store_unavailable", "error"),
    [
        (False, "Pending approvals authentication required"),
        (True, "Pending approvals authentication service unavailable"),
    ],
)
async def test_pending_approvals_fail_closed_when_caller_cannot_be_authenticated(
    monkeypatch, store_unavailable, error
):
    from redis.exceptions import ConnectionError

    service = CouncilService.__new__(CouncilService)
    service._settings = SimpleNamespace(council_id="council-a", require_auth=False)
    read_queue = AsyncMock()
    monkeypatch.setattr(service, "get_pending_approvals_async", read_queue)
    monkeypatch.setattr(
        service,
        "authenticate_agent",
        AsyncMock(
            return_value=None,
            side_effect=ConnectionError("fixture store offline") if store_unavailable else None,
        ),
    )

    result = await service.read_pending_approvals()

    assert result.error == error
    assert result.intents == []
    read_queue.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog_source", ["explicit", "environment"])
async def test_agent_header_enforces_native_mcp_permissions(monkeypatch, tmp_path, catalog_source):
    import json

    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    from nomos.auth.authenticator import AgentIdentity
    from nomos.mcp_server.app import create_asgi_app
    from nomos.service import registry as service_registry
    from nomos.service.schemas import (
        IntentStatusOutput,
        LedgerPageOutput,
        PendingApprovalsOutput,
        PublicKeyOutput,
    )
    from tests.test_council_registry import _write_catalog
    from tests.test_stateless_worker import _run_asgi_lifespan

    catalog = str(_write_catalog(tmp_path))
    config_file = catalog if catalog_source == "explicit" else None
    env_catalog = catalog if config_file is None else str(tmp_path / "unused.yaml")
    monkeypatch.setenv("COUNCIL_CATALOG_PATH", env_catalog)
    monkeypatch.setattr(service_registry, "_registries", {})

    async def identify(token):
        if token not in {"ordinary-agent", "ledger-reader", "other-council-agent"}:
            return None
        scopes = {"ledger:read"} if token == "ledger-reader" else {"tool:write"}
        councils = {"council-b"} if token == "other-council-agent" else {"council-a"}
        return AgentIdentity(token, "", scopes, councils)

    async def init_redis(self):
        self._authenticator = SimpleNamespace(authenticate=identify)

    def ledger(self, _request):
        return LedgerPageOutput(council_id=self.council_id, chain_id="fixture-chain")

    pending_reads = []

    async def pending(self, *, agent_id):
        pending_reads.append((self.council_id, agent_id))
        return PendingApprovalsOutput(
            council_id=self.council_id, count=1, intents=[{"intent_id": "fixture-intent"}]
        )

    status_reads = []

    async def intent_status(self, request, *, agent_id):
        status_reads.append((self.council_id, agent_id))
        return IntentStatusOutput(found=True, intent_id=request.intent_id, state="approved")

    monkeypatch.setattr(CouncilService, "init_redis", init_redis)
    monkeypatch.setattr(CouncilService, "get_ledger_page", ledger)
    monkeypatch.setattr(CouncilService, "get_pending_approvals_async", pending)
    monkeypatch.setattr(CouncilService, "check_intent_status_async", intent_status)
    monkeypatch.setattr(
        CouncilService, "get_public_key", lambda _self: PublicKeyOutput(public_key_hex="ab" * 32)
    )

    app = create_asgi_app(config_file, host="127.0.0.1", port=8000)
    transport = httpx.ASGITransport(app=app)

    async def call_tool(tool, token, data):
        headers = {"Authorization": f"Bearer {token}"}
        async with (
            httpx.AsyncClient(transport=transport, headers=headers) as client,
            streamable_http_client("http://127.0.0.1:8000/mcp", http_client=client) as streams,
            ClientSession(streams[0], streams[1]) as session,
        ):
            await session.initialize()
            response = await session.call_tool(tool, data)
            return json.loads(response.content[0].text)

    async with asyncio.timeout(10), _run_asgi_lifespan(app):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8000"
        ) as client:
            health = await client.get("/health")
            bootstrap_key = await client.get("/internal/council-public-key")
            missing = await client.get("/internal/mcp/auth")
            old_bearer = await client.post(
                "/mcp",
                headers={"Authorization": "Bearer former-shared-token"},
                json={"auth_token": "ledger-reader"},
            )
            valid = await client.get(
                "/internal/mcp/auth", headers={"Authorization": "Bearer ordinary-agent"}
            )
        assert health.status_code == 204
        assert health.content == b""
        assert bootstrap_key.status_code == 200
        assert bootstrap_key.json() == {"public_key_hex": "ab" * 32}
        assert missing.status_code == 401
        assert old_bearer.status_code == 401
        assert valid.status_code == 204
        denied, allowed = await asyncio.gather(
            call_tool("council_ledger_page", "ordinary-agent", {"auth_token": "ledger-reader"}),
            call_tool("council_ledger_page", "ledger-reader", {}),
        )
        other_council = await call_tool(
            "council_pending_approvals", "ordinary-agent", {"council_id": "council-b"}
        )
        conflicting_token = await call_tool(
            "council_pending_approvals", "other-council-agent", {"auth_token": "ordinary-agent"}
        )
        assert pending_reads == []
        member = await call_tool("council_pending_approvals", "ordinary-agent", {})
        explicit_member = await call_tool(
            "council_pending_approvals", "other-council-agent", {"council_id": "council-b"}
        )
        status_args = {"council_id": "council-b", "intent_id": "fixture-intent"}
        denied_status = await call_tool("council_check_status", "ordinary-agent", status_args)
        assert status_reads == []
        allowed_status = await call_tool("council_check_status", "other-council-agent", status_args)
    assert denied["error"] == "Ledger read permission required for this Council"
    assert denied["entries"] == []
    assert allowed["chain_id"] == "fixture-chain"
    for rejected in (other_council, conflicting_token):
        assert rejected["error"] == "Pending approvals require access to this Council"
        assert rejected["intents"] == []
    assert pending_reads == [("council-a", "ordinary-agent"), ("council-b", "other-council-agent")]
    assert member["intents"] == explicit_member["intents"] == [{"intent_id": "fixture-intent"}]
    assert denied_status["found"] is False
    assert denied_status["error"] == "Intent status reads require access to this Council"
    assert allowed_status["found"] is True
    assert status_reads == [("council-b", "other-council-agent")]


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [False, True])
async def test_http_auth_retries_default_council_initialization_after_outage(
    monkeypatch, tmp_path, cached
):
    import hashlib

    from nomos.mcp_server.app import create_asgi_app
    from nomos.service import registry as service_registry
    from nomos.store.redis_store import RedisStore
    from tests.fixtures.mcp_account import MCP_ACCOUNT_HEADERS, MCP_ACCOUNT_TOKEN
    from tests.test_council_registry import _write_catalog
    from tests.test_stateless_worker import _run_asgi_lifespan

    catalog = str(_write_catalog(tmp_path, default_key_path=str(tmp_path / "a")))
    monkeypatch.setattr(service_registry, "_registries", {})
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
    recovered.get_account_councils.return_value = {"council-a"}
    recovered.verify_account_integrity.return_value = True
    stores = Mock(side_effect=[offline, recovered])
    monkeypatch.setattr("nomos.service.council_service.RedisStore", stores)
    monkeypatch.setattr(CouncilService, "start_workflow_maintenance", Mock())
    retry_allowed = asyncio.Event()
    recover = CouncilService._recover_redis

    async def gated_recovery(self):
        await retry_allowed.wait()
        await recover(self)

    monkeypatch.setattr(CouncilService, "_recover_redis", gated_recovery)
    app = create_asgi_app(catalog)
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    async with (
        _run_asgi_lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:9901",
            headers={**MCP_ACCOUNT_HEADERS, "Accept": "application/json, text/event-stream"},
        ) as client,
    ):
        registry = await service_registry.get_registry(catalog)
        async with registry.request_scope():
            # Exercise both cold admission and a service leased by another operation.
            original = await registry.get() if cached else None
            started, release = asyncio.Event(), asyncio.Event()

            async def slow_connect():
                assert not request_agent_token.get()
                started.set()
                await release.wait()

            recovered.connect.side_effect = slow_connect
            rejected = await client.post("/mcp", json=request)
            assert rejected.status_code == 503
            assert rejected.content == b""
            offline.health_check.assert_awaited_once()
            for _ in range(3):
                blocked = await client.post(
                    "/mcp", json=request, headers={"Authorization": "Bearer wrong-account"}
                )
                assert blocked.status_code == 503
            assert stores.call_count == 1
            bootstrap = await client.get("/internal/council-public-key")
            assert bootstrap.status_code == 200 and bootstrap.json()["public_key_hex"]
            assert stores.call_count == 1

            retry_allowed.set()
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                still_down = await asyncio.wait_for(client.post("/mcp", json=request), timeout=2)
                assert still_down.status_code == 503
                during_retry = await asyncio.wait_for(
                    client.get("/internal/council-public-key"), timeout=2
                )
                assert during_retry.json() == bootstrap.json()
            finally:
                release.set()
            service = await registry.get()
            await asyncio.wait_for(service._auth_recovery, timeout=5)
            denied = await client.post(
                "/mcp", json=request, headers={"Authorization": "Bearer wrong-account"}
            )
            assert denied.status_code == 401
            recovered.health_check.assert_awaited_once()
            admitted = await client.post("/mcp", json=request)
            assert admitted.status_code == 200
            assert stores.call_count == 2
            assert "council_runtime_readiness" in admitted.text
            assert (await registry.get()).redis_store is recovered
            if original is not None:
                assert (await registry.get()) is original
                assert original._close_task is None
    if original is not None:
        assert original._close_task.done()


@pytest.mark.asyncio
async def test_disabled_default_council_still_authenticates_transport(monkeypatch, tmp_path):
    import json

    import yaml
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    from nomos.mcp_server.app import create_asgi_app
    from nomos.service import registry as service_registry
    from nomos.service.schemas import PublicKeyOutput
    from tests.fixtures.mcp_account import MCP_ACCOUNT_HEADERS, init_test_account
    from tests.test_council_registry import _write_catalog
    from tests.test_stateless_worker import _run_asgi_lifespan

    catalog = _write_catalog(tmp_path)
    profiles = yaml.safe_load(catalog.read_text())
    profiles["councils"]["council-a"]["enabled"] = False
    catalog.write_text(yaml.safe_dump(profiles))
    monkeypatch.setattr(service_registry, "_registries", {})
    monkeypatch.setattr(CouncilService, "init_stores", init_test_account)
    monkeypatch.setattr(
        CouncilService, "get_public_key", lambda _self: PublicKeyOutput(public_key_hex="ab" * 32)
    )
    app = create_asgi_app(str(catalog))
    async with (
        _run_asgi_lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), headers=MCP_ACCOUNT_HEADERS
        ) as client,
        streamable_http_client("http://127.0.0.1:9901/mcp", http_client=client) as streams,
        ClientSession(streams[0], streams[1]) as session,
    ):
        await session.initialize()
        result = await session.call_tool("council_get_public_key", {"council_id": "council-b"})
        assert json.loads(result.content[0].text)["public_key_hex"] == "ab" * 32
        disabled = await session.call_tool("council_get_public_key", {"council_id": "council-a"})
        assert "disabled" in json.loads(disabled.content[0].text)["error"]
