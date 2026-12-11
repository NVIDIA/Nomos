# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from nomos.nat.mcp_auth import MCPAgentAuth, request_agent_token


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

    from nomos.nat.functions import CouncilService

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
@pytest.mark.parametrize("catalog_source", ["custom", "custom-with-override", "bundled"])
async def test_agent_header_enforces_nat_read_permissions(monkeypatch, tmp_path, catalog_source):
    pytest.importorskip("nat")
    import json

    import nat.plugins.mcp.server.register_frontend  # noqa: F401
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from nat.builder.workflow_builder import WorkflowBuilder
    from nat.data_models.config import Config, GeneralConfig
    from nat.plugins.mcp.server.front_end_config import MCPFrontEndConfig
    from nat.runtime.session import SessionManager

    from nomos.auth.authenticator import AgentIdentity
    from nomos.nat.functions import (
        CouncilService,
        LedgerPageOutput,
        PendingApprovalsOutput,
        PublicKeyOutput,
    )
    from nomos.nat.plugin import LedgerPageConfig, PendingApprovalsConfig
    from nomos.nat.stateless_worker import StatelessMCPWorker
    from tests.test_council_registry import _write_catalog

    catalog = str(_write_catalog(tmp_path))
    if catalog_source == "bundled":
        monkeypatch.setenv("COUNCIL_CATALOG_PATH", catalog)
        reference = "${COUNCIL_CATALOG_PATH:-configs/local_council_catalog.yaml}"
    else:
        reference = catalog
        if catalog_source == "custom-with-override":
            monkeypatch.setenv("COUNCIL_CATALOG_PATH", str(tmp_path / "unused.yaml"))
        else:
            monkeypatch.delenv("COUNCIL_CATALOG_PATH", raising=False)
    monkeypatch.setattr("nomos.nat.registry._registries", {})
    monkeypatch.setattr(
        "nomos.nat.stateless_worker._nat_mcp_worker.SessionManager",
        SessionManager,
    )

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

    async def pending(self):
        pending_reads.append(self.council_id)
        return PendingApprovalsOutput(
            council_id=self.council_id, count=1, intents=[{"intent_id": "fixture-intent"}]
        )

    monkeypatch.setattr(CouncilService, "init_redis", init_redis)
    monkeypatch.setattr(CouncilService, "get_ledger_page", ledger)
    monkeypatch.setattr(CouncilService, "get_pending_approvals_async", pending)
    monkeypatch.setattr(
        CouncilService, "get_public_key", lambda _self: PublicKeyOutput(public_key_hex="ab" * 32)
    )

    config = Config(
        general=GeneralConfig(front_end=MCPFrontEndConfig(host="127.0.0.1", port=8000)),
        functions={
            "council_ledger_page": LedgerPageConfig(council_config_file=reference),
            "council_pending_approvals": PendingApprovalsConfig(council_config_file=reference),
        },
        workflow=LedgerPageConfig(council_config_file=reference),
    )
    async with WorkflowBuilder.from_config(config=config) as builder:
        worker = StatelessMCPWorker(config)
        mcp = await worker.create_mcp_server()
        await worker.add_routes(mcp, builder)
        transport = httpx.ASGITransport(app=mcp.streamable_http_app())

        async def call_tool(tool, token, data):
            headers = {"Authorization": "Bearer " + token}
            async with (
                httpx.AsyncClient(transport=transport, headers=headers) as client,
                streamable_http_client("http://localhost:8000/mcp", http_client=client) as streams,
                ClientSession(streams[0], streams[1]) as session,
            ):
                await session.initialize()
                response = await session.call_tool(tool, data)
                return json.loads(response.content[0].text)

        async with asyncio.timeout(10), mcp.session_manager.run():
            async with httpx.AsyncClient(
                transport=transport, base_url="http://localhost:8000"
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
    assert denied["error"] == "Ledger read permission required for this Council"
    assert denied["entries"] == []
    assert allowed["chain_id"] == "fixture-chain"
    for rejected in (other_council, conflicting_token):
        assert rejected["error"] == "Pending approvals require access to this Council"
        assert rejected["intents"] == []
    assert pending_reads == ["council-a", "council-b"]
    assert member["intents"] == explicit_member["intents"] == [{"intent_id": "fixture-intent"}]


@pytest.mark.asyncio
async def test_mcp_worker_refuses_mixed_council_catalogs(tmp_path):
    pytest.importorskip("nat")
    from nat.data_models.config import Config, GeneralConfig
    from nat.plugins.mcp.server.front_end_config import MCPFrontEndConfig

    from nomos.nat.plugin import LedgerPageConfig, PendingApprovalsConfig
    from nomos.nat.stateless_worker import StatelessMCPWorker

    ledger = LedgerPageConfig(council_config_file=str(tmp_path / "ledger.yaml"))
    pending = PendingApprovalsConfig(council_config_file=str(tmp_path / "pending.yaml"))
    config = Config(
        general=GeneralConfig(front_end=MCPFrontEndConfig(host="127.0.0.1", port=8000)),
        functions={"council_ledger_page": ledger, "council_pending_approvals": pending},
        workflow=ledger,
    )
    worker = StatelessMCPWorker(config)

    with pytest.raises(ValueError, match="must use the same council_config_file"):
        await worker.create_mcp_server()
