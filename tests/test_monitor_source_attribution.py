# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Verify source-attribution headers are sent on the deployed MCP HTTP path.

Both the gRPC proxy and the demo's CouncilClient should pass
`X-Council-Source` upstream so the monitor proxy can attribute traffic.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest


def _mock_mcp_transport(captured: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        rpc = json.loads(request.content)
        captured.append(
            {
                "url": str(request.url),
                "method": rpc.get("method"),
                "headers": {k.lower(): v for k, v in request.headers.items()},
            }
        )
        method = rpc.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc["id"],
                    "result": {"protocolVersion": "2025-03-26"},
                },
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": rpc["id"],
                "result": {
                    "content": [{"type": "text", "text": '{"ok": true}'}],
                    "isError": False,
                },
            },
        )

    transport = httpx.MockTransport(handler)
    return lambda _self: (
        lambda headers=None, timeout=None, auth=None: httpx.AsyncClient(
            transport=transport,
            headers=headers,
            timeout=timeout,
            auth=auth,
        )
    )


@pytest.mark.asyncio
async def test_grpc_proxy_client_sends_grpc_source_header(monkeypatch):
    captured: list[dict] = []

    import nomos.grpc.mcp_client as mcp_client

    client = mcp_client.StreamableHttpMCPClient(
        "http://monitor:9901/mcp",
        headers={"X-Council-Source": "grpc"},
    )
    monkeypatch.setattr(
        type(client._tls),
        "mcp_http_client_factory",
        _mock_mcp_transport(captured),
    )
    try:
        res = await client.call_tool("anything", {})
    finally:
        await client.aclose()

    assert res.data == {"ok": True}
    assert len(captured) == 3
    assert [req["method"] for req in captured] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]
    for req in captured:
        assert req["url"] == "http://monitor:9901/mcp"
        assert req["headers"]["x-council-source"] == "grpc"


@pytest.mark.asyncio
async def test_demo_council_client_sends_demo_source_header(monkeypatch):
    captured: list[dict] = []

    import demo.server.council as council

    client = council.CouncilClient("http://monitor:9901/mcp")
    monkeypatch.setattr(
        type(client.tls),
        "mcp_http_client_factory",
        _mock_mcp_transport(captured),
    )
    try:
        res = await client.get_public_key()
    finally:
        await client.aclose()

    assert res == {"ok": True}
    assert len(captured) == 3
    for req in captured:
        assert req["url"] == "http://monitor:9901/mcp"
        assert req["headers"]["x-council-source"] == "demo"
        assert "authorization" not in req["headers"]


@pytest.mark.asyncio
async def test_demo_council_client_authenticates_to_monitor_proxy(monkeypatch):
    captured: list[dict] = []

    import demo.server.council as council

    client = council.CouncilClient(
        "http://monitor:9901/mcp",
        proxy_token="generated-proxy-token",  # pragma: allowlist secret
    )
    monkeypatch.setattr(
        type(client.tls),
        "mcp_http_client_factory",
        _mock_mcp_transport(captured),
    )
    try:
        res = await client.get_public_key()
    finally:
        await client.aclose()

    assert res == {"ok": True}
    assert len(captured) == 3
    for req in captured:
        assert req["headers"]["x-council-source"] == "demo"
        assert (
            req["headers"]["authorization"]
            == "Bearer generated-proxy-token"  # pragma: allowlist secret
        )


def test_demo_council_client_summarizes_exception_groups():
    import demo.server.council as council

    exc = ExceptionGroup(
        "unhandled errors in a TaskGroup",
        [ConnectionError("connection refused"), TimeoutError("timed out")],
    )

    assert council._summarize_exception(exc) == (
        "unhandled errors in a TaskGroup (2 sub-exception(s)): "
        "ConnectionError: connection refused | TimeoutError: timed out"
    )


def test_demo_council_client_parses_object_tool_payload():
    import demo.server.council as council

    result = SimpleNamespace(content=[SimpleNamespace(text='{"ok": true}')])

    assert council._parse_tool_text(result) == {"ok": True}


@pytest.mark.parametrize("payload", ["[]", '"text"', "null", "1"])
def test_demo_council_client_rejects_non_object_tool_payload(payload):
    import demo.server.council as council

    result = SimpleNamespace(content=[SimpleNamespace(text=payload)])

    with pytest.raises(RuntimeError, match="non-object JSON payload"):
        council._parse_tool_text(result)
