# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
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
async def test_agent_header_reaches_the_nat_ledger_tools(monkeypatch, tmp_path):
    pytest.importorskip("nat")
    import json
    from types import SimpleNamespace

    import nat.plugins.mcp.server.register_frontend  # noqa: F401
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from nat.builder.workflow_builder import WorkflowBuilder
    from nat.data_models.config import Config, GeneralConfig
    from nat.plugins.mcp.server.front_end_config import MCPFrontEndConfig
    from nat.runtime.session import SessionManager

    from nomos.auth.authenticator import AgentIdentity
    from nomos.nat.functions import CouncilService, LedgerPageOutput, PublicKeyOutput
    from nomos.nat.plugin import LedgerPageConfig
    from nomos.nat.stateless_worker import StatelessMCPWorker
    from tests.test_council_registry import _write_catalog

    catalog = str(_write_catalog(tmp_path))
    monkeypatch.setenv("COUNCIL_CATALOG_PATH", catalog)
    monkeypatch.setattr("nomos.nat.registry._registries", {})
    monkeypatch.setattr(
        "nomos.nat.stateless_worker._nat_mcp_worker.SessionManager",
        SessionManager,
    )

    async def identify(token):
        if token not in {"ordinary-agent", "ledger-reader"}:
            return None
        scopes = {"ledger:read"} if token == "ledger-reader" else {"tool:write"}
        return AgentIdentity(token, "", scopes, {"council-a"})

    async def init_redis(self):
        self._authenticator = SimpleNamespace(authenticate=identify)

    def ledger(self, _request):
        return LedgerPageOutput(council_id=self.council_id, chain_id="fixture-chain")

    monkeypatch.setattr(CouncilService, "init_redis", init_redis)
    monkeypatch.setattr(CouncilService, "get_ledger_page", ledger)
    monkeypatch.setattr(
        CouncilService, "get_public_key", lambda _self: PublicKeyOutput(public_key_hex="ab" * 32)
    )

    config = Config(
        general=GeneralConfig(front_end=MCPFrontEndConfig(host="127.0.0.1", port=8000)),
        functions={"council_ledger_page": LedgerPageConfig(council_config_file=catalog)},
        workflow=LedgerPageConfig(council_config_file=catalog),
    )
    async with WorkflowBuilder.from_config(config=config) as builder:
        worker = StatelessMCPWorker(config)
        mcp = await worker.create_mcp_server()
        await worker.add_routes(mcp, builder)
        transport = httpx.ASGITransport(app=mcp.streamable_http_app())

        async def ledger_call(token, data):
            headers = {"Authorization": "Bearer " + token}
            async with (
                httpx.AsyncClient(transport=transport, headers=headers) as client,
                streamable_http_client("http://localhost:8000/mcp", http_client=client) as streams,
                ClientSession(streams[0], streams[1]) as session,
            ):
                await session.initialize()
                response = await session.call_tool("council_ledger_page", data)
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
                ledger_call("ordinary-agent", {"auth_token": "ledger-reader"}),
                ledger_call("ledger-reader", {}),
            )
    assert denied["error"] == "Ledger read permission required for this Council"
    assert denied["entries"] == []
    assert allowed["chain_id"] == "fixture-chain"
