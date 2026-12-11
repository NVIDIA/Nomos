# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
import json
from contextlib import asynccontextmanager

import httpx
import pytest

from monitor.server.ledger_api import LedgerUnavailableError, _call_tool, load_ledger_page_from_api
from monitor.server.main import build_app
from nomos.nat.mcp_auth import MCPAgentAuth


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, "", "test-reader-token"])
async def test_monitor_sends_only_optional_reader_credential(monkeypatch, token):
    monkeypatch.delenv("MONITOR_LEDGER_AGENT_TOKEN", raising=False)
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
    monkeypatch.delenv("MONITOR_LEDGER_AGENT_TOKEN", raising=False)
    monkeypatch.setenv("MONITOR_LEDGER_API_TOKEN", "rejected-token")

    def handle(request):
        assert request.headers["Authorization"] == "Bearer rejected-token"
        return httpx.Response(401)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(httpx.HTTPStatusError) as exc:
            await _call_tool(client, "http://reader", "council_ledger_page", {"limit": 1})
    assert exc.value.response.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("reject", [False, True])
async def test_monitor_scoped_account_calls_council_over_mcp(monkeypatch, reject):
    from mcp.client.streamable_http import streamable_http_client
    from mcp.server.fastmcp import FastMCP

    monkeypatch.setenv("MONITOR_LEDGER_AGENT_TOKEN", "scoped-monitor")
    council = FastMCP("fixture", stateless_http=True)
    requests = []
    tool_calls = []

    @council.tool()
    async def council_ledger_page(limit: int, cursor: int | None) -> str:
        tool_calls.append((limit, cursor))
        return '{"chain_id":"fixture","head_sequence":-1}'

    async def authenticate(credential):
        return credential == "scoped-monitor" and not reject

    async def record(request):
        assert request.headers["Authorization"] == "Bearer scoped-monitor"
        if request.method == "POST":
            requests.append(json.loads(request.content))

    app = council.streamable_http_app()
    app.add_middleware(MCPAgentAuth, authenticate=authenticate, mcp_path="/mcp")

    @asynccontextmanager
    async def in_process_transport(url, *, headers, httpx_client_factory):
        assert headers == {"Authorization": "Bearer scoped-monitor"}
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                headers=headers,
                event_hooks={"request": [record]},
            ) as mcp_http,
            streamable_http_client(url, http_client=mcp_http) as streams,
        ):
            yield streams

    monkeypatch.setattr("monitor.server.ledger_api.streamablehttp_client", in_process_transport)
    async with (
        council.session_manager.run(),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client,
    ):
        if reject:
            with pytest.raises(LedgerUnavailableError, match="council ledger API unavailable"):
                await load_ledger_page_from_api(client, "https://localhost:8000")
            assert [body["method"] for body in requests] == ["initialize"]
            assert tool_calls == []
        else:
            result = await load_ledger_page_from_api(client, "https://localhost:8000")
            assert result["chains"][0]["chain_id"] == "fixture"
            assert tool_calls == [(1, None)]
            session_calls = [body for body in requests if body["method"] != "tools/list"]
            assert [body["method"] for body in session_calls] == [
                "initialize",
                "notifications/initialized",
                "tools/call",
            ]
            assert session_calls[-1]["params"] == {
                "name": "council_ledger_page",
                "arguments": {"cursor": None, "limit": 1},
            }


def test_monitor_refuses_plaintext_for_scoped_reads(monkeypatch):
    monkeypatch.setenv("MONITOR_LEDGER_SOURCE", "api")
    monkeypatch.setenv("MONITOR_LEDGER_AGENT_TOKEN", "scoped-monitor")
    monkeypatch.setenv("MONITOR_LEDGER_API_URL", "http://council:9901")
    with pytest.raises(ValueError, match=r"MONITOR_LEDGER_API_URL.*verified HTTPS"):
        build_app()


@pytest.mark.asyncio
async def test_monitor_distinguishes_unavailable_ledger_from_missing_entry(monkeypatch):
    monkeypatch.setenv("MONITOR_LEDGER_SOURCE", "api")
    monkeypatch.delenv("MONITOR_LEDGER_AGENT_TOKEN", raising=False)
    monkeypatch.delenv("MONITOR_LEDGER_API_TOKEN", raising=False)
    result = {"error": "private upstream detail"}
    app = build_app(
        upstream_transport=httpx.MockTransport(lambda request: httpx.Response(200, json=result))
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://monitor"
    ) as client:
        for path in ("/api/ledger", "/api/ledger/test-ledger/0"):
            response = await client.get(path)
            assert response.status_code == 503
            assert response.json() == {"error": "ledger_unavailable"}
        result.clear()
        result.update(chain_id="test-ledger", head_sequence=-1, entries=[])
        empty = await client.get("/api/ledger")
        assert empty.status_code == 200
        assert empty.json()["entries"] == []
        missing = await client.get("/api/ledger/test-ledger/0")
        assert missing.status_code == 404
    await app.state.upstream.aclose()
