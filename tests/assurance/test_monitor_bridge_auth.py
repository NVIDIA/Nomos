# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
import httpx
import pytest

from monitor.server.ledger_api import _call_tool


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, "", "test-reader-token"])
async def test_monitor_sends_only_optional_reader_credential(monkeypatch, token):
    monkeypatch.delenv("MONITOR_LEDGER_API_TOKEN", raising=False)
    monkeypatch.setenv("MONITOR_INTERNAL_TOKEN", "must-not-be-forwarded")
    if token is not None:
        monkeypatch.setenv("MONITOR_LEDGER_API_TOKEN", token)

    def handle(request):
        assert request.headers.get("Authorization") == (f"Bearer {token}" if token else None)
        assert request.url.path == "/debug/tools/call/council_ledger_page"
        return httpx.Response(200, json={"chain_id": "ledger-test", "head_sequence": 1})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        result = await _call_tool(client, "http://reader", "council_ledger_page", {"limit": 1})
    assert result["head_sequence"] == 1


@pytest.mark.asyncio
async def test_monitor_propagates_rejected_reader_credential(monkeypatch):
    monkeypatch.setenv("MONITOR_LEDGER_API_TOKEN", "rejected-token")

    def handle(request):
        assert request.headers["Authorization"] == "Bearer rejected-token"
        return httpx.Response(401)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(httpx.HTTPStatusError) as exc:
            await _call_tool(client, "http://reader", "council_ledger_page", {"limit": 1})
    assert exc.value.response.status_code == 401


@pytest.mark.asyncio
async def test_monitor_scoped_account_calls_council_over_mcp(monkeypatch):
    from mcp.server.fastmcp import FastMCP

    monkeypatch.setenv("MONITOR_LEDGER_AGENT_TOKEN", "scoped-monitor")
    council = FastMCP("fixture", stateless_http=True)

    @council.tool()
    async def council_ledger_page(limit: int, auth_token: str) -> str:
        assert (limit, auth_token) == (1, "scoped-monitor")
        return '{"chain_id":"fixture","head_sequence":1}'

    app = council.streamable_http_app()
    async with (
        council.session_manager.run(),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client,
    ):
        result = await _call_tool(
            client, "http://localhost:8000", "council_ledger_page", {"limit": 1}
        )
    assert result["chain_id"] == "fixture"
