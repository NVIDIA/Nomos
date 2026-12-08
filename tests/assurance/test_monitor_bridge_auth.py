# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
import json

import httpx
import pytest

from monitor.server.ledger_api import _call_tool
from monitor.server.main import build_app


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
@pytest.mark.parametrize(
    "variable", ["MONITOR_COUNCIL_LEDGER_READ_TOKEN", "MONITOR_LEDGER_API_TOKEN"]
)
async def test_credentialed_monitor_disables_only_ledger_reads_without_dashboard_auth(
    monkeypatch, variable
):
    monkeypatch.setenv("MONITOR_LEDGER_SOURCE", "api")
    monkeypatch.setenv("MONITOR_DASHBOARD_PASSWORD", "")
    monkeypatch.setenv(variable, "test-ledger-credential")

    def handle(request):
        assert request.url.path == "/mcp"
        assert b"test-ledger-credential" not in request.content
        return httpx.Response(200, stream=httpx.ByteStream(b'{"proxied": true}'))

    app = build_app(upstream_transport=httpx.MockTransport(handle))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://monitor"
    ) as client:
        assert (await client.get("/livez")).status_code == 200
        assert (await client.get("/api/ledger")).status_code == 503
        assert (await client.get("/api/ledger/chain/0")).status_code == 503
        assert (await client.post("/mcp", json={})).json() == {"proxied": True}


@pytest.mark.asyncio
async def test_direct_monitor_sends_ledger_credential_only_on_private_tool_calls(monkeypatch):
    monkeypatch.setenv("MONITOR_LEDGER_SOURCE", "api")
    monkeypatch.setenv("MONITOR_LEDGER_API_URL", "http://council")
    monkeypatch.setenv("MONITOR_COUNCIL_LEDGER_READ_TOKEN", "test-ledger-credential")
    monkeypatch.setenv("MONITOR_DASHBOARD_PASSWORD", "test-dashboard")
    monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", "test-proxy")
    calls = []

    def handle(request):
        assert request.url.path == "/mcp"
        body = json.loads(request.content)
        calls.append(body)
        if body["method"] == "initialize":
            result = {"protocolVersion": "2025-03-26"}
        elif body["method"] == "notifications/initialized":
            return httpx.Response(202)
        else:
            assert body["params"] == {
                "name": "council_ledger_page",
                "arguments": {
                    "cursor": None,
                    "limit": 1,
                    "ledger_read_token": "test-ledger-credential",
                },
            }
            result = {
                "content": [{"type": "text", "text": '{"chain_id":"test","head_sequence":-1}'}]
            }
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    app = build_app(upstream_transport=httpx.MockTransport(handle))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://monitor"
    ) as client:
        assert (await client.get("/api/ledger")).status_code == 401
        assert not calls
        response = await client.get("/api/ledger", auth=("admin", "test-dashboard"))
        assert response.status_code == 200
        assert response.json()["summary"]["chain_count"] == 1
        assert response.headers["cache-control"] == "no-store"
    assert [body["method"] for body in calls] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]
    assert all("test-ledger-credential" not in json.dumps(body) for body in calls[:2])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("upstream", "expected_status"),
    [
        ({"error": "reader credential rejected"}, 503),
        ({"unexpected": "response"}, 503),
        ({"chain_id": "test", "entries": []}, 404),
        ({"chain_id": "other", "entries": []}, 404),
    ],
)
@pytest.mark.parametrize("direct", [True, False], ids=["private-mcp", "http-bridge"])
async def test_entry_lookup_distinguishes_unavailable_from_absent(
    monkeypatch, upstream, expected_status, direct
):
    monkeypatch.setenv("MONITOR_LEDGER_SOURCE", "api")
    monkeypatch.setenv("MONITOR_LEDGER_API_URL", "http://council")
    monkeypatch.setenv("MONITOR_DASHBOARD_PASSWORD", "test-dashboard")
    monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", "test-proxy")
    key = "MONITOR_COUNCIL_LEDGER_READ_TOKEN" if direct else "MONITOR_LEDGER_API_TOKEN"
    monkeypatch.setenv(key, "test-ledger-credential")

    def handle(request):
        if not direct:
            return httpx.Response(200, json=upstream)
        body = json.loads(request.content)
        if body["method"] == "initialize":
            result = {"protocolVersion": "2025-03-26"}
        elif body["method"] == "notifications/initialized":
            return httpx.Response(202)
        else:
            result = {"content": [{"type": "text", "text": json.dumps(upstream)}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    app = build_app(upstream_transport=httpx.MockTransport(handle))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://monitor"
    ) as client:
        response = await client.get("/api/ledger/test/1", auth=("admin", "test-dashboard"))
    assert response.status_code == expected_status
    assert response.json() == {
        "error": "ledger_unavailable" if expected_status == 503 else "not_found"
    }
