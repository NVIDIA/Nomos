# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.server.fastmcp import FastMCP
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response
from support import FIXTURE_ACCOUNT_TOKEN

from nemo_relay_nomos import nomos_client
from nemo_relay_nomos.nomos_client import McpCouncil
from nemo_relay_nomos.settings import Connection


@pytest.mark.asyncio
async def test_agent_bearer_uses_the_existing_token_and_omits_it_from_arguments():
    client = McpCouncil(
        Connection(
            agent_id="worker",
            council_id="council-prod",
            auth_token="fixture-credential",
        )
    )
    client._call = AsyncMock(return_value={"status": "approved"})
    result = await client.authorize(agent_id="worker", auth_token="fixture-credential")
    assert client._headers()["Authorization"] == "Bearer fixture-credential"
    client._call.assert_awaited_once_with("council_authorize", {"agent_id": "worker"})
    assert result["status"] == "approved"


@pytest.mark.asyncio
async def test_first_council_call_authenticates_mcp_initialization(monkeypatch):
    """Use the SDK transport through initialize and the first tools/call."""
    server = FastMCP("test-council", stateless_http=True, json_response=True)
    requests = {}

    @server.tool()
    async def council_authorize(agent_id: str) -> dict:
        return {"status": "denied", "agent_id": agent_id}

    app = server.streamable_http_app()

    async def require_bearer(request, call_next):
        if request.headers.getlist("authorization") != [f"Bearer {FIXTURE_ACCOUNT_TOKEN}"]:
            return Response(status_code=401)
        if request.method == "POST":
            message = await request.json()
            requests[message["method"]] = message
        return await call_next(request)

    app.add_middleware(BaseHTTPMiddleware, dispatch=require_bearer)

    def local_http_client(**options):
        # Route only the network hop through ASGI. The SDK still owns the
        # transport, handshake, and tool request.
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), **options)

    monkeypatch.setattr(nomos_client, "httpx", SimpleNamespace(AsyncClient=local_http_client))
    client = McpCouncil(
        Connection(
            mcp_url="http://127.0.0.1:9900/mcp",
            agent_id="worker",
            council_id="council-prod",
            auth_token=FIXTURE_ACCOUNT_TOKEN,
        )
    )
    async with server.session_manager.run():
        result = await client.authorize(agent_id="worker", auth_token=FIXTURE_ACCOUNT_TOKEN)

    assert result == {"status": "denied", "agent_id": "worker"}
    assert "initialize" in requests
    assert requests["tools/call"]["params"]["arguments"] == {"agent_id": "worker"}
